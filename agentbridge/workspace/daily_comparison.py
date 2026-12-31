"""Private, read-only OA / Taihua comparison. No generated draft or commit path."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
import math
import re
import unicodedata
from typing import NamedTuple
from zoneinfo import ZoneInfo

from agentbridge.core import actionable_results as actions
from agentbridge.core.business_content_identity import principal_binding
from agentbridge.core.chat_mirror import public_mirror_text
from agentbridge.workspace import work_log_recovery

_ZONE = ZoneInfo("Asia/Shanghai")
_SOURCES = {
    "done": ("OA 已办", "oa", "oa.workflow.done.list", 1000),
    "sent": ("OA 已发", "oa", "oa.workflow.sent.list", 1000),
    "logs": ("泰华本人日志", "taihua", "taihua.work_log.my.list", 500),
}
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_REFERENCE = re.compile(r"(?<![A-Za-z0-9])OA\s*(?:事项|流程|affair)\s*(?:编号|ID)\s*[:=#]?\s*"
                        r"([a-zA-Z0-9_-]{1,128})(?![a-zA-Z0-9_-])", re.IGNORECASE | re.ASCII)


def _hash(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _binding(service, account, refresh):
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        try:
            actions._account(db, account)
        except actions.ActionableResultError:
            raise PermissionError("工作台账号绑定已失效。") from None
        host = service.workspace._view_host(db, account)
        if not host or (refresh and not db.execute(
                "SELECT 1 FROM workspace_host_instances WHERE instance_id=? AND state='enabled'",
                (host["instance_id"],)).fetchone()):
            raise PermissionError("当前工作台宿主不可用。")
        return host


class _Session(NamedTuple):
    session_id: str
    generation: int
    binding: str
    principal: str


def _session(service, subject, system):
    session = service.sessions.find(user_subject=subject, system_id=system)
    binding = principal_binding(session) if session else None
    if not binding or session["state"] != "active":
        return None
    return _Session(session["session_id"], session["authority_generation"], binding,
                    session["expected_principal_ref"].strip())


def _receipt(service, account, host, day, capability, session, run_id, operation_id):
    """Accept only an observed central read from this binding, never host text or a cached summary.

    A direct comparison records the validated authority in its trace. Earlier
    task reads must additionally pass the original task's current access checks.
    """
    subject = host["user_subject"]
    args = dict(subject=subject, capability=capability, day=day, endpoint=host["endpoint_id"],
                instance=host["instance_id"], host=host["host_type"], conversation=host["session_key"],
                since=(actions._now() - timedelta(hours=24)).isoformat(), session=session.session_id,
                trace_host=host.get("trace_host", "workspace"), run=run_id, operation=operation_id, version=service.registry.get(capability).version)
    with service.tasks._connect() as db:
        row = db.execute("""
            SELECT o.operation_id, t.task_id, r.status AS trace_status, r.host_type, r.host_run_id,
                   EXISTS (SELECT 1 FROM runtime_spans p WHERE p.trace_id=r.trace_id AND p.operation_id=o.operation_id
                       AND p.stage='capability.invoke' AND p.status='succeeded' AND p.side_effect_boundary='B1_READ_ONLY')
                       AS verified
            FROM operations o
            JOIN runtime_traces r ON r.request_id=o.request_id AND r.user_subject=o.user_subject
            JOIN sessions s ON s.session_id=:session AND s.user_subject=o.user_subject AND s.system_id=r.system_id
            JOIN user_business_grants g ON g.user_subject=o.user_subject
            LEFT JOIN task_operations x ON x.operation_id=o.operation_id AND x.user_subject=o.user_subject
            LEFT JOIN agent_tasks t ON t.task_id=x.task_id AND t.user_subject=o.user_subject
            WHERE o.user_subject=:subject AND o.capability_name=:capability AND o.capability_version=:version
              AND r.started_at>=:since AND o.created_at>=:since AND o.created_at>=s.created_at AND o.created_at>=g.updated_at
              AND (:operation IS NULL OR o.operation_id=:operation)
              AND json_extract(o.input_summary_json,'$.start_date')=:day
              AND json_extract(o.input_summary_json,'$.end_date')=:day
              AND COALESCE(json_extract(o.input_summary_json,'$.keyword'),'')=''
              AND COALESCE(json_extract(o.input_summary_json,'$.offset'),0)=0
              AND r.request_kind='read' AND r.capability_name=o.capability_name
              AND ((r.task_id IS NULL AND x.task_id IS NULL AND r.host_type=:trace_host
                    AND r.origin_endpoint_id=:endpoint AND r.host_instance_id=:instance AND r.host_run_id=:run)
                OR (t.task_id=r.task_id AND t.origin_endpoint_id=:endpoint AND t.agent_host=:host
                    AND t.active_conversation_ref=:conversation
                    AND (r.origin_endpoint_id IS NULL OR r.origin_endpoint_id=t.origin_endpoint_id)))
              AND NOT EXISTS (SELECT 1 FROM session_events e WHERE e.session_id=s.session_id
                    AND e.created_at>=o.created_at AND (e.source='admin_rebind' OR e.previous_state IS NOT e.new_state))
            ORDER BY o.created_at DESC LIMIT 1""", args).fetchone()
    # A failed or in-progress refresh cannot make an older success appear current.
    if not row or row["trace_status"] != "succeeded" or not row["verified"]:
        return None
    operation = service.operations.get(row["operation_id"])
    if task_id := row["task_id"]:
        if service.workspace.task_host(account, task_id) != host:
            return None
        service.require_task_result_access(user_subject=subject, task_id=task_id)
        service.validate_skill_task(subject, task_id, capability=capability)
        if row["host_type"] == "task_plan":
            plan = service.task_plans.get_for_task(parent_task_id=task_id, user_subject=subject)
            if not plan or plan["plan_id"] != row["host_run_id"] or not any(
                    step.get("operation_id") == row["operation_id"] and step.get("state") == "succeeded"
                    and step.get("capability_name") == capability and step.get("output_hash") == _hash(operation["result"])
                    for step in plan["steps"]):
                return None
            service.validate_task_plan_authority(plan)
    inputs = operation["input_summary"]
    if (operation["status"] != "succeeded" or not operation["finished_at"] or operation["user_subject"] != subject
            or operation["capability_name"] != capability or operation["input_hash"] != _hash(inputs)
            or set(inputs) - {"start_date", "end_date", "limit", "offset", "keyword"}):
        return None
    return operation


def _local_day(stamp):
    value = datetime.fromisoformat(stamp)
    if value.tzinfo:
        value = value.astimezone(_ZONE)
    return value.date().isoformat()


def _count_is(expected, *counts):
    return all(type(value) is int and value == expected for value in counts)


def _coverage(key, day, operation):
    result = operation["result"]
    coverage = result["coverage"]
    rows = result["items"]
    if not isinstance(rows, list) or len(rows) > _SOURCES[key][3] or not isinstance(coverage, dict):
        raise ValueError
    size = len(rows)
    if key == "logs":
        if (result.get("startDate") != day or result.get("endDate") != day
                or not _count_is(0, result.get("offset")) or coverage.get("basis") != "returned_records"):
            raise ValueError
        complete = (coverage.get("complete") is True and result.get("hasMore") is False
                    and result.get("truncated") is False and result.get("nextOffset") is None
                    and _count_is(size, result.get("count"), result.get("returnedCount"), result.get("total")))
        return rows, complete, operation["finished_at"]
    filters = dict(start_date=day, end_date=day, keyword=None, limit=operation["input_summary"].get("limit", 50))
    if (result.get("schema_version") != "agentbridge.oa_workflow_list.v2" or result.get("collection") != key
            or result.get("filters") != filters or coverage.get("queryApplied") is not True
            or coverage.get("queryHash") != "sha256:" + _hash(dict(filters, collection=key))
            or coverage.get("dateBasis") != ("processed_at" if key == "done" else "initiated_at")
            or coverage.get("requestedRange") != {"start": day, "end": day}):
        raise ValueError
    scanned = coverage.get("scannedCount")
    complete = (coverage.get("status") == "complete" and coverage.get("hasMore") is False
                and coverage.get("completionReason") in {
                    "source_exhausted", "server_source_exhausted", "server_filtered_source_exhausted"}
                and type(scanned) is int and scanned >= size and _count_is(scanned, result.get("source_count"))
                and (coverage.get("sourceQueryTotal") is None or _count_is(scanned, coverage["sourceQueryTotal"]))
                and _count_is(0, result.get("unparsed_date_count"))
                and _count_is(size, result.get("count"), result.get("matched_count"),
                              result.get("date_filtered_count"), coverage.get("matchedCount")))
    return rows, complete, coverage["observedAt"]


def _item(key, day, row, principal):
    if not isinstance(row, dict):
        return None
    raw_id = row.get("id" if key == "logs" else "affair_id")
    if not isinstance(raw_id, str) or not _ID.fullmatch(raw_id):
        return None
    if key != "logs":
        title = public_mirror_text(row.get("title"), maximum=2000)
        if not title or _local_day(row["date"]) != day:
            return None
        category = public_mirror_text(row.get("category"), maximum=255)
        if row.get("category") and not category:
            return None
        return {"id": raw_id, "title": title, "time": row["date"], "collection": key, "category": category or "",
                **({"is_automatic": row["is_automatic"]} if type(row.get("is_automatic")) is bool else {})}
    content = public_mirror_text(row.get("content"), maximum=8000)
    hours = row.get("hours")
    owner = row.get("fullname") or row.get("username")
    if (not content or row.get("logDate") != day or (owner and owner.strip() != principal)
            or isinstance(hours, bool) or not math.isfinite(float(hours)) or not 0 < float(hours) <= 24):
        return None
    return {"id": raw_id, "content": content, "time": public_mirror_text(row.get("createdAt"), maximum=64),
            "hours": float(hours), "project": public_mirror_text(row.get("projectName"), maximum=255)}


def _project(key, day, operation, principal, *, require_owner=False):
    rows, complete, observed = _coverage(key, day, operation)
    if not (datetime.fromisoformat(operation["created_at"]) <= datetime.fromisoformat(observed)
            <= datetime.fromisoformat(operation["finished_at"])):
        raise ValueError
    if require_owner and "nextOffset" not in operation["result"]:
        complete = False
    unique = {}
    conflicts = set()
    for row in rows:
        try:
            value = _item(key, day, row, principal)
            if require_owner and not (row.get("fullname") or row.get("username")):
                value = None
        except (AttributeError, TypeError, ValueError, KeyError, OverflowError):
            value = None
        if not value:
            complete = False
            if require_owner and isinstance(row, dict) and isinstance(row.get("id"), str):
                conflicts.add(row["id"])
        elif unique.setdefault(value["id"], value) != value:
            conflicts.add(value["id"])
            complete = False
    values = [value for ident, value in unique.items() if ident not in conflicts]
    message = f"读取 {len(rows)} 条，去重后 {len(values)} 条。"
    if not complete:
        message = f"仅能核实 {len(values)} 条，来源未完整覆盖或记录存在冲突。"
    return {"status": "complete" if complete else "partial", "count": len(values),
            "observedAt": observed, "message": message}, values


def _unavailable(message):
    return {"status": "unavailable", "message": message, "observedAt": None, "count": None}, []


def _read_source(service, account, host, day, key, session, revision, refresh, *,
                 verify=None, receipts=None, replay=False, require_owner=False):
    _, system, capability, limit = _SOURCES[key]
    subject = host["user_subject"]
    arguments = {"start_date": day, "end_date": day, "limit": limit}
    try:
        service.user_grants.require_capability(subject, capability, arguments)
    except PermissionError:
        return _unavailable("当前账号没有此项查询权限。")
    if not session or session != _session(service, subject, system):
        return _unavailable("登录失效或账号已变化，请先检查连接。")
    if service.registry.get(capability).effect != "read":
        return _unavailable("读取能力当前不可用。")
    run = "comparison:" + _hash([host, day, session[:3], revision])
    operation_id = receipts.get(key) if replay else None
    if replay and not operation_id:
        return _unavailable("原查询未完成，请重新汇总。")
    if refresh:
        if (verify() if verify else _binding(service, account, True)) != host:
            raise PermissionError("宿主绑定已变化，请重新加载。")
        try:
            response = service.invoke(user_subject=subject, capability_name=capability, arguments=arguments,
                host_type=host.get("trace_host", "workspace"), host_instance_id=host["instance_id"], host_run_id=run,
                origin_endpoint_id=host["endpoint_id"])
        except (PermissionError, RuntimeError, KeyError, ValueError, OSError):
            return _unavailable("本次查询未完成，请检查连接并刷新。")
        operation_id = response.get("operationId")
        if response.get("status") != "succeeded" or not operation_id:
            return _unavailable("本次查询未完成，请检查连接并刷新。")
    try:
        operation = _receipt(service, account, host, day, capability, session, run, operation_id)
        if not operation:
            return _unavailable("近 24 小时没有可核验的同日查询，请刷新。")
        projection = _project(key, day, operation, session.principal, require_owner=require_owner)
        if receipts is not None and not replay:
            receipts[key] = operation["operation_id"]
        return projection
    except (PermissionError, RuntimeError, KeyError, TypeError, ValueError, AttributeError):
        return _unavailable("无法核验原查询的权限、日期或范围，请刷新。")


def _original_task(service, account, host, day):
    """Navigation only. Reuse the same current-form and single-task guards as chat recovery."""
    subject = account["user_subject"]
    try:
        with service.tasks._connect() as db:
            db.execute("BEGIN")
            matches = work_log_recovery.candidates(db, subject, host["endpoint_id"], actions._now().isoformat(), (day, None))
            if len(matches) != 1:
                return None
            row = matches[0]
            if (not (json.loads(row["authority_snapshot_json"] or "{}") or {}).get("tokenId")
                    or service.workspace._task_host(db, account["account_id"], subject, row["task_id"]) != host):
                return None
            service.require_task_result_access(user_subject=subject, task_id=row["task_id"])
            if work_log_recovery._current_form(service, db, subject, row) == "waiting":
                return row["task_id"]
    except (PermissionError, RuntimeError, KeyError, TypeError, ValueError):
        return None


def _normalized(text):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).casefold())


def _trigrams(text):
    return {text[i:i+3] for i in range(len(text) - 2)}


def _groups(oa, logs):
    """Group each source row once. Title evidence never promotes a link, even an exact title."""
    by_id = defaultdict(list)
    for i, entry in enumerate(oa):
        by_id[entry["id"]].append(i)
    remaining_oa, remaining_logs = set(range(len(oa))), set(range(len(logs)))
    items = []

    def group(state, indexes, log_indexes, reason):
        remaining_oa.difference_update(indexes)
        remaining_logs.difference_update(log_indexes)
        items.append({"state": state, "oa": [oa[i] for i in sorted(indexes)],
                      "logs": [logs[i] for i in sorted(log_indexes)], "reason": reason})

    # Only a unique, explicit OA identifier in the original text is evidence.
    # Shared titles, bare numbers, and ambiguous IDs have no such authority.
    matches = defaultdict(set)
    for j, log in enumerate(logs):
        for ident in _REFERENCE.findall(unicodedata.normalize("NFKC", log["content"])):
            indexes = by_id.get(ident, ())
            if len(indexes) == 1 and _normalized(log["content"]) != _normalized(oa[indexes[0]]["title"]):
                matches[j].add(indexes[0])

    def components(edges, state, reason):
        reverse = defaultdict(set)
        for j, indexes in edges.items():
            for i in indexes:
                reverse[i].add(j)
        for start in list(edges):
            if start not in remaining_logs:
                continue
            stack, left, right = [start], set(), set()
            while stack:
                j = stack.pop()
                if j not in right:
                    right.add(j)
                    for i in edges[j] - left:
                        left.add(i)
                        stack.extend(reverse[i] - right)
            group(state, left, right, reason)

    components(matches, "linked", "日志正文明确引用了对应的 OA 事项编号。")
    # Inverted index keeps long daily lists bounded. Require at least one shared
    # three-character sequence and most of the title, never a fuzzy identifier.
    index = defaultdict(set)
    thresholds = {}
    for i in sorted(remaining_oa):
        title = _normalized(oa[i]["title"])
        if len(title) >= 3:
            tokens = _trigrams(title)
            thresholds[i] = 0.7 * len(tokens)
            for token in tokens:
                index[token].add(i)
    candidates = defaultdict(set)
    for j in sorted(remaining_logs):
        content = _normalized(logs[j]["content"])
        hits = defaultdict(int)
        for token in _trigrams(content):
            for i in index.get(token, ()):
                hits[i] += 1
        for i, shared in hits.items():
            if shared >= thresholds[i]:
                candidates[j].add(i)
    components(candidates, "candidate", "标题与日志内容相似，需本人确认。")
    for i in sorted(remaining_oa):
        group("unmatched", [i], [], "已读日志中没有明确对应项，请核对。")
    for j in sorted(remaining_logs):
        group("unmatched", [], [j], "已读 OA 记录中没有明确对应项，请核对。")
    return items


def compare_day(service, account, day, *, refresh=False):
    """Read an authenticated Workspace day. Only an explicit refresh invokes downstream reads."""
    return read_day(service, account, day, refresh=refresh, verify=lambda: _binding(service, account, refresh))


def read_day(service, account, day, *, refresh, verify, receipts=None, telegram=False):
    """Issue reads or re-verify the exact retained operation IDs without a fresh downstream request."""
    if not isinstance(day, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day) or type(refresh) is not bool:
        raise ValueError("请选择有效的北京日期。")
    if date.fromisoformat(day) > actions._now().astimezone(_ZONE).date():
        raise ValueError("请选择北京时间今天或更早的日期。")
    host = verify()
    subject = host["user_subject"]
    grants = service.user_grants.get(subject)
    sessions = {system: _session(service, subject, system) for system in ("oa", "taihua")}
    observations = {}
    for key, (_, system, _, _) in _SOURCES.items():
        observations[key] = _read_source(service, account, host, day, key, sessions[system],
                                         (grants or {}).get("revision"), refresh, verify=verify,
                                         receipts=receipts, replay=receipts is not None and not refresh)
    original = _original_task(service, account, host, day) if not telegram and all(sessions.values()) else None
    # Recheck after all reads, including when the second system was slow.
    if verify() != host or service.user_grants.get(subject) != grants:
        raise PermissionError("工作台绑定或权限已变化，请重新加载。")
    for system, before in sessions.items():
        if before != _session(service, subject, system):
            original = None
            for key, (_, source, _, _) in _SOURCES.items():
                if source == system:
                    observations[key] = _unavailable("登录或账号已变化，请检查连接并刷新。")
    sources = [{"key": key, "label": _SOURCES[key][0], **value[0]} for key, value in observations.items()]
    states = {item["status"] for item in sources}
    status = "complete" if states == {"complete"} else "unavailable" if states == {"unavailable"} else "partial"
    items = _groups(observations["done"][1] + observations["sent"][1], observations["logs"][1])
    counts = {state: sum(item["state"] == state for item in items) for state in ("linked", "candidate", "unmatched")}
    return {"date": day, "timeZone": _ZONE.key, "status": status, "readOnly": True,
            "sources": sources, "items": items, "counts": counts,
            **({"originalTaskId": original} if original else {})}
