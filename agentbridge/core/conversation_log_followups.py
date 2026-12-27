"""Reuse one verified, published log summary or query a fully resolved scope.

No physical records or owner identifiers are copied to the continuity proof.
An assistant answer and a task title cannot supply the source or the identity.
"""

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from . import conversation_compaction, conversation_context, conversation_log_evidence, conversation_memory, skill_turn
from . import conversations as conv
from .business_skills import SkillRejected
from . import conversation_skill_logs as logs
from . import conversation_log_weekly as weekly
from .conversation_controls import enabled

_REWRITE = re.compile(
    r"(?:请|帮我|请帮我)?(?:只|仅)?(?:把|将)?(?:刚才|上面|以上|上一条|这份|之前|这条|这个|那份)?(?:的)?"
    r"(?:(?:工作)?日志)?(?:摘要|总结|答复|回复|结果|内容)?(?:再)?(?:只|仅)?(?:改写[成为]?|整理为|整理成|归纳成|改成|分成|总结成|缩短为|改为|压缩为|写成|列成|改)"
    r"(?:[一二两三四五六七八九十1-9](?:个)?(?:点|条|句|段)(?:话)?|分点|要点|简短版|表格)(?:就好|即可)?[。!]?"
)
_WHEN = r"(今天|今日|昨天|昨日|前天|本周|这周|上周|[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日|[0-9]{4}-[0-9]{2}-[0-9]{2})"
_READ = re.compile(
    r"(?:请|请帮我|帮我)?(?:把(?:上面|刚才|这个|这份)?(?:的)?(?:日志|总结|结果|日期|时间))?"
    r"(?:换成|换为|改查|改成|再查(?:一下|下)?|再看(?:一下|下|看)?|重新(?:查|查看|看)(?:一下|下)?|重查|重看|再总结一下|换到)"
    + _WHEN
    + r"(?:的)?(?:工作)?日志(?:总结)?[。!?]?"
)
_SHORT = re.compile(
    r"(?:那|那就|请|请把|把)?(?:换成|换到|改成|改查|再查(?:一下|下)?|再看(?:一下|下|看)?|重查|重看|看|查)?"
    + _WHEN
    + r"(?:的)?(?:工作)?(?:日志)?(?:也)?(?:查下|查一下|看下|看一下|总结一下|呢)?[?。!]?"
)
_VERIFY = re.compile(
    r"(?:请|帮我)?(?:再|重新|帮我再)?(?:核实|核对|复查|重查|查|查询|查证|确认|复核)(?:下|一下|一遍)?(?:原范围|日志)?[。!?]?"
)
_COMMENTS = re.compile(
    r"(?:请|请帮我|帮我)?(?:再|补查|查查|改为|改查|改)?(?:只|仅)?(?:依据|根据|凭|按|看|查|用|从|以)?"
    r"(?:(?:这条|该条|这份|这些|这篇|该篇)?(?:工作)?日志|这条|该条|这份|这些)?(?:的|下的)?(?:评论|留言|评语)"
    r"(?:来|中|里|为准)?[,。:]?(?:判断|核对|复核|核实|分析|确认|总结|看一下|看下|看看)?(?:工作|任务|事项)?"
    r"(?:是否|有没有|有无)?(?:已经|已)?(?:完成|办结|落实|做完|办完)?(?:了)?(?:吗|么)?[。!?]?"
)
# A partially understood request for comment evidence must not be handed to
# ordinary generation with a quoted log summary. A new owner-scoped log query
# is checked by scope_for, which validates the entire original request.
_COMMENT_EVIDENCE = re.compile(
    r"日志|[这该]条|判断|核实|补查|复核|确认是否|是否完成|办完|做完|办结|落实"
    r"|(?:[这该那][条份篇](?:下的|的)?|依据|根据|凭|结合|参考|[只仅][看用查读]|[再重补][看查读]|(?:看|查|读)(?:一下|下|看)?|按)"
    r"(?:最新|最近|新增|新|全部|所有|上述|原有|原)?(?:的)?(?:评论|留言|评语)"
)
_BODY_REQUEST = (
    r"(?:换成|改为|改查|改看|再查(?:一下|下)?|再看(?:一下|下|看)?|再核实|重新(?:查|查看|看)(?:一下|下)?|重查|重看|复核|查|看)"
    r"(?:原范围的?|(?:这条|该条|这份|这篇)(?:的)?)?(?:工作)?日志(?:正文|内容|总结)?"
)
_EXCLUDE_COMMENTS = r"(?:不(?:要|用)?(?:再)?看|别看|不(?:包)?含)(?:评论|留言|评语)"
# Match both clauses as a whole. Never strip a negative clause or a filter
# before checking for a no-read instruction or resolving the original scope.
_LOG_BODY = re.compile(
    rf"(?:请|帮我)?(?:{_BODY_REQUEST}|"
    rf"(?:只|仅)?{_BODY_REQUEST}[,;。]{_EXCLUDE_COMMENTS}|"
    rf"{_EXCLUDE_COMMENTS}[,;。](?:只|仅)?{_BODY_REQUEST})[。!?]?"
)
_BY_LOG_DATE = re.compile(r"(?:请)?(?:改)?(?:按|以)日志的?(?:日期|时间)(?:为准)?(?:来)?(?:复核|核实|核对|查询|分析)(?:评论|留言|评语)?[。!?]?")
_CHANGE = re.compile(
    r"(?:请)?(?:换成|换为|改查|换到|改为|改成)(?:(?:人员编号|员工编号|用户编号|用户ID|项目编号|项目ID)[:=]?)[1-9]\d{0,18}(?:的日志)?[。!?]?",
    re.I,
)
_SUSPICIOUS = re.compile(
    r"^(?:那|请)?(?:换个|换成|换为|换到|改查|改成昨天|改查昨天|换人|换项目|再查|再看(?:一下|下|看)?|重查|重看|再核实|按日志日期|"
    r"只根据评论|按评论|只看(?:最新|最近|新增|新)?(?:的)?评论|只查(?:最新|最近|新增|新)?(?:的)?评论|(?:昨天|今天|前天|上周|本周|这周).{0,8}呢)"
)
_CLARIFY = "请引用一条仍可查看的单人日志总结，或明确日志来源、人员编号和日期或自然周。可指定一个项目编号。未重新查询。"
_SOURCE = "SKILL_LOG_SOURCE"
_SCOPE = "SKILL_LOG_SCOPE"
_NO_LOOKUP = r"(?:请)?(?:不要|不用|别|无需|不)(?:再|重新)?(?:查|查询|查库|查日志|查询日志|查询数据库)"
REWRITE_GUARD = "本轮只改写上一条已公开的日志总结。保留日期、原有范围和不确定项，不补充新事实，不重新查询。"


