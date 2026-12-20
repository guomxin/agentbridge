"""Versioned offsets into ordinary user messages. No body or model output is stored here."""

from dataclasses import dataclass, replace
import json
import re
import unicodedata

from . import conversations as conv
from . import conversation_memory as memory

POLICY = 3
CANCELLATIONS = {"cancel", "cancel_pending"}
PENDING = {"pending", "cancel_pending"}
GAP = "现有材料不足以确认当前约定，请引用原话或重新确认。"
PARTIAL = "较早记录仅显示部分来源，请按项目、字段或具体消息范围继续回查。"
FIELDS = {
    "delivery": re.compile("交付|交货|截止日期|截止时间"),
    "period": re.compile("统计周期|统计口径|周期|自然[周月年季]|滚动七天"),
    "weekday": re.compile("例会|周会"),
    "unit": re.compile("估算单位|工作量单位|人[时日月]"),
    "contact": re.compile("对接人|联系人"),
    "owner": re.compile("负责人|牵头人"),
    "code": re.compile("代号|别名"),
    "limit": re.compile("运输上限|运输限额"),
}
_PROJECT = re.compile(r"([\w·-]{1,32})[」”】》]?$")
_PREFIX = re.compile(
    "请问|关于|请|梳理|回查|回忆|记得|查一下|查询|说明|列出|比较|根据|总结|一下|现在|目前|当前|最新|"
    "原定|最初|更正|纠正|调整|更新|修订|确认|补充|约定|记录|确定|撤回|取消原|取消|废止|把|将|看看|核对|告诉我"
)
_PENDING = re.compile("待确认|尚未|待定|待解决|遗留|未完成|未决|待处理|待核对|还没定|未确定|未确认|不确定")
_CHANGED = re.compile("更正|纠正|替换为|改[为成]|变更为|以此为准|修订|纠错|取代|调整为|更新为")
_CANCEL = re.compile("废止|撤回|取消|作废|不再(?:使用|采用|按|是)")
_ASSERTED = re.compile("确定|明确|约定|定为|已确认|采用|按.+统计|[日人限号期位][为是]|周[一二三四五六日]交付")
_TENTATIVE = re.compile(
    "请问|回忆|回查|查询|列出|说明|总结|是否|哪天|哪些|几号|什么|如何|怎么|要不要|"
    "建议|考虑|能否|可否|[吗呢么吧][。!？?]?$|[?？]$"
)
_CONDITIONAL = re.compile(
    "假[如设]|如果|要是|若[要是将把有按改我能]|除非|例如|比如|举例|示例|假定|听说|据说|他说|她说|转述"
)
_NEGATIVE = re.compile(
    "不要|不应|不宜|不必|不可|不能|不允许|不建议|不需要|拒绝|并非|没有|不对|"
    "(?:未|没|别|勿|禁止|不)(?:再|要|能)?(?:改|更正|变更|调整|确认修改|将|把)|不生效|不成立|并未|暂缓|仅供参考"
)
_DEPENDENT = re.compile(
    "根据|依据|照上|按上|上述|上面|刚才|上一条|引用|复述|材料|原单|附件|审批|日志|周报|原文"
)
_QUOTED = re.compile("[“”‘’「」『』\x22\x27`]")
_END = re.compile(r"[^\n。！？!?]+[。！？!?]*")
_COMMA = re.compile(r"[,，；;]")
_AMBIGUOUS = re.compile("或者|二选一|还是|也许|可能|大概|暂拟|周[一二三四五六日]或周")
_WEEKDAY = re.compile("周[一二三四五六日]")
_CURRENT = "@"
_MILESTONE = re.compile(
    r"(?:的)?([^，,。？！!?；;]{0,32}?(?:联调|验收|测试|试产|上线|[一二三四五六七八九十0-9]+期|区|批次))"
    r"(?:的)?(?:交付|交货|截止日期|截止时间)"
)


