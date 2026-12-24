"""Versioned offsets into ordinary user messages. No body or model output is stored here."""

from dataclasses import dataclass, replace
import json
import re
import unicodedata

from . import conversations as conv
from . import conversation_memory as memory

POLICY = 4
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
_PROJECT = re.compile(r"([\w·-]+)[」”】》]?$")
_PREFIX = re.compile(
    "(?:请问|请帮我|帮我|请|麻烦|能否|请你)?(?:分别|逐项|详细|简要|依次|再|重新|一起|同时|单独)*"
    "(?:梳理|回查|回忆|记得|查一下|查询|查看|说明|列出|比较|对比|总结|告诉我|核对|看看|介绍|回答|概述)|"
    "请问|关于|请|根据|一下|现在|目前|当前|最新|"
    "原定|最初|最终|更正|纠正|调整|修订|重新确认|确认|补充|约定|记录|确定|撤回|取消原|取消|废止|把|将|"
    "看看|核对|告诉我|我本人|本人|我已?保存的|(?<![不未没别勿])保存的|已保存的|已经|之前的|本轮不用记忆|麻烦"
)
_PENDING = re.compile("待确认|尚未|待定|待解决|遗留|未完成|未决|待处理|待核对|还没定|未确定|未确认|不确定")
_CHANGED = re.compile("更正|纠正|替换为|改[为成]|变更为|以此为准|修订|纠错|取代|调整为|更新为")
_CANCEL = re.compile("废止|撤回|取消|作废|不再(?:使用|采用|按|是)")
_ASSERTED = re.compile(
    "确定|明确|约定|定为|已确认|采用|按.+统计|[日人限号期位][为是]|周[一二三四五六日]交付|[日人期位]定在|"
    "(?:(?:交付日|交货日|例会日|截止日期)(?:本|下|上)?(?:周|星期)[一二三四五六日天]|"
    "统计(?:周期|口径)(?:自然(?:周|月|年|季度)|滚动七天)|估算单位人[时日月])[。!]*$"
)
_TENTATIVE = re.compile(
    "请问|回忆|回查|查询|查一下|列出|说明|总结|是否|哪天|哪些|哪个|几号|什么|如何|怎么|要不要|"
    "对不对|是不是|属不属实|行不行|可不可以|"
    "建议|考虑|能否|可否|[吗呢么吧][。!？?]?$|[?？]$"
)
_CONDITIONAL = re.compile(
    "假[如设]|如果|要是|若[要是将把有按改我能]|除非|例如|比如|举例|示例|假定|听说|据说|他说|她说|转述"
)
_NEGATIVE = re.compile(
    "不要|不应|不宜|不必|不可|不能|不允许|不建议|不需要|拒绝|并非|没有|不对|"
    "(?:未|没|别|勿|禁止|不)(?:再次|再|要|能|会|想|曾|打算|准备|计划|继续|考虑|重新|主动|申请|直接|去)*"
    "(?:改|更正|变更|调整|确认修改|将|把|取消|撤回|废止|作废)|"
    "不生效|不成立|并未|暂缓|仅供参考"
)
_NEGATION = re.compile("不|未|没|别|勿|莫|禁止|严禁|拒绝|否决|否定|非")
_DEPENDENT = re.compile(
    "根据|依据|照上|按上|上述|上面|刚才|上一条|引用|复述|材料|原单|附件|审批|日志|周报|原文|"
    "(?:你|助手|模型)(?:刚|的|说|答|提|讲|回复|回答|给|上次|之前|前面)|以上(?:仅|只|是|为)|"
    "转述|照抄|原话|回复中|回答中|按之前|照旧|同上|沿用前|依前|照前"
)
_QUOTED = re.compile("[“”‘’「」『』\x22\x27`]")
_RETROACTIVE = re.compile("以上|上面|前文|上述|前面|前一句|上一句|上句|刚说的")
_END = re.compile(r"[^\n。！？!?]+[。！？!?]*")
_COMMA = re.compile(r"[,，；;、]")
_AMBIGUOUS = re.compile("或者|二选一|还是|也许|可能|大概|暂拟|周[一二三四五六日]或周")
_DATE = re.compile(
    r"(?:(?:本|下|上)?(?:周|星期)[一二三四五六日天]|(?:\d{4}[-年/.])?\d{1,2}[-月/.]\d{1,2}[日号]?|第\d+天)"
)
_VALUES = {
    "weekday": _DATE,
    "delivery": _DATE,
    "period": re.compile("自然(?:周|月|季度|年)|滚动七天"),
    "unit": re.compile("人[时日月]"),
}
_ARCHIVE = re.compile(
    "(?:我(?:已|已经|曾经)?|已|已经|曾经)(?:保存的|确认的|设置的)|(?<![不未没别勿])保存的|存档(?:中)?的?|已保存|长期记忆中(?:的)?"
)
_COMPARE = re.compile("对比|比较|分别|差异|区别|一致|一样|相同|不同")
_CURRENT = "@"
_MILESTONE = re.compile(
    r"(?:的)?([^，,。？！!?；;]{0,32}?(?:联调|验收|测试|试产|上线|[一二三四五六七八九十0-9]+期|区|批次))"
    r"(?:的)?(?:交付|交货|截止日期|截止时间)"
)


