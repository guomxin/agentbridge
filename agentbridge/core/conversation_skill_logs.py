"""Read the current, bounded log scope for a shared skill. Never inherit a task or its filters."""

import json
import re
from datetime import date, datetime, timedelta, timezone

from agentbridge.database.content import LOSSLESS
from agentbridge.database.independent import IndependentDatabase
from agentbridge.database.sources import Sources

from . import conversation_log_evidence as evidence, skill_turn
from .conversation_controls import enabled
from .business_skills import SkillRejected
from .oa_query_temporal import calendar_week
from .skill_observations import page_receipt, record_page, record_round

LOG_READS = skill_turn.LOG_READS
QUERY, CONTENT = LOG_READS
COMMENTS = "database.comments.analyze"
_PROJECT = re.compile(
    r"(?:(?:仅|只)(?:限|看|查|按))?项目(?:编号|ID)[:=]?([1-9][0-9]{0,18})(?![0-9A-Za-z_.-])", re.I
)
_ADDITIONAL_ID = re.compile(
    r"(?:人员编号|员工编号|用户编号|用户ID|项目编号|项目ID)[:=]?[0-9]+(?:以及|和|或|及|[,、;/+])[0-9]", re.I
)
_COMMENT = re.compile(r"评论|评语|留言")
_COMMENT_DATE = re.compile(
    r"(?:评论|留言|评语)的?(?:(?:发表|发布|创建|提交|发送)的?)?(?:时间|日期)"
    r"|(?:评论|留言|评语)(?:发表|发布|创建)于|(?:发表|发布|创建)的(?:评论|留言|评语)"
)
_LOG_DATE = re.compile(r"日志的?(?:(?:填写|填报)的?)?(?:日期|时间)")
_STRICT = re.compile(r"同一时[点刻]|一致性快照|严格快照|冻结快照")
_COMMENT_FAILURE = "未能核实完整评论或评论权限，不能判断是否完成。请核对来源、日志日期和授权。"


def project(text):
    match = _PROJECT.findall(text)
    if len(match) == 1 and int(match[0]) < 2**63 and not _ADDITIONAL_ID.search(skill_turn._DAY.sub(" ", text)):
        return match[0]
    return None


def comments(text):
    return bool(_COMMENT.search(text))


def basis(text, default="log_date"):
    if _COMMENT_DATE.search(text):
        if _LOG_DATE.search(text):
            raise SkillRejected("SKILL_LOG_SCOPE", "请只指定日志日期或评论发表日期中的一种。未重新查询。")
        return "comment_created_at"
    return "log_date" if _LOG_DATE.search(text) else default


def require_readable(text):
    if _STRICT.search(text):
        raise SkillRejected("SKILL_LOG_SCOPE", "当前只能核实读取期间的范围，无法提供严格同一时点的结论。")


_UNCONFIRMED = "未能核实完整日志或授权已变化。请缩小范围或检查来源后重新提问。"
_SCOPE = (
    "请明确一个已获准的数据源、一个人员编号和一个日期或自然周。"
    "可指定一个项目编号。无法识别或不支持的筛选条件请移除后再查。"
)
_RELATIVE = re.compile("今天|今日|昨天|昨日|前天|本周|这周|上周")
_DAYS = {"今天": 0, "今日": 0, "昨天": 1, "昨日": 1, "前天": 2}
_ISO = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
FIXED_WEEK = rf"自然周\({_ISO}至{_ISO}\)"

# Recognize the entire request. Extracting only an ID or a date would discard
# extra selectors (including a second number without another field label).
_REQUEST_WORD = re.compile(
    r"请|帮我|帮忙|麻烦|为我|给我|一下|看看|我本人|本人|我的|使用|采用|调用|助手|日志总结与事项复核|"
    rf"{skill_turn.LOG_FORMAT}|"
    r"查询|查看|查阅|读取|查下|查一下|查|列出|归纳|概括|总结|汇总|分析|整理成|整理|复核|核实|核对|确认|"
    r"复盘|具体工作进展|工作进展|重点工作|工作内容|工作情况|工作|日志|记录|内容|全部|所有|当天|当日|那天|做了什么|忙了哪些|"
    r"仅依据|只依据|仅根据|只根据|仅凭|只凭|依据|根据|基于|判断|是否|有没有|有无|已经|完成|办结|落实|"
    r"(?:只|仅)(?:看|查|读)(?:评论|评语|留言)|评论|评语|留言|任务|事项|为准|"
    r"并且|并|然后|简要|简短|简洁|分点|要点|列为|"
    r"[1-9一二三四五六七八九十](?:个)?(?:条要点|句话|句|段)|"
    r"[ ,。;!?、:()的在于中里从下按以用为将把来上了吗呢吧]"
)
_TOPIC = re.compile(
    r"(?:追踪|跟踪)[\u4e00-\u9fffA-Za-z0-9]{1,36}(?:进展|进度|情况)"
    r"|(?:寻找|查找|搜索)[\u4e00-\u9fffA-Za-z0-9]{1,36}(?:相似|类似)案例"
)
_UNSUPPORTED = re.compile(
    r"提交|填报|填写|删除|修改|待办|授权|举例|模板|翻译|复述|假设|假定|模拟|不要|禁止|全体|部门|所有人|范围外|"
    r"项目|只限|仅限|关键[字词]|日报|周报|本月|上月|明天|前[一二三四五六七八九十0-9]+天|"
    r"标题|包含|排除|筛选|状态|编号|以外|[至到]\d+月"
)


