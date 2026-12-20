"""Read the current, bounded log scope for a shared skill. Never inherit a task or its filters."""

import json
import re
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256

from agentbridge.database.independent import IndependentDatabase
from agentbridge.database.sources import Sources

from . import skill_turn
from .business_skills import SkillRejected
from .oa_query_temporal import calendar_week
from .skill_observations import page_receipt, record_page, record_round

QUERY = "database.logs.query"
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

# Recognize the entire request. Extracting only an ID or a date would discard
# extra selectors (including a second number without another field label).
_REQUEST_WORD = re.compile(
    r"请|帮我|帮忙|麻烦|为我|给我|一下|看看|我本人|本人|我的|使用|采用|调用|助手|日志总结与事项复核|"
    r"(?:用|分成|写成|列成|整理成|总结成|概括成)[1-9一二三四五六七八九十](?:个)?(?:点|条|句话|句|段)|"
    r"查询|查看|查阅|读取|查下|查一下|列出|归纳|概括|总结|汇总|分析|整理成|整理|复核|核实|核对|确认|"
    r"重点工作|工作内容|工作情况|工作|日志|记录|内容|全部|所有|当天|当日|那天|做了什么|忙了哪些|"
    r"仅依据|只依据|仅根据|只根据|仅凭|只凭|依据|根据|基于|判断|是否|有没有|有无|已经|完成|办结|落实|"
    r"(?:只|仅)(?:看|查|读)(?:评论|评语|留言)|评论|评语|留言|任务|事项|为准|"
    r"并且|并|然后|简要|简短|简洁|分点|要点|列为|"
    r"[1-9一二三四五六七八九十](?:个)?(?:点|条要点|句话|句|段)|"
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


def _known_request(text, sid, name):
    """Only presentation and analysis may remain after consuming the scope."""
    source = rf"(?:{re.escape(skill_turn._normalize(name))}|{re.escape(sid)})"
    text = re.sub(rf"(?:(?:数据源|来源)(?:为|是|ID)?[:=]?)?{source}", " ", text)
    for selector in (skill_turn._OWNER, skill_turn._DAY, _RELATIVE, _PROJECT, _COMMENT_DATE, _LOG_DATE):
        text = selector.sub(" ", text)
    if _UNSUPPORTED.search(text):
        return False
    # A tracking/search topic tells the assistant what to analyze in a
    # complete daily log. It cannot supply a row selector.
    text = re.sub(r"^(?:请)?(追踪|跟踪)(.{1,120}?日志[中里])", r"\2\1", text)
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
    if when in ("本周", "这周", "上周"):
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


def scope_for(catalog, question, allowed, requested, today):
    """Accept exactly one owner and day or named-source calendar week."""
    text = skill_turn._normalize(question)
    require_readable(text)
    sid = _source(catalog, text, allowed, requested)
    if not sid or skill_turn._NO_FETCH.search(text) or "日志" not in text:
        raise SkillRejected("SKILL_LOG_SCOPE", _SCOPE)
    if _ADDITIONAL_ID.search(skill_turn._DAY.sub(" ", text)) or not _known_request(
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
        or (dates[0] in ("上周", "本周", "这周") and skill_turn._source(catalog, text) != sid)
    ):
        raise SkillRejected("SKILL_LOG_SCOPE", _SCOPE)
    start, end = window(dates[0], today)
    scope = dict(source_id=sid, owner_id=owners[0], start_date=start, end_date_exclusive=end)
    if pid:
        scope["project_id"] = pid
    if comments(text):
        scope["date_basis"] = basis(text)
    return scope


def source_revision(home, subject, sid, capability=QUERY):
    """Only persist revisions, never the source connection or credentials."""
    grant = IndependentDatabase(home).grants.authorize(subject, QUERY, sid)
    source = Sources(home, initialize=False).get(sid)
    _require(source["state"] == "enabled" and QUERY in Sources.capabilities(source["active"]))
    _require(capability in (QUERY, COMMENTS))
    if capability == COMMENTS:
        current = IndependentDatabase(home).grants.authorize(subject, COMMENTS, sid)
        _require(
            current["revision"] == grant["revision"] and COMMENTS in Sources.capabilities(source["active"])
        )
    return {"grant": grant["revision"], "source": source["revision"]}


def _page(result, scope, arguments, capability):
    _require(result.get("source_id") == scope["source_id"] and result.get("capability") == capability)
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
        if scope.get("project_id"):
            _require(str(row.get("project_id")) == scope["project_id"])
        stamp = row["log_date"]
        if capability == COMMENTS:
            _require(result.get("date_basis") == scope["date_basis"] and row.get("work_log_id"))
            if scope["date_basis"] == "comment_created_at":
                stamp = datetime.fromisoformat(row["created_at"]).date().isoformat()
        _require(
            date.fromisoformat(stamp).isoformat() == stamp
            and scope["start_date"] <= stamp < scope["end_date_exclusive"]
        )
    return rows, page["matching"], result.get("next_cursor")


def _text(row, fetch, comment):
    """Reassemble long paragraphs only when identity, revision and offset remain pinned."""
    pieces = {}
    original = row
    offset = 0
    while True:
        _require(row.get("text_offset", 0) == offset and isinstance(row["passages"], list))
        for item in row["passages"]:
            key = item["evidence_id"]
            _require(isinstance(key, str) and key and isinstance(item["text"], str))
            pieces[key] = pieces.get(key, "") + item["text"]
        next_offset = row.get("next_text_offset")
        # A final fragment is complete only after joining the preceding ones.
        _require(row.get("content_complete", True) is (offset == 0 and next_offset is None))
        if comment and "text_offset" in row:
            content = "".join(pieces.values())
            _require(
                len(content) == (next_offset if next_offset is not None else original["total_text_chars"])
            )
            if next_offset is None:
                _require(sha256(content.encode()).hexdigest() == original["source_revision_hash"])
                return content
        if next_offset is None:
            return "\n".join(pieces.values())
        revision = original["source_revision_hash"]
        _require(
            re.fullmatch("[0-9a-f]{64}", revision)
            and type(next_offset) is int
            and offset < next_offset < original["total_text_chars"]
        )
        offset = next_offset
        selector = (
            {"comment_id": original["id"], "comment_scope": row["comment_scope"]}
            if comment
            else {"log_id": original["id"]}
        )
        rows, count, more = fetch(**selector, text_offset=offset, expected_revision=revision)
        _require(len(rows) == count == 1 and not more)
        row = rows[0]
        if comment:
            _require(
                all(
                    row.get(k) == original.get(k)
                    for k in ("work_log_id", "created_at", "commenter_id", "log_revision_hash")
                )
            )
        _require(
            all(row[k] == original[k] for k in ("id", "log_date", "source_revision_hash", "total_text_chars"))
            and "next_text_offset" in row
        )


def read_logs(service, subject, binding, scope, authorize):
    """Recheck every actual read and fail closed on drift, partial pages or excess material."""
    sid = scope["source_id"]
    runtime = IndependentDatabase(service.home)
    owner = int(scope["owner_id"])
    base = {
        "user_id": owner if owner < 2**53 else scope["owner_id"],
        "max_chars": 14000,
        "start_date": scope["start_date"],
        "end_date_exclusive": scope["end_date_exclusive"],
    }
    comment = "date_basis" in scope
    capability = COMMENTS if comment else QUERY
    column = "created_at" if comment else "log_date"
    if comment:
        base.update(date_basis=scope["date_basis"], mode="feedback")
    if scope.get("project_id"):
        base["project_id"] = scope["project_id"]
    logs = {}
    stats = dict(
        capability=capability,
        pages=0,
        fragments=0,
        calls=0,
        matching=None,
        returned=0,
        coverage="unknown",
        stop="unverified",
        started=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )

    def fetch(**extra):
        if stats["calls"] >= 16:
            stats.update(stop="read_limit", coverage="partial")
            _require(False)
        _require(authorize())
        arguments = {**base, **extra}
        service.user_grants.require_tool(
            subject, "database_execute", {"capability": capability, "source_id": sid}
        )
        stats["calls"] += 1
        result = runtime.execute(subject, capability, arguments, sid)
        _require(authorize())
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
                logs[identity] = {
                    "date": row[column],
                    "evidence": row["evidence_id"],
                    "content": _text(row, fetch, comment),
                }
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
        _require(authorize())
        stats.update(coverage="complete" if total else "empty", stop="end")
    except (
        KeyError,
        ValueError,
        TypeError,
        PermissionError,
        AttributeError,
        SkillRejected,
        RuntimeError,
    ) as exc:
        if stats["stop"] == "unverified":
            stats.update(coverage="invalid", stop="inconsistent_or_unavailable")
        raise SkillRejected("SKILL_EVIDENCE_INVALID", _COMMENT_FAILURE if comment else _UNCONFIRMED) from exc
    finally:
        stats["finished"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        record_round(service.skills, subject, binding["binding_id"], stats)
    if comment and not total:
        raise SkillRejected("SKILL_EVIDENCE_INVALID", "该范围未查到评论，不能据此判断是否完成。")
    return json.dumps(
        {
            **scope,
            "read_window_utc": {"started": stats["started"], "finished": stats["finished"]},
            "count": total,
            "comments" if comment else "logs": list(logs.values()),
        },
        ensure_ascii=False,
    )