def normalize(text):
    # Parse normalized slices while retaining the original source coordinates.
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def projects(text):
    names = set()
    for i, part in enumerate(normalize(text).split("项目")[:-1]):
        match = _PROJECT.search(part[-33:])
        if match:
            name = _PREFIX.split(match[1])[-1]
            names.add(re.sub("^(?:和|与|以及)", "", name) if i else name)
    return names - {
        "",
        "的",
        "本",
        "此",
        "该",
        "这个",
        "那个",
        "我的",
        "我们",
        "我们的",
        "所有",
        "各",
        "相关",
    }


def fields(text):
    keys = {key for key, pattern in FIELDS.items() if pattern.search(text)}
    if "delivery" in keys and (part := _MILESTONE.match(text.rsplit("项目", 1)[-1])):
        # A project-wide deadline cannot silently correct a named phase.
        # Keep the additional discriminator opaque, just like the project key.
        keys.remove("delivery")
        keys.add("delivery/" + conv.digest(part[1]))
    return keys


@dataclass(frozen=True)
class Fact:
    start: int
    end: int
    name: str
    field: str
    kind: str


def _segments(line):
    # Do not split a qualifier or negation away from its object. Separate
    # independent clauses only at a second field/project or a distinct question.
    offset = 0
    separators = list(_COMMA.finditer(line))
    for i, sep in enumerate(separators):
        next_start = separators[i + 1].start() if i + 1 < len(separators) else len(line)
        rest = normalize(line[sep.end() : next_start])
        if not fields(rest):
            continue
        left = normalize(line[offset : sep.start()])
        if not fields(left):
            continue
        if not (_ASSERTED.search(left) or _CHANGED.search(left) or _PENDING.search(left) or _CANCEL.search(left)):
            continue
        if projects(rest) or _TENTATIVE.search(rest) or _ASSERTED.search(rest) or _CHANGED.search(rest):
            yield offset, sep.start()
            offset = sep.end()
    yield offset, len(line)


def _clauses(body, label):
    if _QUOTED.search(body) or _DEPENDENT.search(body):
        return
    for match in _END.finditer(body):
        line = match[0]
        if _CONDITIONAL.search(normalize(line)):
            continue
        prior_name = None
        for a, b in _segments(line):
            text = normalize(line[a:b])
            if not text or _TENTATIVE.search(text) or _NEGATIVE.search(text):
                continue
            names = projects(text)
            if len(names) > 1:
                continue
            name = next(iter(names), prior_name or label or "")
            prior_name = name
            kind = (
                "uncertain"
                if _AMBIGUOUS.search(text)
                else "cancel_pending"
                if _CANCEL.search(text) and _PENDING.search(text)
                else "pending"
                if _PENDING.search(text)
                else "change"
                if _CHANGED.search(text)
                else "cancel"
                if _CANCEL.search(text)
                else "assert"
                if _ASSERTED.search(text)
                else None
            )
            if not kind:
                continue
            keys = fields(text)
            if not keys and kind in CANCELLATIONS and _WEEKDAY.search(text):
                keys = {"delivery"}
            for field in sorted(keys):
                yield Fact(match.start() + a, match.start() + b, name, field, kind)