def _analysis_text(text, sid, name):
    source = rf"(?:{re.escape(skill_turn._normalize(name))}|{re.escape(sid)})"
    text = re.sub(rf"(?:(?:数据源|来源)(?:为|是|ID)?[:=]?)?{source}", " ", text)
    for selector in (skill_turn._OWNER, skill_turn._DAY, _RELATIVE, _PROJECT, _COMMENT_DATE, _LOG_DATE):
        text = selector.sub(" ", text)
    # A tracking/search topic tells the assistant what to analyze in a
    # complete daily log. It cannot supply a row selector.
    return re.sub(r"^(?:请)?(追踪|跟踪)(.{1,120}?日志[中里])", r"\2\1", text)


def _known_request(text, sid, name):
    """Only presentation and analysis may remain after consuming the scope."""
    text = _analysis_text(text, sid, name)
    if _UNSUPPORTED.search(text):
        return False
    text = _TOPIC.sub(" ", text)
    pos = 0
    while pos < len(text):
        word = _REQUEST_WORD.match(text, pos)
        if not word:
            return False
        pos = word.end()
    return True


def window(when, today):
    """Resolve a single calendar expression at admission time in both paths."""
    if re.fullmatch(FIXED_WEEK, when):
        try:
            start, last = map(date.fromisoformat, re.findall(_ISO, when))
            if (start.weekday() or not 0 <= (last - start).days < 7 or last > today or last == date.max):
                raise ValueError
        except ValueError as exc:
            raise SkillRejected("SKILL_LOG_INVALID_DATE", "请从周一开始，结束日不超过该周周日和今天。未查询。") from exc
    elif when in ("本周", "这周", "上周"):
        start, last = calendar_week(today, previous=when == "上周")
    elif when in _DAYS:
        start = last = today - timedelta(days=_DAYS[when])
    else:
        try:
            start = last = date(*map(int, re.findall("[0-9]+", when)))
            if last == date.max:
                raise ValueError
        except ValueError as exc:
            raise SkillRejected("SKILL_LOG_INVALID_DATE", "指定日期无效，请检查年月日。未重新查询。") from exc
    return start.isoformat(), (last + timedelta(days=1)).isoformat()


def _require(condition):
    if not condition:
        raise SkillRejected("SKILL_EVIDENCE_INVALID", _UNCONFIRMED)


def _source(catalog, text, allowed, requested):
    # Do not substitute an assigned/default source for one the user named.
    names = catalog["source_names"]
    named = skill_turn._source(catalog, text)
    supplied = requested or (allowed[0] if len(allowed) == 1 else None)
    if named:
        label = re.escape(skill_turn._normalize(names[named]))
        rest = re.sub(rf"(?:(?:来源|数据源)(?:为|是|ID)?[:=]?)?(?:{label}|{re.escape(named)})", "", text)
        if (
            named in allowed
            and (not requested or requested == named)
            and not re.search(r"库|来源|数据源|换源|跨源", rest)
        ):
            return named
        return None
    if re.search(r"库|数据源|来源|跨源|换源|[a-z]+_[a-z_]+", text, re.I) or any(
        sid in text or skill_turn._normalize(name) in text for sid, name in names.items()
    ):
        return None
    return supplied if supplied in allowed else None


