"""Reuse one verified, published log summary or re-query one new calendar day.

No physical records or owner identifiers are copied to the continuity proof.
An assistant answer and a task title cannot supply the source or the identity.
"""

import json
import re
from datetime import timedelta

from . import conversation_context, conversation_memory, skill_turn
from . import conversations as conv
from .business_skills import SkillRejected
from . import conversation_skill_logs as logs

_REWRITE = re.compile(
    r"(?:请|帮我|请帮我)?(?:把|将)?(?:刚才|上面|以上|上一条|这份|之前|这条|这个|那份)?(?:的)?"
    r"(?:(?:工作)?日志)?(?:摘要|总结|答复|回复|结果|内容)?(?:再)?(?:改写成|整理为|整理成|归纳成|改成|分成|总结成|缩短为|改为|压缩为|写成|列成|改|只改写)"
    r"(?:[一二三四五六七八九十1-9](?:个)?(?:点|条|句|段)(?:话)?|分点|要点|简短版|表格)(?:就好|即可)?[。!]?"
)
_READ = re.compile(
    r"(?:请|请帮我|帮我)?(?:把(?:上面|刚才|这个|这份)?(?:的)?(?:日志|总结|结果|日期|时间))?(?:换成|换为|改查|改成|再查一下|再查|再看一下|再看|再总结一下|换到)"
    r"(今天|今日|昨天|昨日|前天|[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日|[0-9]{4}-[0-9]{2}-[0-9]{2})"
    r"(?:的)?(?:工作)?日志(?:总结)?[。!?]?"
)
_DAY = r"(今天|今日|昨天|昨日|前天|[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日|[0-9]{4}-[0-9]{2}-[0-9]{2})"
_SHORT = re.compile(
    r"(?:那|那就|请|请把|把)?(?:换成|换到|改成|改查|再查|看|查)?"
    + _DAY
    + r"(?:的)?(?:工作)?(?:日志)?(?:也)?(?:查下|查一下|总结一下|呢)?[?。!]?"
)
_VERIFY = re.compile(
    r"(?:请|帮我)?(?:再|重新|帮我再)?(?:核实|核对|复查|重查|查|查询|查证|确认|复核)(?:下|一下|一遍)?(?:原范围|日志)?[。!?]?"
)
_COMMENTS = re.compile(
    r"(?:请|帮我)?(?:再|补查|查查|改为)?(?:只|仅)?(?:依据|根据|按|看|查|用|从)?(?:这条|该条|这份|这些|这条日志|日志)?(?:的|下的)?(?:评论|留言)(?:来|中|里)?(?:判断|核对|复核|核实|分析|确认|总结)?(?:工作|任务|事项)?(?:是否|有没有|有无)?(?:已经|已)?(?:完成|办结|落实)?(?:了|吗)?[。!?]?"
)
_CHANGE = re.compile(
    r"(?:请)?(?:换成|换为|改查|换到|改为|改成)(?:(?:人员编号|员工编号|用户编号|用户ID|项目编号|项目ID)[:=]?)[1-9]\d{0,18}(?:的日志)?[。!?]?",
    re.I,
)
_SUSPICIOUS = re.compile(
    r"^(?:那|请)?(?:换个|换成|换到|改查|改成昨天|改查昨天|换人|换项目|再查|只根据评论|按评论|只看评论|只查评论|(?:昨天|今天|前天).{0,8}呢)"
)
_CLARIFY = "请引用一条仍可查看的单人日志总结，或明确日志来源、人员编号和日期。未重新查询。"
REWRITE_GUARD = "本轮只改写上一条已公开的日志总结。保留日期、原有范围和不确定项，不补充新事实，不重新查询。"


def _require(ok):
    if not ok:
        raise SkillRejected("SHARED_SKILL_UNAVAILABLE", _CLARIFY)


def identify(claim, scope):
    return {
        "root": claim.row["id"],
        "selection": conv.digest(claim.row["id"], scope["source_id"], scope["owner_id"]),
    }


def _source(db, service, claim):
    from .conversation_decisions import permitted

    row = claim.row
    prior = conversation_context.previous_ticket(row)
    if not prior:
        return
    turn = conversation_context.source(db, row, prior)
    if not turn or turn["task_id"]:
        return
    origin = turn
    for _ in range(64):
        previous = db.execute(
            """SELECT t.* FROM conversation_references r JOIN conversation_turns t ON t.id=r.source
          WHERE r.turn=? AND r.kind='log-summary' AND t.subject=? AND t.conversation=? AND t.epoch=?
             AND t.state='answered' AND t.ticket<?""",
            (origin["id"], row["subject"], row["conversation"], row["epoch"], origin["ticket"]),
        ).fetchone()
        if not previous:
            break
        origin = previous
    data = db.execute(
        "SELECT proof,skill FROM conversation_decisions WHERE turn=?", (origin["id"],)
    ).fetchone()
    if not data or not data["skill"] or json.loads(data["skill"]).get("id") != "log-review":
        return
    proof = json.loads(data["proof"])
    cache = conversation_memory.scope(row)
    _require(
        proof["turn_id"] == origin["id"]
        and proof["profile"] == "review"
        and permitted(db, service, turn, cache)
        and permitted(db, service, origin, cache)
    )
    return turn, proof