def normalize(text):
    # Parse normalized slices while retaining the original source coordinates.
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _name(raw, label, *, spellings=None):
    # Consume instructions only at the left boundary. Splitting anywhere in
    # the entity turns “系统更新项目” into an implicit reference to a different ID.
    while raw and raw != label:
        skip = memory.SKIP.match(raw)
        if skip:
            if spellings is not None:
                spellings.add(raw)
            raw = raw[skip.end() :]
            continue
        prefix = _PREFIX.match(raw)
        if not prefix:
            break
        if spellings is not None:
            spellings.add(raw)
        raw = raw[prefix.end() :]
    return raw


def projects(text, label=None):
    names = set()
    for i, part in enumerate(normalize(text).split("项目")[:-1]):
        match = _PROJECT.search(part[-96:])
        if match:
            raw = re.sub("^(?:和|与|以及)", "", match[1]) if i else match[1]
            names.add(_name(raw, label))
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
        "当前",
        "目前",
        "现在",
        "查看",
    }


def ambiguous_name(text, attached, catalog):
    for part in normalize(text).split("项目")[:-1]:
        match = _PROJECT.search(part[-96:])
        if not match:
            continue
        # After “请问”, “更正星桥” could itself be the whole project name.
        # Retain every candidate before consuming another instruction.
        spellings = set()
        resolved = _name(match[1], attached, spellings=spellings)
        spellings.add(resolved)
        candidates = [v for v in catalog.values() if v and v in spellings]
        # An explicitly attached ID resolves an exact homonym. Other
        # collisions, including an action prefix that is itself a name,
        # cannot safely be assigned to the active project.
        if candidates and (
            len(set(candidates)) > 1
            or resolved not in candidates
            or (len(candidates) > 1 and attached != resolved)
        ):
            return True
    return False


def compare_stored(text):
    # "分别" can refer to several saved fields. Only a comparison with
    # session facts can justify exposing both sources.
    text = normalize(text)
    return bool(
        _ARCHIVE.search(text)
        and _COMPARE.search(text)
        and re.search("会话|对话|约定|当前(?!项目)|现在|目前|最初|更正后|修改后", text)
    )


def archive_question(text):
    """An unresolved request for a saved value must not use a session correction."""
    text = normalize(text)
    return bool(
        _ARCHIVE.search(text)
        and not compare_stored(text)
        and (fields(text).intersection(memory.PROJECT) or re.search("默认(?:值|设置|项)|设置|偏好", text))
        and re.search(r"请问|查询|查看|查一下|告诉我|显示|核对|多少|多久|多长|什么|哪|[?呢]", text)
    )