def scope_for(catalog, question, allowed, requested, today, *, explicit_source=False):
    """Accept exactly one owner and day or named-source calendar week."""
    text = skill_turn._normalize(question)
    require_readable(text)
    # An editable, fixed calendar week may represent an earlier partial
    # week. Reuse all the normal week checks without reinterpreting it today.
    fixed = re.findall(FIXED_WEEK, text)
    if fixed:
        if len(fixed) != 1 or not explicit_source:
            raise SkillRejected("SKILL_LOG_SCOPE", _SCOPE)
        text = text.replace(fixed[0], "本周")
    sid = _source(catalog, text, allowed, requested)
    if not sid or skill_turn._NO_FETCH.search(text) or "日志" not in text:
        raise SkillRejected("SKILL_LOG_SCOPE", _SCOPE)
    if skill_turn.broken_selector(text) or _ADDITIONAL_ID.search(skill_turn._DAY.sub(" ", text)) or not _known_request(
        text, sid, catalog["source_names"][sid]
    ):
        raise SkillRejected("SKILL_LOG_SCOPE", _SCOPE)
    owners = skill_turn._OWNER.findall(text)
    dates = skill_turn._DAY.findall(text) + _RELATIVE.findall(text)
    pid = project(text)
    if (
        len(owners) != 1
        or owners[0].startswith("0")
        or int(owners[0]) >= 2**63
        or len(dates) != 1
        or ("项目" in text and not pid)
    ):
        raise SkillRejected("SKILL_LOG_SCOPE", _SCOPE)
    if (dates[0] in ("上周", "本周", "这周") and skill_turn._source(catalog, text) != sid
            and not (explicit_source and requested == sid)):
        raise SkillRejected(
            "SKILL_LOG_SCOPE", "按自然周查询，请在本轮选择来源或在问题中写出来源名称。会话默认来源不能代替本次确认。"
        )
    start, end = window(fixed[0] if fixed else dates[0], today)
    scope = dict(source_id=sid, owner_id=owners[0], start_date=start, end_date_exclusive=end)
    if pid:
        scope["project_id"] = pid
    if comments(text):
        scope["date_basis"] = basis(text)
    return scope


def retry_command(item, profile, scope, question, name):
    """Rebuild only verified fields. Never echo a prompt or a model answer."""
    sid = scope["source_id"]
    owner = "人员编号" + scope["owner_id"]
    if "project_id" in scope:
        owner += "，项目编号" + scope["project_id"]
    prefix = (f"只使用技能 ID：{item['id']}@{item['version']}，模式：{profile}，来源：{sid}，请求：")

    def week(start, end):
        return f"自然周（{start}至{date.fromisoformat(end) - timedelta(days=1)}）"

    start, end = scope["start_date"], scope["end_date_exclusive"]
    if scope.get("weekly") == "compare":
        pivot = scope["boundary"]
        kind = "工单号" if scope.get("ticket") else "事项"
        topic = f"中的{kind}「{scope['keyword']}」" if "keyword" in scope else ""
        return (prefix + f"请核对{owner}{week(start, pivot)}的工作日志{topic}，"
                f"补查{week(pivot, end)}日志核对后续。")
    if scope.get("weekly") == "draft":
        return prefix + f"请根据{owner}{week(start, end)}的工作日志生成周报草稿。"
    when = start if (date.fromisoformat(end) - date.fromisoformat(start)).days == 1 else week(start, end)
    text = re.sub(FIXED_WEEK, "本周", skill_turn._normalize(question))
    topics = _TOPIC.findall(_analysis_text(text, sid, name))
    if topics:
        return prefix + f"请根据{owner}在{when}的工作日志，" + "，".join(topics) + "。"
    return prefix + f"请总结{owner}在{when}的工作日志。"


def readable(capability):
    return enabled("comments-read" if capability == COMMENTS else "logs-read")


def source_revision(home, subject, sid, capability=QUERY):
    """Only persist revisions, never the source connection or credentials."""
    _require(capability in (*LOG_READS, COMMENTS) and readable(capability))
    grant = IndependentDatabase(home).grants.authorize(subject, capability, sid)
    source = Sources(home, initialize=False).get(sid)
    _require(source["state"] == "enabled")
    available = set(grant["capabilities"]).intersection(Sources.capabilities(source["active"]))
    _require({capability, "database.directory"} <= available and available.intersection(LOG_READS))
    return {"grant": grant["revision"], "source": source["revision"]}


