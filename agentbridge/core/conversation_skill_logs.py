"""Read the current, bounded log scope for a shared skill. Never inherit a task or its filters."""

import json
import re
from datetime import date, timedelta

from agentbridge.database.independent import IndependentDatabase
from agentbridge.database.sources import Sources

from . import skill_turn
from .business_skills import SkillRejected
from .skill_observations import page_receipt, record_page

QUERY = "database.logs.query"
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
    sid = _source(catalog, text, allowed, requested)
    if (
        sid
        and not skill_turn._NO_FETCH.search(text)
        and "日志" in text
        and not re.search(
            r"提交|填报|填写|删除|修改|待办|授权|举例|模板|翻译|复述|假设|假定|模拟|不要|禁止|全体|部门|所有人|范围外|"
            r"项目编号|关键[字词]|日报|周报|本月|上月|明天|前[一二三四五六七八九十0-9]+天|"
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
            return scope
    raise SkillRejected("SKILL_LOG_SCOPE", _SCOPE)


def source_revision(home, subject, sid):
    """Only persist revisions, never the source connection or credentials."""
    grant = IndependentDatabase(home).grants.authorize(subject, QUERY, sid)
    source = Sources(home, initialize=False).get(sid)
    _require(source["state"] == "enabled" and QUERY in Sources.capabilities(source["active"]))
    return {"grant": grant["revision"], "source": source["revision"]}


def _page(result, scope, arguments):
    _require(result.get("source_id") == scope["source_id"] and result.get("capability") == QUERY)
    page = page_receipt(QUERY, arguments, result)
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
        stamp = row["log_date"]
        _require(
            date.fromisoformat(stamp).isoformat() == stamp
            and scope["start_date"] <= stamp < scope["end_date_exclusive"]
        )
    return rows, page["matching"], result.get("next_cursor")


def _text(row, fetch):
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
        if next_offset is None:
            return "\n".join(pieces.values())
        revision = original["source_revision_hash"]
        _require(
            re.fullmatch("[0-9a-f]{64}", revision)
            and type(next_offset) is int
            and offset < next_offset < original["total_text_chars"]
        )
        offset = next_offset
        rows, count, more = fetch(log_id=original["id"], text_offset=offset, expected_revision=revision)
        _require(len(rows) == count == 1 and not more)
        row = rows[0]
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
    calls = 0

    def fetch(**extra):
        nonlocal calls
        calls += 1
        _require(calls <= 16 and authorize())
        arguments = {**base, **extra}
        service.user_grants.require_tool(subject, "database_execute", {"capability": QUERY, "source_id": sid})
        result = runtime.execute(subject, QUERY, arguments, sid)
        _require(authorize())
        checked = _page(result, scope, arguments)
        record_page(service.skills, subject, binding["binding_id"], QUERY, arguments, result)
        return checked

    rows, total, cursor = fetch()
    logs = {}
    while True:
        for row in rows:
            identity = str(row["id"])
            _require(identity not in logs)
            logs[identity] = {
                "date": row["log_date"],
                "evidence": row["evidence_id"],
                "content": _text(row, fetch),
            }
        if not cursor:
            _require(len(logs) == total)
            break
        _require(
            rows
            and len(logs) < total
            and cursor.get("date") == rows[-1]["log_date"]
            and str(cursor.get("id")) == str(rows[-1]["id"])
        )
        rows, count, cursor = fetch(after=cursor)
        _require(count == total)
    return json.dumps({**scope, "count": total, "logs": list(logs.values())}, ensure_ascii=False)