def stored_field(text, bound_alias, explicit_source=False):
    """Distinguish an exact archive lookup from an ordinary current-value question."""
    if not (explicit_source or _ARCHIVE.search(text)) or compare_stored(text):
        return text, True
    plain = re.sub("默认(?:值|的)?", "", _ARCHIVE.sub("", text))
    detail = re.fullmatch(
        r"(?:请问|请帮我|请|帮我|麻烦)?(?:告诉我|查看|查询|查一下|显示|核对|给出)?"
        r"(?:(?P<name>[\w·-]{0,32}?)项目(?:的)?)?(?P<field>统计周期|统计口径|例会日|交付日|估算单位)"
        r"(?:的)?(?:是(?:什么|哪个|哪天|多少|怎样的)|[是有]?多(?:久|长)|呢)?",
        plain,
    )
    if not detail:
        return text, True
    name = detail["name"] or ""
    matching = bool(bound_alias) and (
        name in {"", "本", "当前", "这个", "我的"} or conv.digest(name) == bound_alias
    )
    return "已保存的项目" + detail["field"], matching


def _strip_project_names(text, label=None):
    norm = normalize(text)
    for name in sorted(projects(norm, label), key=len, reverse=True):
        if name == label or (
            not name.endswith("的")
            and not (
                _CONDITIONAL.search(name)
                or _NEGATIVE.search(name)
                or _DEPENDENT.search(name)
                or _TENTATIVE.search(name)
                or _CHANGED.search(name)
                or _ASSERTED.search(name)
                or _CANCEL.search(name)
                or _PENDING.search(name)
            )
        ):
            norm = norm.replace(name + "项目", "项目")
    if label:
        norm_label = normalize(label)
        if norm_label and not any(pattern.fullmatch(norm_label) for pattern in FIELDS.values()):
            norm = norm.replace(norm_label + "项目", "项目").replace(norm_label, "")
    return norm


def fields(text, label=None):
    cleaned = _strip_project_names(text, label)
    keys = {key for key, pattern in FIELDS.items() if pattern.search(cleaned)}
    if "delivery" in keys and (part := _MILESTONE.match(cleaned.rsplit("项目", 1)[-1])):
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


def _segments(line, label=None):
    # Do not split a qualifier or negation away from its object. Separate
    # independent clauses only at a second field/project or a distinct question.
    offset = 0
    separators = list(_COMMA.finditer(line))
    if separators:
        tail = normalize(line[separators[-1].end() :])
        if (
            tail
            and _TENTATIVE.search(tail)
            and not (_RETROACTIVE.match(tail) and dependent(tail))
            and not fields(tail, label)
            and not projects(tail, label)
        ):
            yield 0, len(line)
            return
    for i, sep in enumerate(separators):
        next_start = separators[i + 1].start() if i + 1 < len(separators) else len(line)
        rest = normalize(line[sep.end() : next_start])
        if _RETROACTIVE.match(rest) and dependent(rest):
            yield offset, sep.start()
            offset = sep.end()
            continue
        left = normalize(line[offset : sep.start()])
        left_fields = fields(left, label)
        rest_fields = fields(rest, label)
        rest_projects = projects(rest, label)
        distinct_question = bool(
            _TENTATIVE.search(rest)
            and (rest_fields - left_fields or rest_projects - projects(left, label))
        )
        if not rest_fields and not distinct_question:
            continue
        if _CONDITIONAL.search(left) and not _TENTATIVE.search(left) and sep[0] not in "；;":
            continue
        if (
            _TENTATIVE.search(left)
            and left_fields
            and rest_fields
            and not _TENTATIVE.search(rest)
            and (_CHANGED.search(rest) or _ASSERTED.search(rest))
        ):
            yield offset, sep.start()
            offset = sep.end()
            continue
        if not left_fields:
            continue
        if not (
            _ASSERTED.search(left) or _CHANGED.search(left) or _PENDING.search(left) or _CANCEL.search(left)
        ):
            continue
        if sep[0] == "、" and not (_ASSERTED.search(rest) or _CHANGED.search(rest) or _PENDING.search(rest)):
            continue
        if (
            rest_projects
            or distinct_question
            or _ASSERTED.search(rest)
            or _CHANGED.search(rest)
            or _CONDITIONAL.search(rest)
        ):
            yield offset, sep.start()
            offset = sep.end()
    yield offset, len(line)