def _page(result, scope, arguments, capability):
    _require(result.get("source_id") == scope["source_id"] and result.get("capability") == capability)
    evidence.check_page(result, "asc" if capability == COMMENTS else "desc", scope.get("date_basis", "log_date"))
    page = page_receipt(capability, arguments, result)
    _require(
        page
        and result.get("has_more") is bool(result.get("next_cursor"))
        and result.get("truncated") is result["has_more"]
    )
    rows = result["rows"]
    _require(result.get("content_complete") is all(row.get("content_complete", True) for row in rows))
    for row in rows:
        _require(
            str(row.get("user_id")) == scope["owner_id"] and re.fullmatch("[1-9][0-9]*", str(row.get("id")))
        )
        kind = "comment" if capability == COMMENTS else "log"
        _require(row["evidence_id"] == f"{scope['source_id']}:{kind}:{row['id']}")
        if scope.get("project_id"):
            _require(str(row.get("project_id")) == scope["project_id"])
        if "parent" in scope:
            _require(evidence.parent(row, capability == COMMENTS) == scope["parent"])
        stamp = row["log_date"]
        if capability == COMMENTS:
            _require(result.get("date_basis") == scope["date_basis"] and row.get("work_log_id"))
            posted = datetime.fromisoformat(row["created_at"])
            _require(posted.tzinfo is None)
            if scope["date_basis"] == "comment_created_at":
                stamp = posted.date().isoformat()
        _require(
            date.fromisoformat(stamp).isoformat() == stamp
            and scope["start_date"] <= stamp < scope["end_date_exclusive"]
        )
    return rows, page["matching"], result.get("next_cursor")


# The same immutable bundle also serves hosts that fetch their own evidence.
# Keep its analysis and citation rules. The central reader owns all retrieval.
_ANALYSIS_STEPS = {
    "log-review": (3, 4),
    "issue-tracking": (2, 3, 4),
    "similar-cases": (2, 4, 5),
}


def analysis_guide(binding):
    """Use the approved analysis sections without instructing a second tool call."""
    resources = binding["snapshot"]["resources"]
    sections = dict(re.findall(r"(?ms)^([0-9]+)\. (.*?)(?=^[0-9]+\. |\Z)", resources["SKILL.md"]))
    rules = resources["references/evidence.md"].partition("## 结论核对")[2].strip()
    selected = [sections.get(str(n), "").strip() for n in _ANALYSIS_STEPS[binding["skill_id"]]]
    _require(rules and all(selected))
    return (
        "## SKILL.md\n\n统一会话只分析中央已读取的本轮材料。仅报告实际日期范围、记录数和读取时间。"
        "记录读完不保证语义无遗漏。只引用材料中实际提供的日期或证据编号，不补写作者、链接或未提供的字段。\n\n"
        + "\n\n".join(selected)
        + "\n\n## references/evidence.md\n\n" + rules
    )


def coverage_note(sid, scope, count):
    kind = "评论" if "date_basis" in scope else "日志"
    note = (f"中央读取范围从 {scope['start_date']} 至 {scope['end_date_exclusive']}（不含），"
            f"共读取 {count} 条{kind}。请区分读取数量和筛选后的相关数量。")
    if count == 0:
        note += ("明确告知该范围未查到记录，不能推断没有工作或事项已完成。建议核对来源、人员编号和日期，"
                 "需要更换范围时请用户明确指定，本轮不自动扩大查询。")
    if sid == "similar-cases":
        note += ("按对象和日期在上述记录内核对进展，分别统计日志数和归并后的直接相关案例数。"
                 "本轮未另行补查，请明确说明，不能声称执行过分词检索、二次查询或核实了范围外的结果。")
    return note