def _require(ok, code="SHARED_SKILL_UNAVAILABLE"):
    if not ok:
        raise SkillRejected(code, _CLARIFY)


@dataclass(frozen=True)
class Followup:
    action: str
    when: str | None = None
    capability: str | None = None
    single_parent: bool = False
    number: int | None = None


def interpret(text):
    """Consume the whole follow-up. An unsupported modifier cannot disappear."""
    if match := weekly.CITATION.fullmatch(text):
        return Followup("citation", capability=logs.QUERY, number=int(match[1]))
    if re.match(r"(?:请)?(?:查看|复核|核对)(?:周报|补查)?(?:的)?依据(?:第)?[0-9]", text):
        return Followup("invalid_citation")
    formatting = re.sub(rf"^(?:{_NO_LOOKUP})(?:,|(?=只|仅|把|将|改写))|[,。](?:{_NO_LOOKUP})[。!]?$", "", text)
    if _REWRITE.fullmatch(formatting) or re.fullmatch(r"(?:只|仅)(?:改写|润色|改格式)[。!]?", formatting):
        return Followup("rewrite")
    if skill_turn._NO_FETCH.search(text) and re.search(
        "昨天|今天|上周|本周|日志|评论|评语|留言|补证|核实|查新|新进展|新事实", text
    ):
        return Followup("conflict")
    if change := _READ.fullmatch(text) or _SHORT.fullmatch(text):
        return Followup("date", change[1], logs.QUERY if "日志" in text else None)
    if _CHANGE.fullmatch(text):
        return Followup("switch", capability=logs.QUERY if "日志" in text else None)
    if _COMMENTS.fullmatch(logs._COMMENT_DATE.sub("评论", text)) or _BY_LOG_DATE.fullmatch(text):
        return Followup("read", capability=logs.COMMENTS, single_parent=bool(re.search("[这该][条篇份]", text)))
    if _LOG_BODY.fullmatch(text):
        return Followup("read", capability=logs.QUERY, single_parent=bool(re.search("[这该][条篇份]", text)))
    if _VERIFY.fullmatch(text):
        return Followup("read")
    if (_SUSPICIOUS.search(text)
            or (logs.comments(text) and _COMMENT_EVIDENCE.search(text)
                and not ("日志" in text and skill_turn._OWNER.search(text)))
            or re.search(r"(?:再核实|重新查询|重新查看|重新看|再查(?:一下|下)?|再看(?:一下|下|看)?|重查|重看|再复核|改查).*(?:日志|日期|原范围)", text)):
        return Followup("unresolved")