def _protect_quotes(body):
    if not _QUOTED.search(body):
        return body
    # Do not mistake a full stop inside a quoted statement for its end.
    pairs = {"“": "”", "‘": "’", "「": "」", "『": "』", '"': '"', "'": "'", "`": "`"}
    stack, masked = [], list(body)
    for i, char in enumerate(body):
        if stack and char == stack[-1]:
            stack.pop()
            if not stack and re.search("[。！？!?][”’」』]*$", body[max(0, i - 12) : i]):
                masked[i] = "。"
        elif char in pairs:
            stack.append(pairs[char])
        elif stack:
            masked[i] = "·"
    return "".join(masked)


def dependent(text):
    return bool(_DEPENDENT.search(text) or _CONDITIONAL.search(text) or _QUOTED.search(text))


def _negated_withdrawal(text):
    # Negation can precede an arbitrarily long modifier. Do not require a
    # dictionary of the words between the negation and the withdrawal.
    # Only a separate pending-date qualifier may follow a confirmed cancellation.
    action = _CANCEL.search(text)
    if not action:
        return False
    if _NEGATION.search(memory.SKIP.sub("", text[: action.start()])):
        return True
    after = _PENDING.sub("", text[action.end() :])
    return bool(_NEGATION.search(_CANCEL.sub("", after)))


def _attributions(masked, label):
    """Resolve a backward qualifier to a sentence, a named field, or a whole block."""
    if not _RETROACTIVE.search(normalize(masked)):
        return
    previous = 0
    for sentence in _END.finditer(masked):
        base = sentence.start()
        chars, starts, ends = [], [], []
        for idx, ch in enumerate(masked[base : sentence.end()], base):
            piece = re.sub(r"\s+", "", unicodedata.normalize("NFKC", ch))
            for sub in piece:
                chars.append(sub)
                starts.append(idx)
                ends.append(idx + 1)
        norm_sent = "".join(chars)
        for ref in _RETROACTIVE.finditer(norm_sent):
            ref_start = starts[ref.start()]
            ref_end = ends[ref.end() - 1]
            separator = _COMMA.search(masked, ref_end, sentence.end())
            end = separator.start() if separator else sentence.end()
            if not dependent(normalize(masked[ref_start:end])):
                continue
            suffix = normalize(masked[ref_end:end])
            subject = re.split("仅|只是|是|为|出自|源自|来自|属于", suffix, maxsplit=1)[0]
            start = 0
            if ref[0].endswith("句") or subject in {"这句", "一句", "那句"}:
                start = base if masked[base:ref_start].strip() else previous
            yield start, ref_start, projects(subject, label), fields(subject, label)
        previous = base


def _conflicting_subchanges(text, field):
    if not _COMMA.search(text):
        return False
    base = field.partition("/")[0]
    seen = set()
    for part in _COMMA.split(text):
        part = part.rstrip("。!?")
        if not part or part.startswith("不再") or not _CHANGED.search(part):
            continue
        tail = re.split("改为|改成|调整为|更新为|变更为|替换为|更正为", part)[-1]
        if base in _VALUES:
            vals = _values(tail, field)
            if len(vals) == 1:
                seen.add(next(iter(vals)))
        elif re.search("改为|改成|调整为|更新为|变更为|替换为|更正为|[为是]", part):
            val = re.split("[为是]", tail)[-1]
            if val:
                seen.add(val)
    return len(seen) > 1