def resolve(service, claim, question, decision, catalog, today):
    text = skill_turn._normalize(question)
    if len(text) > 90 or not claim or not claim.row.get("context"):
        return
    change = _READ.fullmatch(text) or _SHORT.fullmatch(text)
    verify = _VERIFY.fullmatch(text)
    comment = _COMMENTS.fullmatch(text)
    switch = _CHANGE.fullmatch(text)
    no_fetch = skill_turn._NO_FETCH.search(text)
    formatting = re.sub(
        r"^(?:请)?(?:不要|不用|别|无需|不)(?:再|重新)?(?:查|查询|查库|查日志)(?:询|库|日志)?[,]?", "", text
    )
    rewrite = _REWRITE.fullmatch(formatting) or re.fullmatch(r"只(?:改写|润色|改格式)[。!]?", formatting)
    if not (
        change
        or verify
        or comment
        or switch
        or rewrite
        or _SUSPICIOUS.search(text)
        or (no_fetch and re.search("昨天|今天|评论|补证|核实|查新", text))
    ):
        return
    with service.skills._connect() as db:
        db.execute("BEGIN")
        result = _source(db, service, claim)
        if not result:
            if (change and "日志" in text) or comment or (rewrite and "日志" in text):
                _require(False)
            return
        prior, proof = result
        source = proof["source_id"]
        _require(
            decision.get("id", "log-review") == "log-review"
            and decision.get("profile", "review") == "review"
            and decision.get("source_id", source) == source
        )
        if rewrite:
            _require(decision.get("version", proof["version"]) == proof["version"])
            return {"restatement": prior["id"]}
        logs.require_readable(text)
        _require((change or verify or comment or switch) and not no_fetch)
        # The first log request must itself name one owner. Bind it to the
        # original read receipt even after a chain of re-writes and changes.
        anchor = proof.get("owner_anchor")
        _require(anchor)
        row = claim.row
        root = db.execute(
            """SELECT prompt,id FROM conversation_turns WHERE id=? AND subject=? AND conversation=?
                      AND epoch=? AND state='answered' AND ticket<?""",
            (anchor["root"], row["subject"], row["conversation"], row["epoch"], row["ticket"]),
        ).fetchone()
        _require(root)
        owners = skill_turn._OWNER.findall(skill_turn._normalize(root["prompt"]))
        _require(len(owners) == 1 and anchor["selection"] == conv.digest(root["id"], source, owners[0]))
        item = next((item for item in catalog["items"] if item["id"] == "log-review"), None)
        _require(
            item
            and item["version"] == decision.get("version", item["version"])
            and source in item["profiles"]["review"]["sources"]
        )
        new_owner = skill_turn._OWNER.findall(text) if switch else []
        if new_owner:
            _require(len(new_owner) == 1 and not proof.get("project_anchor"))
            owners = new_owner
            anchor = identify(claim, {"source_id": source, "owner_id": owners[0]})
        if change:
            when = change[1]
            relative = {"今天": 0, "今日": 0, "昨天": 1, "昨日": 1, "前天": 2}
            if when in relative:
                when = (today - timedelta(days=relative[when])).isoformat()
        else:
            when = proof.get("start_date")
            _require(when)
        scope = skill_turn._scope("人员编号" + owners[0] + "在" + when + "的日志", source)
        _require(scope and (change or scope["end_date_exclusive"] == proof.get("end_date_exclusive")))
        project_anchor = proof.get("project_anchor")
        if switch and not new_owner:
            scope["project_id"] = logs.project(text)
            _require(scope["project_id"])
            project_anchor = {
                "root": row["id"],
                "selection": conv.digest(row["id"], source, scope["project_id"]),
            }
        elif project_anchor:
            original = db.execute(
                """SELECT prompt,id FROM conversation_turns WHERE id=? AND subject=? AND conversation=?
                      AND epoch=? AND state='answered' AND ticket<?""",
                (project_anchor["root"], row["subject"], row["conversation"], row["epoch"], row["ticket"]),
            ).fetchone()
            pid = original and logs.project(skill_turn._normalize(original["prompt"]))
            _require(pid and project_anchor["selection"] == conv.digest(original["id"], source, pid))
            scope["project_id"] = pid
        if comment or proof.get("capability") == logs.COMMENTS:
            if comment and re.search("这条|该条", text):
                _require(proof.get("matching") == 1)
            scope["date_basis"] = proof.get("date_basis", "log_date")
        return {
            "selected": (item, "review", scope, None),
            "prior": prior["id"],
            "anchor": anchor,
            "project_anchor": project_anchor,
        }


def check(db, service, claim, tid):
    result = _source(db, service, claim)
    _require(result and result[0]["id"] == tid)
    return result[0]