def _window(db, row, proof):
    """Use the frozen half-open interval, including a partial current week.

    The original page receipt belongs to this binding. A missing endpoint or
    a discrepancy with the turn proof cannot widen a single day to a week.
    """
    receipt = db.execute(
        """SELECT json_extract(payload_json,'$.last_read'), json_extract(payload_json,'$.read_summary')
           FROM skill_load_events
           WHERE user_subject=? AND dedupe_key=? AND json_extract(payload_json,'$.status')='succeeded'""",
        (row["subject"], proof["binding_id"]),
    ).fetchone()
    page = json.loads(receipt[0]) if receipt and receipt[0] else None
    summary = json.loads(receipt[1]) if receipt and receipt[1] else None
    compare = proof.get("weekly", {}).get("mode") == "compare"
    if compare:
        _require(weekly.valid_windows(proof, summary), _SOURCE)
    last = proof["weekly"]["windows"][-1] if compare else proof
    _require(
        page and page.get("capability") == proof.get("capability")
        and all(page.get(k) == last.get(k) for k in ("start_date", "end_date_exclusive"))
        and summary and summary.get("stop") == "end"
        and summary.get("transport") == logs.LOSSLESS
        and summary.get("coverage") == ("complete" if proof.get("matching") else "empty")
        and summary.get("returned") == proof.get("matching")
        and summary.get("date_basis") == proof.get("date_basis", "log_date")
        and all(summary.get(k) == proof.get(k) for k in ("matching", "parents", "pinned", "capability")),
        _SOURCE,
    )
    if proof["matching"] == 0:
        # Empty across all requested periods, not just the last returned
        # page. No fragment request or pagination can belong to an empty set.
        _require(page.get("coverage") == "empty" and page.get("matching") == page.get("returned") == 0
                 and summary.get("fragments") == 0 and all(
                     summary.get(key) == (2 if compare else 1) for key in ("pages", "requested", "calls", "received")
                 ), _SOURCE)
    try:
        start, end = (date.fromisoformat(proof[k]) for k in ("start_date", "end_date_exclusive"))
    except (ValueError, TypeError, KeyError) as exc:
        raise SkillRejected(_SOURCE, _CLARIFY) from exc
    days = (end - start).days
    if compare:
        _require(start.weekday() == 0 and 7 < days <= 14, _SOURCE)
    else:
        _require(days == 1 or (start.weekday() == 0 and 1 < days <= 7), _SOURCE)
    return start.isoformat(), end.isoformat()


def _owner(root, proof, catalog):
    """Recheck the original prompt, including any filters an old parser missed."""
    from .conversation_skills import _decision, _question

    source = proof["source_id"]
    # Reconstruct the original selector, including the assigned name or ID.
    # Current defaults cannot supply a missing choice on the original turn.
    choice = json.loads(root["choice"]) if root["choice"] else None
    selector = _decision(catalog, root["prompt"], choice, None)
    _require(selector["status"] in ("ordinary", "selected"), _SOURCE)
    question = _question(selector, root["prompt"])
    text = skill_turn._normalize(question)
    owners = skill_turn._OWNER.findall(text)
    _require(
        len(owners) == 1
        and 0 < int(owners[0]) < 2**63
        and proof["owner_anchor"]["selection"] == conv.digest(root["id"], source, owners[0]),
        _SOURCE,
    )
    if "weekly" in proof:
        _require(proof["weekly"]["prompt_hash"] == conv.digest(root["id"], root["prompt"]), _SOURCE)
    elif not _CHANGE.fullmatch(text):
        original_day = datetime.fromtimestamp(root["created"], ZoneInfo("Asia/Shanghai")).date()
        try:
            original = logs.scope_for(
                catalog, question, [source], source, original_day,
                explicit_source=selector.get("source_id") == source,
            )
        except SkillRejected as exc:
            raise SkillRejected(_SOURCE, _CLARIFY) from exc
        if root["id"] == proof["turn_id"]:
            _require(
                all(original.get(k) == proof.get(k) for k in ("start_date", "end_date_exclusive", "date_basis"))
                and bool(original.get("project_id")) == bool(proof.get("project_anchor")),
                _SOURCE,
            )
    return owners[0], question


def identify(claim, scope):
    return {
        "root": claim.row["id"],
        "selection": conv.digest(claim.row["id"], scope["source_id"], scope["owner_id"]),
    }