def read_logs(service, subject, binding, scope, authorize, *, windows=None):
    """Recheck every actual read and fail closed on drift, partial pages or excess material."""
    sid = scope["source_id"]
    runtime = IndependentDatabase(service.home)
    owner = int(scope["owner_id"])
    base = {
        "user_id": owner if owner < 2**53 else scope["owner_id"],
        "max_chars": 14000,
        "evidence_format": LOSSLESS,
        "start_date": scope["start_date"],
        "end_date_exclusive": scope["end_date_exclusive"],
    }
    comment = "date_basis" in scope
    capability = COMMENTS if comment else scope.get("read_path", QUERY)
    _require(capability in (*LOG_READS, COMMENTS))
    column = "created_at" if comment else "log_date"
    if comment:
        base.update(date_basis=scope["date_basis"], mode="feedback")
    elif capability == CONTENT:
        # The content endpoint defaults to ascending pages. Keep the same
        # descending order and lossless parent/fragment checks as logs.query.
        base.update(order="desc", mode="summary")
    if scope.get("project_id"):
        base["project_id"] = scope["project_id"]
    if scope.get("weekly") and scope.get("keyword"):
        base["keyword"] = scope["keyword"]
    if "parent" in scope:
        base["log_id"] = scope["parent"]["id"]
    logs, parents = {}, {}
    stats = dict(
        capability=capability,
        transport=LOSSLESS,
        date_basis=base.get("date_basis", "log_date"),
        pinned="parent" in scope,
        pages=0,
        fragments=0,
        requested=0,
        calls=0,
        received=0,
        parents=0,
        matching=None,
        returned=0,
        coverage="unknown",
        stop="unverified",
        started=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )

    def fetch(**extra):
        stats["requested"] += 1
        if stats["calls"] + sum(r["calls"] for r in windows or ()) >= 16:
            stats.update(stop="read_limit", coverage="partial")
            _require(False)
        _require(readable(capability) and authorize())
        arguments = {**base, **extra}
        service.user_grants.require_tool(
            subject, "database_execute", {"capability": capability, "source_id": sid}
        )
        stats["calls"] += 1
        try:
            result = runtime.execute(subject, capability, arguments, sid)
        except (RuntimeError, OSError):
            stats.update(coverage="unknown", stop="read_failed")
            raise
        stats["received"] += 1
        _require(readable(capability) and authorize())
        checked = _page(result, scope, arguments, capability)
        record_page(service.skills, subject, binding["binding_id"], capability, arguments, result)
        stats["fragments" if "text_offset" in extra else "pages"] += 1
        return checked

    try:
        rows, total, cursor = fetch()
        stats["matching"] = total
        last = None
        cursor_scope = None
        while True:
            for row in rows:
                identity = str(row["id"])
                key = (row[column], int(identity))
                _require(identity not in logs and (last is None or (key > last if comment else key < last)))
                last = key
                parent = evidence.parent(row, comment)
                body = evidence.body(row, fetch, comment)
                _require(parents.setdefault(parent["id"], parent) == parent)
                stats["parents"] = len(parents)
                logs[identity] = {"date": row[column], "content": body}
                if comment:
                    logs[identity]["log_date"] = row["log_date"]
                else:
                    logs[identity]["evidence"] = row["evidence_id"]
                stats["returned"] += 1
            if not cursor:
                _require(len(logs) == total)
                break
            _require(
                isinstance(cursor, dict)
                and rows
                and len(logs) < total
                and cursor.get("scope")
                and cursor.get("date") == rows[-1][column]
                and str(cursor.get("id")) == str(rows[-1]["id"])
                and cursor_scope in (None, cursor["scope"])
            )
            cursor_scope = cursor["scope"]
            rows, count, cursor = fetch(after=cursor)
            _require(rows and count == total)
        _require(readable(capability) and authorize())
        if "parent" in scope and not comment and not total:
            _require(False)
        stats.update(coverage="complete" if total else "empty", stop="end")
    except (
        KeyError,
        ValueError,
        TypeError,
        PermissionError,
        AttributeError,
        SkillRejected,
        RuntimeError,
        OSError,
    ) as exc:
        if stats["stop"] == "unverified":
            stats.update(coverage="invalid", stop="inconsistent_or_unavailable")
        raise SkillRejected("SKILL_EVIDENCE_INVALID", _COMMENT_FAILURE if comment else _UNCONFIRMED) from exc
    finally:
        stats["finished"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if windows is None:
            record_round(service.skills, subject, binding["binding_id"], stats)
        else:
            # A fixed two-period comparison has one load and one terminal
            # receipt, with the component windows kept separately.
            windows.append({**stats, "start_date": scope["start_date"],
                            "end_date_exclusive": scope["end_date_exclusive"]})
    if comment and not total:
        raise SkillRejected("SKILL_EVIDENCE_INVALID", "该范围未查到评论，不能据此判断是否完成。请核对来源、人员编号、日期及所选日期口径。")
    if comment and all(re.fullmatch(r"(?:已?收到|知悉|已阅|好的)?[，,。！!\s]*", x["content"].strip()) for x in logs.values()):
        raise SkillRejected("SKILL_EVIDENCE_INVALID", "评论仅表示收到或没有提供完成证据，不能据此判断是否完成。")
    fields = ("start_date", "end_date_exclusive", "date_basis") if comment else (
        "source_id", "start_date", "end_date_exclusive", "owner_id", "project_id"
    )
    return json.dumps(
        {
            **{k: scope[k] for k in fields if k in scope},
            "read_window_utc": {"started": stats["started"], "finished": stats["finished"]},
            "count": total,
            "comments" if comment else "logs": list(logs.values()),
        },
        ensure_ascii=False,
    ), parents