def parse(body, label=None):
    # A single message is one version. Unordered assertions about the same
    # field cannot resolve each other simply by appearing later in the text.
    clauses = list(_clauses(body, label))
    if len(clauses) < 2:
        yield from clauses
        return
    groups, conflicts = {}, set()
    for index, fact in enumerate(clauses):
        key = (fact.name, fact.field)
        text = normalize(body[fact.start : fact.end]).rstrip("。!?")
        if fact.kind != "assert" or "重新确认" in text:
            groups.pop(key, None)
        if fact.kind not in ("assert", "change"):
            continue
        value = re.split("[为是]", text)[-1]
        first, indices = groups.setdefault(key, (value, []))
        if indices and (value != first or indices[-1] in conflicts):
            conflicts.update(indices)
            indices.clear()
            conflicts.add(index)
        indices.append(index)
    for i, fact in enumerate(clauses):
        yield replace(fact, kind="uncertain") if i in conflicts else fact


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS conversation_fact_index(
            turn TEXT NOT NULL, policy INTEGER NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
            scope TEXT NOT NULL, project TEXT NOT NULL, field TEXT NOT NULL, ticket INTEGER NOT NULL,
            kind TEXT NOT NULL, prior_ticket INTEGER, prior_start INTEGER,
            digest TEXT NOT NULL, independent INTEGER NOT NULL,
            PRIMARY KEY(turn,policy,start,field));
        CREATE INDEX IF NOT EXISTS conversation_fact_lookup
            ON conversation_fact_index(scope,policy,project,field,ticket,start);
        CREATE TABLE IF NOT EXISTS conversation_fact_progress(
            conversation TEXT PRIMARY KEY, epoch INTEGER NOT NULL, through INTEGER NOT NULL,
            target INTEGER NOT NULL, incomplete INTEGER NOT NULL);
    """)


def _progress_key(cid):
    # v2 progress is keyed by the bare conversation ID. Never mistake its
    # completed cursor for a completed scan under the current parser.
    return f"v{POLICY}:{cid}"


def erase(db, cid):
    db.execute("DELETE FROM conversation_fact_progress WHERE conversation IN (?,?)", (cid, _progress_key(cid)))
    db.execute(
        """DELETE FROM conversation_fact_index WHERE turn IN
               (SELECT id FROM conversation_turns WHERE conversation=?)""",
        (cid,),
    )


def scope(row, pid):
    return conv.digest("facts", row["subject"], row["conversation"], row["epoch"], pid)


def project_key(name, label):
    name = normalize(name)
    return conv.digest(_CURRENT if label and normalize(label) == name else name)


def options(db, row):
    item = db.execute("SELECT options FROM conversation_turn_contexts WHERE turn=?", (row["id"],)).fetchone()
    return json.loads(item[0]) if item else {}


def record(db, row, opts):
    if "project" not in opts:
        return
    # A second project or a superseding appointment may still be on the
    # next migration page. Revisit this withdrawal in ticket order, using
    # the original whole-turn proof, rather than guessing from a partial set.
    if _CANCEL.search(normalize(row["prompt"])) and db.execute(
        """UPDATE conversation_fact_progress SET target=?
           WHERE conversation=? AND epoch=? AND through<target AND target<?""",
        (row["ticket"], _progress_key(row["conversation"]), row["epoch"], row["ticket"]),
    ).rowcount:
        return
    pid = opts["project"]
    label = memory.bound_label(db, row["subject"], pid)
    entries = (
        (fact, project_key(fact.name, label), int("projectRevision" in opts))
        for fact in parse(row["prompt"], label)
    )
    _store(db, row, opts, entries)


def _store(db, row, opts, entries):
    identity = scope(row, opts["project"])
    for fact, key, independent in entries:
        if not opts["project"] and not fact.name and fact.kind in CANCELLATIONS:
            # A bare withdrawal ("取消原定周三") may only displace an
            # unambiguous earlier appointment, never two different projects.
            choices = db.execute(
                """SELECT DISTINCT project FROM conversation_fact_index
                   WHERE scope=? AND policy=? AND field=? AND ticket<? LIMIT 2""",
                (identity, POLICY, fact.field, row["ticket"]),
            ).fetchall()
            if len(choices) == 1:
                key = choices[0][0]
            elif len(choices) > 1:
                continue
        before = db.execute(
            """SELECT ticket,start,turn,end FROM conversation_fact_index
               WHERE scope=? AND policy=? AND project=? AND field=? AND (ticket,start)<(?,?)
               ORDER BY ticket DESC,start DESC LIMIT 1""",
            (identity, POLICY, key, fact.field, row["ticket"], fact.start),
        ).fetchone()
        if before and fact.kind in CANCELLATIONS:
            day = _WEEKDAY.search(normalize(row["prompt"][fact.start : fact.end]))
            if day:
                message = db.execute(
                    "SELECT prompt FROM conversation_turns WHERE id=? AND subject=? AND conversation=? AND epoch=?",
                    (before["turn"], row["subject"], row["conversation"], row["epoch"]),
                ).fetchone()
                if not message or day[0] not in normalize(message[0][before["start"] : before["end"]]):
                    # Cancelling an earlier date cannot cancel its replacement.
                    continue
        prior = (before["ticket"], before["start"]) if before else (None, None)
        stamp = checksum(row, opts, identity, key, fact.start, fact.end, fact.field, fact.kind, independent)
        db.execute(
            """INSERT OR IGNORE INTO conversation_fact_index
               (turn,policy,start,end,scope,project,field,ticket,kind,prior_ticket,prior_start,digest,independent)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                row["id"],
                POLICY,
                fact.start,
                fact.end,
                identity,
                key,
                fact.field,
                row["ticket"],
                fact.kind,
                *prior,
                stamp,
                independent,
            ),
        )