def _clauses(body, label):
    masked = _protect_quotes(body)
    attributions = list(_attributions(masked, label))
    for match in _END.finditer(masked):
        line = match[0]
        prior_name = None
        for a, b in _segments(line, label):
            start, end = match.start() + a, match.start() + b
            text = normalize(body[start:end])
            if not text:
                continue
            names = projects(text, label)
            if len(names) > 1:
                continue
            name = next(iter(names), prior_name or label or "")
            if names and (
                name == label
                or not (
                    _CONDITIONAL.match(name)
                    or _NEGATIVE.match(name)
                    or _DEPENDENT.match(name)
                    or _TENTATIVE.match(name)
                )
            ):
                text = text.replace(name + "项目", "项目", 1)
            cleaned_neg = memory.SKIP.sub("", text)
            if dependent(text) or _TENTATIVE.search(text) or _NEGATIVE.search(cleaned_neg) or _negated_withdrawal(text):
                continue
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
            keys = fields(text, label)
            if not keys and kind in CANCELLATIONS and _DATE.search(text):
                keys = {"delivery"}
            if kind in {"assert", "change"} and re.search(
                "(?:交付日|统计周期|估算单位|例会日|确定|改为|为|调整为|更新为|约定|确认)[。!?]*$", text
            ):
                continue
            for field in sorted(keys):
                if any(
                    first <= start < marker
                    and (not names or name in names)
                    and (not targets or field in targets or field.partition("/")[0] in targets)
                    for first, marker, names, targets in attributions
                ):
                    continue
                fact_kind = "uncertain" if kind == "change" and _conflicting_subchanges(text, field) else kind
                yield Fact(start, end, name, field, fact_kind)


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
        if fact.kind in CANCELLATIONS | {"pending"}:
            groups.pop(key, None)
            continue
        if fact.kind not in ("assert", "change"):
            continue
        cur_kind = "reconfirm" if "重新确认" in text else fact.kind
        if key in groups and cur_kind in ("change", "reconfirm") and groups[key][0] == "assert":
            groups.pop(key, None)
        value = effective_value(text, fact.field) or re.split("[为是]", text)[-1]
        entry = groups.get(key)
        if entry is None:
            groups[key] = [cur_kind, value, [index]]
        else:
            _, first, indices = entry
            if value != first or indices[-1] in conflicts:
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
    db.execute(
        "DELETE FROM conversation_fact_progress WHERE conversation=? OR substr(conversation,instr(conversation,':')+1)=?",
        (cid, cid),
    )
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


def effective_value(text, field):
    """Comparable current value, never the left hand side of a replacement."""
    text = normalize(text).rstrip("。!?")
    tail = re.split("改为|改成|调整为|更新为|变更为|替换为|更正为", text)[-1]
    # Explicit retirement of a previous value is not a second appointment.
    tail = re.split("[,;]不再", tail)[0]
    values = _values(tail, field)
    if values:
        return next(iter(values)) if len(values) == 1 else None
    return re.split("[为是]", tail)[-1] or None


def _values(text, field):
    pattern = _VALUES.get(field.partition("/")[0])
    if pattern is None:
        return set()
    return {v.replace("星期", "周").replace("周天", "周日") for v in pattern.findall(text)}


def record(db, row, opts, *, immediate=False):
    if "project" not in opts:
        return
    pid = opts["project"]
    label = normalize(memory.bound_label(db, row["subject"], pid) or "")
    if pid and opts.get("projectAlias") != conv.digest(label):
        return
    clauses = list(parse(row["prompt"], label))
    if not clauses:
        return
    # The actual predecessor can be on a later migration page. Preserve
    # the immutable intake and owner statement until all earlier events
    # are available in order. No live text or consent is fabricated.
    if not immediate and db.execute(
        """UPDATE conversation_fact_progress SET target=?
           WHERE conversation=? AND epoch=? AND through<target AND target<?""",
        (row["ticket"], _progress_key(row["conversation"]), row["epoch"], row["ticket"]),
    ).rowcount:
        db.execute(
            """UPDATE conversation_turn_contexts SET options=json_set(options,'$.pendingFacts',?)
               WHERE turn=?""",
            (_pending_stamp(row, opts), row["id"]),
        )
        return
    entries = ((fact, project_key(fact.name, label), int(_standalone(row, opts, fact))) for fact in clauses)
    _store(db, row, opts, entries)


