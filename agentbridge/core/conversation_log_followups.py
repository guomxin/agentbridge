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

_REWRITE = re.compile(
    r"(?:请|帮我|请帮我)?(?:把|将)?(?:刚才|上面|以上|上一条|这份|之前|这条|这个|那份)?(?:的)?"
    r"(?:(?:工作)?日志)?(?:摘要|总结|答复|回复|结果|内容)?(?:再)?(?:改写成|整理为|整理成|归纳成|改成|分成|总结成|缩短为|改为|压缩为|写成|列成)"
    r"(?:[一二三四五六七八九十1-9](?:个)?(?:点|条|句|段)(?:话)?|分点|要点|简短版|表格)(?:就好|即可)?[。!]?"
)
_READ = re.compile(
    r"(?:请|请帮我|帮我)?(?:把(?:上面|刚才|这个|这份)?(?:的)?(?:日志|总结|结果|日期|时间))?(?:换成|换为|改查|改成|再查一下|再查|再看一下|再看|再总结一下|换到)"
    r"(今天|今日|昨天|昨日|前天|[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日|[0-9]{4}-[0-9]{2}-[0-9]{2})"
    r"(?:的)?(?:工作)?日志(?:总结)?[。!?]?"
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
    change = _READ.fullmatch(text)
    if not change and not _REWRITE.fullmatch(text):
        return
    with service.skills._connect() as db:
        db.execute("BEGIN")
        result = _source(db, service, claim)
        if not result:
            if change or "日志" in text:
                _require(False)
            return
        prior, proof = result
        source = proof["source_id"]
        _require(
            decision.get("id", "log-review") == "log-review"
            and decision.get("profile", "review") == "review"
            and decision.get("source_id", source) == source
        )
        if not change:
            _require(decision.get("version", proof["version"]) == proof["version"])
            return {"restatement": prior["id"]}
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
        when = change[1]
        relative = {"今天": 0, "今日": 0, "昨天": 1, "昨日": 1, "前天": 2}
        if when in relative:
            when = (today - timedelta(days=relative[when])).isoformat()
        scope = skill_turn._scope("人员编号" + owners[0] + "在" + when + "的日志", source)
        _require(scope)
        return {"selected": (item, "review", scope, None), "prior": prior["id"], "anchor": anchor}


def check(db, service, claim, tid):
    result = _source(db, service, claim)
    _require(result and result[0]["id"] == tid)
    return result[0]