def historical_retry(db, turn, proof, skill, catalog, choice):
    """Recover only a fully anchored original empty query, without replaying it."""
    from .chat_mirror import public_mirror_text
    from .conversation_turns import _hash

    try:
        source = proof["source_id"]
        item = next((i for i in catalog["items"] if i["id"] == "log-review"), None)
        _require(item and skill["id"] == item["id"] and proof["turn_id"] == turn["id"]
                 and proof["profile"] == "review" and item["version"] == proof["version"]
                 and proof["owner_anchor"]["root"] == turn["id"]
                 and source in item["profiles"]["review"]["sources"]
                 and not proof["pinned"] and proof["matching"] == 0 and proof["capability"] in logs.LOG_READS
                 and _hash(turn["prompt"]) == turn["input_hash"], _SOURCE)
        start, end = _window(db, turn, proof)
        owner, question = _owner({**turn, "choice": choice}, proof, catalog)
        if proof.get("weekly"):
            day = datetime.fromtimestamp(turn["created"], ZoneInfo("Asia/Shanghai")).date()
            original = weekly.selection(catalog, {"source_id": source}, question, day, explicit=True)
            _require(original and original[2]["weekly"] == proof["weekly"]["mode"], _SOURCE)
            scope = original[2]
            _require(scope["start_date"] == start and scope["end_date_exclusive"] == end, _SOURCE)
        else:
            _require(not _CHANGE.fullmatch(skill_turn._normalize(question)), _SOURCE)
            scope = dict(source_id=source, owner_id=owner, start_date=start, end_date_exclusive=end)
        if anchor := proof.get("project_anchor"):
            project = logs.project(skill_turn._normalize(question))
            _require(project and anchor["root"] == turn["id"] and
                     anchor["selection"] == conv.digest(turn["id"], source, project), _SOURCE)
            scope["project_id"] = project
        return public_mirror_text(
            logs.retry_command(item, "review", scope, question, catalog["source_names"][source]), maximum=2000
        )
    except (KeyError, TypeError, ValueError, PermissionError):
        return None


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
    if not row["context"].get("selected"):
        # A missing or newly hidden read must not silently retarget "this
        # log" to an older still-visible summary. An explicit quote can
        # intentionally select that earlier result after all normal checks.
        newer = db.execute(
            """SELECT 1 FROM conversation_turns t
               LEFT JOIN conversation_decisions d ON d.turn=t.id
               WHERE t.subject=? AND t.conversation=? AND t.epoch=?
                 AND t.ticket>? AND t.ticket<? AND t.state='answered'
                 AND (json_extract(d.skill,'$.id')='log-review'
                      OR EXISTS (SELECT 1 FROM conversation_references r
                                 WHERE r.turn=t.id AND r.kind='log-summary')) LIMIT 1""",
            (row["subject"], row["conversation"], row["epoch"], prior, row["ticket"]),
        ).fetchone()
        _require(not newer, _SOURCE)
    proof = json.loads(data["proof"])
    cache = conversation_memory.scope(row)
    _require(
        proof["turn_id"] == origin["id"]
        and proof["profile"] == "review"
        and permitted(db, service, turn, cache)
        and permitted(db, service, origin, cache),
        _SOURCE,
    )
    return turn, proof