def defer(db, row, opts):
    if "project" in opts:
        db.execute(
            """UPDATE conversation_turn_contexts SET options=json_set(options,'$.pendingFacts',?)
               WHERE turn=?""",
            (_pending_stamp(row, opts), row["id"]),
        )
    key = _progress_key(row["conversation"])
    existing = db.execute(
        "SELECT through,target FROM conversation_fact_progress WHERE conversation=? AND epoch=?",
        (key, row["epoch"]),
    ).fetchone()
    if existing:
        db.execute(
            """UPDATE conversation_fact_progress SET through=min(through,?), target=max(target,?)
               WHERE conversation=? AND epoch=?""",
            (row["ticket"] - 1, row["ticket"], key, row["epoch"]),
        )
    else:
        db.execute(
            """INSERT INTO conversation_fact_progress(conversation,epoch,through,target,incomplete)
               VALUES(?,?,?,?,0)""",
            (key, row["epoch"], 0, row["ticket"]),
        )


def advance_progress(db, row):
    key = _progress_key(row["conversation"])
    db.execute(
        """UPDATE conversation_fact_progress SET through=?, target=?
           WHERE conversation=? AND epoch=? AND through>=target AND target<?""",
        (row["ticket"], row["ticket"], key, row["epoch"], row["ticket"]),
    )


def incomplete_watermark(db, row):
    progress = db.execute(
        "SELECT through,target,incomplete FROM conversation_fact_progress WHERE conversation=? AND epoch=?",
        (_progress_key(row["conversation"]), row["epoch"]),
    ).fetchone()
    if not progress:
        return 0
    return progress["target"] if progress["through"] < progress["target"] else progress["incomplete"]


def _pending_stamp(row, opts):
    return conv.digest(
        POLICY,
        row["id"],
        scope(row, opts["project"]),
        row["ticket"],
        opts.get("projectRevision"),
        opts.get("projectAlias"),
        opts.get("projectNamesVersion"),
        row["input_hash"],
        row["prompt"],
        row["answer"],
    )


def _standalone(row, opts, fact):
    """Only a positively identified owner statement may outlive its answer's inputs."""
    statement = normalize(row["prompt"][fact.start : fact.end])
    if fact.name:
        statement = statement.replace(fact.name + "项目", "项目", 1)
    return (
        opts.get("projectState") == ("bound" if opts["project"] else "unbound")
        and "projectRevision" in opts
        and not dependent(statement)
        and bool(
            _ASSERTED.search(statement)
            or _CHANGED.search(statement)
            or _PENDING.search(statement)
            or _CANCEL.search(statement)
        )
    )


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
            """SELECT ticket,start,turn,end,kind FROM conversation_fact_index
               WHERE scope=? AND policy=? AND project=? AND field=? AND (ticket,start)<(?,?)
               ORDER BY ticket DESC,start DESC LIMIT 1""",
            (identity, POLICY, key, fact.field, row["ticket"], fact.start),
        ).fetchone()
        if fact.kind in CANCELLATIONS and not _matches_active(db, row, opts["project"], fact, before):
            continue
        prior = (before["ticket"], before["start"]) if before else (None, None)
        stamp = checksum(
            row, opts, identity, key, fact.start, fact.end, fact.field, fact.kind, independent, prior=prior
        )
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