def checksum(row, opts, identity, key, start, end, field, kind, independent, *, policy=POLICY):
    return conv.digest(
        policy,
        row["id"],
        row["ticket"],
        identity,
        opts.get("projectRevision"),
        key,
        start,
        end,
        field,
        kind,
        independent,
        row["input_hash"],
        row["prompt"],
        row["answer"],
    )


def _reindex(db, source, eligible):
    """Re-parse only verified text. A new clause cannot inherit a sibling's standalone grant."""
    clauses = list(parse(source["prompt"]))
    previous = db.execute(
        "SELECT * FROM conversation_fact_index WHERE turn=? AND policy=2", (source["id"],)
    ).fetchall()
    if not clauses and not previous:
        return True
    try:
        opts = json.loads(source["options"] or "{}")
        pid = opts["project"]
    except (KeyError, TypeError, ValueError):
        return False
    origins = {}
    for old in previous:
        proof = {**source, **old, "source_ticket": source["ticket"]}
        if not verified(proof, pid, policy=2):
            return False
        origins[old["start"], old["end"], old["field"]] = old
    entries = []
    whole_readable = None
    for fact in clauses:
        old = origins.get((fact.start, fact.end, fact.field))
        if old and old["independent"]:
            entries.append((fact, old["project"], 1))
            continue
        if whole_readable is None:
            whole_readable = source["spans"] and eligible(source)
        if not whole_readable:
            return False
        if old:
            key = old["project"]
        elif pid and fact.name:
            # The present label cannot prove the name of a binding at intake.
            return False
        else:
            key = conv.digest(_CURRENT) if pid else project_key(fact.name, None)
        entries.append((fact, key, 0))
    _store(db, source, opts, entries)
    return True


def rebuild(db, row, eligible):
    """One bounded, idempotent migration slice per ordinary claim. Preserve v1/v2 proofs."""
    cid = row["conversation"]
    progress_key = _progress_key(cid)
    progress = db.execute(
        "SELECT * FROM conversation_fact_progress WHERE conversation=? AND epoch=?", (progress_key, row["epoch"])
    ).fetchone()
    if progress:
        through, target, incomplete = progress["through"], progress["target"], progress["incomplete"]
        if through >= target:
            return incomplete
    else:
        through, target, incomplete = 0, row["ticket"] - 1, 0
    page = db.execute(
        """SELECT t.*,s.spans,s.digest AS checksum,c.options FROM conversation_turns t
           LEFT JOIN conversation_summaries s ON t.id=s.turn AND s.policy=1
           LEFT JOIN conversation_turn_contexts c ON t.id=c.turn
           WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.ticket>? AND t.ticket<=?
             AND NOT EXISTS (SELECT 1 FROM conversation_decisions d WHERE d.turn=t.id
                             AND (d.skill IS NOT NULL OR d.reply_hash IS NOT NULL))
             AND NOT EXISTS (SELECT 1 FROM conversation_provenance p WHERE p.turn=t.id)
             AND NOT EXISTS (SELECT 1 FROM conversation_documents v WHERE v.turn=t.id)
             AND NOT EXISTS (SELECT 1 FROM conversation_references r WHERE r.turn=t.id)
             AND NOT EXISTS (SELECT 1 FROM conversation_task_turns a WHERE a.turn=t.id)
             AND NOT EXISTS (SELECT 1 FROM conversation_media_origins o WHERE o.turn=t.id)
             AND NOT EXISTS (SELECT 1 FROM conversation_media_uses u WHERE u.turn=t.id)
             AND NOT EXISTS (SELECT 1 FROM conversation_fact_index n WHERE n.turn=t.id AND n.policy=?)
             AND (t.state='answered' OR EXISTS (
                 SELECT 1 FROM conversation_fact_index f WHERE f.turn=t.id AND f.policy=2))
           ORDER BY t.ticket LIMIT 100""",
        (row["subject"], cid, row["epoch"], through, target, POLICY),
    ).fetchall()
    for source in page:
        if not _reindex(db, source, eligible):
            incomplete = source["ticket"]
    through = target if len(page) < 100 else page[-1]["ticket"]
    db.execute(
        """INSERT OR REPLACE INTO conversation_fact_progress(conversation,epoch,through,target,incomplete)
           VALUES(?,?,?,?,?)""",
        (progress_key, row["epoch"], through, target, incomplete),
    )
    return target if through < target else incomplete


