"""Read the current, bounded log scope for a shared skill. Never inherit a task or its filters."""

import json
import re
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256

from agentbridge.database.independent import IndependentDatabase
from agentbridge.database.sources import Sources

from . import skill_turn
from .business_skills import SkillRejected
from .skill_observations import page_receipt, record_page, record_round

QUERY = "database.logs.query"
COMMENTS = "database.comments.analyze"
_PROJECT = re.compile(r"项目(?:编号|ID)[:=]?([1-9]\d{0,18})(?![0-9A-Za-z_.-])", re.I)
_COMMENT = re.compile(r"评论|评语|留言")
_BASIS = re.compile(r"按评论(?:时间|日期|创建时间)|评论发表于|发表的评论|发布的评论")
_STRICT = re.compile(r"同一时[点刻]|一致性快照|严格快照|冻结快照")
_COMMENT_FAILURE = "未能核实完整评论或评论权限，不能判断是否完成。请核对来源、日志日期和授权。"


def project(text):
    match = _PROJECT.findall(text)
    if len(match) == 1 and int(match[0]) < 2**63:
        return match[0]
    return None


def comments(text):
    return bool(_COMMENT.search(text))


def basis(text):
    return "comment_created_at" if _BASIS.search(text) else "log_date"


def require_readable(text):
    if _STRICT.search(text):
        raise SkillRejected("SKILL_LOG_SCOPE", "当前只能核实读取期间的范围，无法提供严格同一时点的结论。")


_UNCONFIRMED = "未能核实完整日志或授权已变化。请缩小范围或检查来源后重新提问。"
_SCOPE = "请明确一个已获准的数据源、一个人员编号和一个日期。共享会话不会从历史推断身份或日期。"
_RELATIVE = re.compile("今天|今日|昨天|昨日|前天|本周|这周|上周")
_DAYS = {"今天": 0, "今日": 0, "昨天": 1, "昨日": 1, "前天": 2}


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
    """Use the same single-day and calendar-week parsers as the central routing hints."""
    text = skill_turn._normalize(question)
    require_readable(text)
    sid = _source(catalog, text, allowed, requested)
    pid = project(text)
    if pid:
        text = _PROJECT.sub("", text)
    if comments(text):
        text = re.sub("只(?:看|查|读)(?=评论)", "", text)
        if re.search("评论人|评论者|评论作者|只查正文|不(?:要|用|看|含)?评论", text):
            raise SkillRejected("SKILL_LOG_SCOPE", _SCOPE)
    if (
        sid
        and not skill_turn._NO_FETCH.search(text)
        and "日志" in text
        and not re.search(
            r"提交|填报|填写|删除|修改|待办|授权|举例|模板|翻译|复述|假设|假定|模拟|不要|禁止|全体|部门|所有人|范围外|"
            r"项目|只限|关键[字词]|日报|周报|本月|上月|明天|前[一二三四五六七八九十0-9]+天|"
            r"标题带|只查|只读|只看|排除|筛选|仅查|仅看|以外|[至到]\d+月|从.+[至到]|"
            r"(?:人员编号|员工编号|用户编号|用户ID)[:=]?\d+(?:以及|及|和|或|、|/|,)(?:其他|另外|编号|\d+)",
            text,
        )
    ):
        relative = _RELATIVE.findall(text)
        if not relative:
            scope = skill_turn._scope(text, sid)
        elif len(relative) == 1 and not skill_turn._DAY.search(text):
            day = relative[0]
            if day in _DAYS:
                absolute = today - timedelta(days=_DAYS[day])
                scope = skill_turn._scope(text.replace(day, "在" + absolute.isoformat()), sid)
            else:
                scope = skill_turn._week_scope(text, sid, catalog["source_names"][sid], today)
        else:
            scope = None
        if scope and not scope["owner_id"].startswith("0"):
            if pid:
                scope["project_id"] = pid
            if comments(text):
                scope["date_basis"] = basis(text)
            return scope
    raise SkillRejected("SKILL_LOG_SCOPE", _SCOPE)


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
        {**scope, "count": total, "comments" if comment else "logs": list(logs.values())}, ensure_ascii=False
    )