_CANCEL_QUAL = re.compile("原定|原先|原有|原来|之前|此前|旧|原|现有|当前|最新")
_CANCEL_FILLER = re.compile(
    "项目|本|该|这个|那个|这一|这项|作为|担任|一职|职位|职务|安排|约定|记录|设定|设置|[的为是由，,。；;、:：\"'“”‘’「」『』]"
)


def _cancel_target(text, field, name):
    norm = memory.SKIP.sub("", normalize(text))
    if name:
        norm = norm.replace(normalize(name) + "项目", "项目", 1)
    head = re.split("[,;，；]", norm)[0] if _PENDING.search(norm) else norm
    base = field.partition("/")[0]
    cleaned = _CANCEL.sub("", head)
    cleaned = _CANCEL_QUAL.sub("", cleaned)
    if base in FIELDS:
        cleaned = FIELDS[base].sub("", cleaned)
    return _CANCEL_FILLER.sub("", cleaned)


def _matches_active(db, row, pid, fact, before):
    if not before or before["kind"] not in ("assert", "change"):
        return False
    previous = db.execute(
        """SELECT f.*,t.*,t.ticket AS source_ticket,c.options FROM conversation_fact_index f
           JOIN conversation_turns t ON t.id=f.turn JOIN conversation_turn_contexts c ON c.turn=f.turn
           WHERE f.turn=? AND f.policy=? AND f.start=? AND f.field=?
             AND t.subject=? AND t.conversation=? AND t.epoch=?""",
        (
            before["turn"],
            POLICY,
            before["start"],
            fact.field,
            row["subject"],
            row["conversation"],
            row["epoch"],
        ),
    ).fetchone()
    if not previous or not verified(previous, pid):
        return False
    raw_slice = row["prompt"][fact.start : fact.end]
    values = _values(normalize(raw_slice), fact.field)
    if not values:
        base = fact.field.partition("/")[0]
        if base not in _VALUES:
            target = _cancel_target(raw_slice, fact.field, fact.name)
            if target:
                prev_slice = previous["prompt"][previous["start"] : previous["end"]]
                active = effective_value(prev_slice, fact.field)
                if active and base in FIELDS:
                    active = _CANCEL_FILLER.sub("", FIELDS[base].sub("", active))
                return bool(active) and target == active
            return not re.search("原定|原先|原来|旧|之前|此前", normalize(raw_slice))
        return "原定" not in raw_slice
    # Only compare the active value, never a substring on the superseded
    # side of a "changed from ... to ..." declaration.
    return values == {effective_value(previous["prompt"][previous["start"] : previous["end"]], fact.field)}


def checksum(
    row, opts, identity, key, start, end, field, kind, independent, *, policy=POLICY, prior=(None, None)
):
    proof = ()
    if policy >= 4:
        proof = (
            opts.get("projectState"),
            opts.get("projectAlias"),
            opts.get("projectNamesVersion"),
            *prior,
            effective_value(row["prompt"][start:end], field),
        )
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
        *proof,
    )