def _targets(db, identity, before, label, names, requested):
    if requested:
        for name in sorted(names or {label or ""}):
            for field in sorted(requested):
                yield name or None, project_key(name, label), field
        return
    # Open recall has no field list. Find candidate keys from metadata only,
    # then verify the same temporal endpoints used by an explicit question.
    named = {project_key(name, label): name for name in names}
    for project, field in db.execute(
        """SELECT project,field FROM conversation_fact_index
           WHERE scope=? AND policy=? AND ticket<?
             AND (?=0 OR project IN (SELECT value FROM json_each(?)))
           GROUP BY project,field ORDER BY max(ticket) DESC,project,field LIMIT 25""",
        (identity, POLICY, before, len(named), json.dumps(list(named))),
    ):
        yield named.get(project, project), project, field


def search(db, row, pid, label, names, requested, initial, timeline, interval=None):
    """Select temporal endpoints before evaluating text permissions or display budgets.

    A denied latest row still displaces its predecessor. Never find an earlier
    accessible value by filtering first. Fetch bounded endpoints per exact key.
    """
    identity = scope(row, pid)
    sql = """SELECT f.*,t.*,t.ticket AS source_ticket,c.options,s.spans,s.digest AS checksum FROM conversation_fact_index f
             JOIN conversation_turns t ON t.id=f.turn
             LEFT JOIN conversation_turn_contexts c ON c.turn=t.id
             LEFT JOIN conversation_summaries s ON s.turn=t.id AND s.policy=1
             WHERE f.scope=? AND f.policy=? AND f.project=? AND f.field=?
               AND f.ticket<? AND t.subject=? AND t.conversation=? AND t.epoch=?"""
    if interval:
        sql += " AND f.ticket>? AND f.ticket<?"
    for name, key, field in _targets(db, identity, row["ticket"], label, names, requested):
        params = (identity, POLICY, key, field, row["ticket"], row["subject"], row["conversation"], row["epoch"])
        if interval:
            params += interval
        part = []
        if initial or timeline:
            source = db.execute(sql + " ORDER BY f.ticket,f.start LIMIT 1", params).fetchone()
            if source:
                part.append(source)
        if not initial or timeline:
            part += db.execute(
                sql + " ORDER BY f.ticket DESC,f.start DESC LIMIT ?", (*params, 25 if timeline else 1)
            ).fetchall()
        if part:
            yield (name, field), part


def verified(source, pid, *, policy=POLICY):
    try:
        opts = json.loads(source["options"])
        return bool(
            source["state"] == "answered"
            and source["policy"] == policy
            and source["source_ticket"] == source["ticket"]
            and "project" in opts
            and opts["project"] == pid
            and source["scope"] == scope(source, pid)
            and source["digest"]
            == checksum(
                source,
                opts,
                source["scope"],
                source["project"],
                source["start"],
                source["end"],
                source["field"],
                source["kind"],
                source["independent"],
                policy=policy,
            )
        )
    except (TypeError, ValueError):
        return False