def resolve(service, claim, question, decision, catalog, today):
    text = skill_turn._normalize(question)
    request = interpret(text)
    citation = request and request.action == "citation"
    if request and request.action in ("citation", "invalid_citation"):
        context = claim and claim.row.get("context")
        if not (citation and enabled("derived-read") and context
                and context.get("selection") == "reply" and context.get("selected")):
            raise SkillRejected(_SOURCE, weekly.REFERENCE)
    if not claim or not claim.row.get("context"):
        return
    if not request:
        if (claim.row["context"].get("selected")
                and re.search(r"日志|评论|留言|评语|最新|核实|复核|补查|再查|再看|重查|重看", text)):
            with service.skills._connect() as db:
                db.execute("BEGIN")
                if _source(db, service, claim):
                    _require(False, _SCOPE)
        return
    _require(request.action != "conflict" and not conversation_compaction.only_current(question), _SCOPE)
    switch = request.action == "switch"
    rewrite = request.action == "rewrite"
    comment = request.capability == logs.COMMENTS
    with service.skills._connect() as db:
        db.execute("BEGIN")
        result = _source(db, service, claim)
        if not result:
            if citation:
                raise SkillRejected(_SOURCE, weekly.REFERENCE)
            if _SUSPICIOUS.search(text) and len(logs._RELATIVE.findall(text) + skill_turn._DAY.findall(text)) > 1:
                _require(False, _SCOPE)
            if ("日志" in text or comment or switch or logs.comments(text)
                    or (rewrite and skill_turn._NO_FETCH.search(text) and not conversation_context.previous_ticket(claim.row))):
                _require(False, _SOURCE)
            return
        prior, proof = result
        if citation and prior["id"] != proof["turn_id"]:
            raise SkillRejected(_SOURCE, weekly.REFERENCE)
        if not rewrite and bool(proof.get("weekly")) != bool(citation):
            raise SkillRejected(_SOURCE, weekly.REFERENCE)
        source = proof["source_id"]
        _require(
            decision.get("id", "log-review") == "log-review"
            and decision.get("profile", "review") == "review"
            and decision.get("source_id", source) == source,
            _SCOPE,
        )
        if not rewrite:
            logs.require_readable(text)
            _require(request.action != "unresolved" and not skill_turn._NO_FETCH.search(text), _SCOPE)
        # The first log request must itself name one owner. Bind it to the
        # original read receipt even after a chain of re-writes and changes.
        anchor = proof.get("owner_anchor")
        _require(anchor, _SOURCE)
        row = claim.row
        root = db.execute(
            """SELECT prompt,id,created,(SELECT choice FROM conversation_decisions WHERE turn=t.id) AS choice
               FROM conversation_turns t WHERE id=? AND subject=? AND conversation=?
                      AND epoch=? AND state='answered' AND ticket<?""",
            (anchor["root"], row["subject"], row["conversation"], row["epoch"], row["ticket"]),
        ).fetchone()
        _require(root, _SOURCE)
        owner, original_question = _owner(root, proof, catalog)
        try:
            parent = conversation_log_evidence.unseal(service, row, proof)
        except ValueError as exc:
            raise SkillRejected(_SOURCE, _CLARIFY) from exc
        _require(logs.readable(proof.get("capability")), _SOURCE)
        start, end = _window(db, row, proof)
        if rewrite:
            _require(decision.get("version", proof["version"]) == proof["version"])
            return {"restatement": prior["id"]}
        item = next((item for item in catalog["items"] if item["id"] == "log-review"), None)
        _require(
            item
            and item["version"] == decision.get("version", item["version"])
            and source in item["profiles"]["review"]["sources"],
            _SOURCE,
        )
        new_owner = skill_turn._OWNER.findall(text) if switch else []
        if new_owner:
            _require(len(new_owner) == 1 and 0 < int(new_owner[0]) < 2**63, _SCOPE)
            owner = new_owner[0]
            anchor = identify(claim, {"source_id": source, "owner_id": owner})
        if request.when:
            start, end = logs.window(request.when, today)
        scope = dict(source_id=source, owner_id=owner, start_date=start, end_date_exclusive=end)
        if citation:
            scope = weekly.cited_scope(scope, catalog, proof, root, parent, request.number, original_question)
        project_anchor = proof.get("project_anchor")
        if switch and not new_owner:
            scope["project_id"] = logs.project(text)
            _require(scope["project_id"], _SCOPE)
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
            _require(pid and project_anchor["selection"] == conv.digest(original["id"], source, pid), _SOURCE)
            scope["project_id"] = pid
        prior_comment = proof.get("capability") == logs.COMMENTS
        if prior_comment:
            _require(proof.get("date_basis") in ("log_date", "comment_created_at"), _SOURCE)
        if comment or (prior_comment and request.capability is None):
            _require(prior_comment or logs.comments(text), _SCOPE)
            scope["date_basis"] = logs.basis(text, proof.get("date_basis", "log_date"))
            if request.single_parent or (
                proof["pinned"] and request.action == "read" and scope["date_basis"] == proof.get("date_basis")
            ):
                _require(parent, _SCOPE)
                scope["parent"] = parent
        elif request.single_parent or (proof["pinned"] and request.action == "read"):
            _require(parent and start <= parent["date"] < end, _SCOPE)
            scope["parent"] = parent
        return {
            "selected": (item, "review", scope, None),
            "prior": prior["id"],
            "anchor": anchor,
            "project_anchor": project_anchor,
            **({"prompt_hash": proof["weekly"]["prompt_hash"]} if citation else {}),
        }


def check(db, service, claim, tid):
    result = _source(db, service, claim)
    _require(result and result[0]["id"] == tid, _SOURCE)
    _window(db, claim.row, result[1])
    return result[0]