def _reindex(db, source, eligible, *, summarize=None):
    """Re-parse only verified text. A new clause cannot inherit a sibling's standalone grant."""
    try:
        opts = json.loads(source["options"] or "{}")
    except (TypeError, ValueError):
        opts = None
    if isinstance(opts, dict) and "pendingFacts" in opts:
        if "project" not in opts:
            return "permanent"
        pid = opts["project"]
        if opts["pendingFacts"] != _pending_stamp(source, opts) or source["state"] != "answered":
            return "permanent"
        if pid:
            label = normalize(memory.bound_label(db, source["subject"], pid) or "")
            if opts.get("projectAlias") != conv.digest(label):
                return "permanent"
        from . import conversation_compaction

        if not conversation_compaction._OMIT.search(source["prompt"]) and not conversation_compaction.only_current(
            source["prompt"]
        ):
            record(db, source, opts, immediate=True)
        if summarize and source["spans"] is None:
            summarize(db, source)
        db.execute(
            """UPDATE conversation_turn_contexts SET options=json_remove(options,'$.pendingFacts')
               WHERE turn=?""",
            (source["id"],),
        )
        return "ok"
    clauses = list(parse(source["prompt"]))
    previous = db.execute(
        "SELECT * FROM conversation_fact_index WHERE turn=? AND policy IN (2,3) ORDER BY policy",
        (source["id"],),
    ).fetchall()
    if not clauses and not previous:
        return "ok"
    if not isinstance(opts, dict) or "project" not in opts:
        return "permanent"
    pid = opts["project"]
    origins = {}
    for old in previous:
        proof = {**source, **old, "source_ticket": source["ticket"]}
        if not verified(proof, pid, policy=old["policy"]):
            return "permanent"
        origins[old["start"], old["end"], old["field"]] = old
    entries = []
    whole_readable = None
    for fact in clauses:
        old = origins.get((fact.start, fact.end, fact.field))
        if pid and fact.name:
            if not opts.get("projectAlias"):
                # Legacy rows do not attest which exact label the owner saw.
                # A previously collapsed action word cannot stand in for that evidence.
                return "permanent"
            key = conv.digest(_CURRENT if conv.digest(fact.name) == opts["projectAlias"] else fact.name)
        else:
            key = conv.digest(_CURRENT) if pid else project_key(fact.name, None)
        if (
            old
            and old["independent"]
            and key == old["project"]
            and _standalone(source, opts, fact)
            and (fact.name or not pid or "projectAlias" in opts)
        ):
            entries.append((fact, key, 1))
            continue
        if whole_readable is None:
            if not source["spans"]:
                whole_readable = "permanent"
            else:
                verdict = eligible(source)
                whole_readable = verdict if isinstance(verdict, str) else ("ok" if verdict else "permanent")
        if whole_readable != "ok":
            return whole_readable
        entries.append((fact, key, 0))
    _store(db, source, opts, entries)
    return "ok"


def validate_dependency(db, source, digest):
    """Recheck all independently quoted spans. A changed predecessor, scope
    or policy cannot be hidden by a still-matching whole-message hash."""
    try:
        policy, expected = json.loads(digest)
        if policy != POLICY or not expected or len(expected) > 24:
            return False
        opts = options(db, source)
        for start, field, stamp in expected:
            item = db.execute(
                "SELECT * FROM conversation_fact_index WHERE turn=? AND policy=? AND start=? AND field=?",
                (source["id"], policy, start, field),
            ).fetchone()
            if not item or not item["independent"] or item["digest"] != stamp:
                return False
            proof = {**source, **item, "source_ticket": source["ticket"], "options": json.dumps(opts)}
            if not verified(proof, opts["project"]):
                return False
        return True
    except (KeyError, TypeError, ValueError):
        return False


def rebuild(db, row, eligible, *, summarize=None):
    """Bounded, idempotent migration slices preserve older policies' original proofs."""
    cid = row["conversation"]
    progress_key = _progress_key(cid)
    progress = db.execute(
        "SELECT * FROM conversation_fact_progress WHERE conversation=? AND epoch=?",
        (progress_key, row["epoch"]),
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
                 SELECT 1 FROM conversation_fact_index f WHERE f.turn=t.id AND f.policy IN (2,3)))
           ORDER BY t.ticket LIMIT 100""",
        (row["subject"], cid, row["epoch"], through, target, POLICY),
    ).fetchall()
    deferred_at = None
    for source in page:
        verdict = _reindex(db, source, eligible, summarize=summarize)
        if verdict == "temporary":
            deferred_at = source["ticket"] - 1
            break
        if verdict != "ok":
            incomplete = source["ticket"]
    if deferred_at is not None:
        through = max(through, deferred_at)
    else:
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
        params = (
            identity,
            POLICY,
            key,
            field,
            row["ticket"],
            row["subject"],
            row["conversation"],
            row["epoch"],
        )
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
                prior=(source["prior_ticket"], source["prior_start"]),
            )
        )
    except (TypeError, ValueError):
        return False
