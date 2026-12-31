"""Owner-bound database CSV requests. Only sealed read receipts supply query parameters."""

from copy import deepcopy
from datetime import datetime
from hashlib import sha256
import json
import time
from uuid import uuid4

from agentbridge.database.independent import DatabaseRejected, validate_sql
from agentbridge.database.registry import EXPORTABLE_CAPABILITIES
from agentbridge.database.reports import Reports, result_digest

EXPORT = "database.report.export"
DOWNLOAD = "database.report.download"
FREE = "database.free.read"
ANALYZE = "database.logs.analyze"
CAPABILITIES = {EXPORT, DOWNLOAD}
GUIDE = (
    "database.report.export 传 arguments.queryRef，mode 可选 reuse 仅复用现有文件或 refresh 按原条件重查生成。"
    "原查询有 top_n 时默认保留排名限制，要导出全部匹配组需显式传 scope=all_matching。"
    "禁回源仅能复用，领取现有 CSV 单独调用 database.report.download，"
    "arguments 仅传 reportRef。没有可定位的结果时先询问，不能构造引用或宣称送达。"
)
MESSAGES = {
    "DATABASE_REPORT_INTENT_REQUIRED": "仅在本人明确要求导出或领取 CSV 时操作。本次请求未执行。",
    "DATABASE_REPORT_REFERENCE_REQUIRED": "请明确本次要导出的查询结果或要领取的报告。",
    "DATABASE_REPORT_NOT_FOUND": "没有可复用的有效 CSV，未重新查询。",
    "DATABASE_REPORT_UNAVAILABLE": "原查询引用或报告已失效。若要重新查询并导出，请明确说明。",
    "DATABASE_EXPORT_INCOMPLETE": "导出缺行、缺列或列结构已变化，未生成文件。请核对新版本。",
    "DATABASE_REPORT_SCOPE_UNAVAILABLE": "仅可对带 top_n 的统计查询取消排名限制，其他查询须按其原范围导出。",
}
_KEYS = {EXPORT: ("queries", "queryRef"), DOWNLOAD: ("reports", "reportRef")}
SCHEMAS = {cap: dict(type="object", required=[field], additionalProperties=False,
                     properties={field: dict(type="string", pattern="^[a-f0-9]{32}$", maxLength=32)})
           for cap, (_, field) in _KEYS.items()}
SCHEMAS[EXPORT]["properties"]["mode"] = dict(type="string", enum=["reuse", "refresh"])
SCHEMAS[EXPORT]["properties"]["scope"] = dict(type="string", enum=["all_matching"],
    description="仅用于带 top_n 的统计查询。移除排名上限，保留来源、筛选、分组和排序。")
_DESCRIPTIONS = {
    EXPORT: "按 queryRef 复用或重查生成 CSV，须本人确认。仅生成，不代表送达。",
    DOWNLOAD: "用当前会话提供的 reportRef 在当前已授权入口领取本人的 CSV。不会重查。",
}


def filter_catalog(caps):
    if EXPORT not in caps or not EXPORTABLE_CAPABILITIES.intersection(caps):
        for key in CAPABILITIES:
            caps.pop(key, None)
        return
    for key in CAPABILITIES.intersection(caps):
        caps[key] = dict(name=key, description=_DESCRIPTIONS[key], input_schema=SCHEMAS[key])


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _binding(row, sid, grant, revision):
    return _digest([row["subject"], row.get("conversation"), row.get("epoch"), sid, grant["revision"], revision])


def _resume(state):
    return state.get("private", {}).get("resume", {}).get("database", {})


def _save(state, kind, ref, item):
    private = state["private"]
    resume = private.setdefault("resume", {}).setdefault("database", {})
    entries = resume.setdefault(kind, {})
    entries[ref] = item
    hints = private.setdefault("hints", {}).setdefault("database", {})
    hints[kind] = [entry["public"] for entry in entries.values()]


def remember(state, row, grant, arguments, raw, result):
    cap = raw["capability"]
    # A continuation is not a new result. Never broaden its offset or replace
    # a single fragment with a collection selected by a new set of arguments.
    if (cap not in EXPORTABLE_CAPABILITIES or raw.get("dry_run") or arguments.get("offset")
            or {"after", "after_id", "text_offset", "expected_revision", "comment_scope"} & arguments.keys()):
        return
    sid = raw["source_id"]
    filters = deepcopy(arguments)
    filters.pop("page_size", None)
    binding = _binding(row, sid, grant, raw["source_revision"])
    digest = result_digest(cap, raw)
    private = state["private"]["database"]
    identity = _digest([binding, cap, filters, digest])
    ref = private.setdefault("query_refs", {}).setdefault(identity, uuid4().hex)
    result["queryRef"] = ref
    if ref not in _resume(state).get("queries", {}):
        partial = bool(raw.get("truncated") or raw.get("has_more") or raw.get("content_complete") is False)
        public = dict(queryRef=ref, source_id=sid, source_revision=raw["source_revision"],
                      query_capability=cap, queried_at=raw["queried_at"], row_count=len(raw["rows"]), partial=partial)
        public.update({k: raw[k] for k in ("total_people", "total_groups", "total_matching") if k in raw})
        if cap == ANALYZE and "top_n" in filters:
            public["top_n"] = filters["top_n"]
        # Evidence is intentionally projected differently from the CSV.
        # For all other queries compare the actual original column order.
        columns = None if cap in ("database.logs.query", "database.comments.analyze") else raw.get("columns")
        _save(state, "queries", ref, dict(source_id=sid, query_capability=cap, public=public, binding=binding,
              arguments=filters, sql_hash=raw["sql_sha256"], result_digest=digest, columns=columns,
              turn=row.get("id"), expires=time.time() + 900))


def original(state, args):
    key = _KEYS.get(args.get("capability"))
    if key is None:
        return {}
    kind, field = key
    return _resume(state).get(kind, {}).get(args.get("arguments", {}).get(field), {})


def original_sql(state, item):
    if "queryRef" in item:
        item = _resume(state).get("queries", {}).get(item["queryRef"], {})
    return item.get("arguments", {}).get("sql", "")


def require_original(state, row, args):
    if state["route"].get("reports") is not True:
        raise DatabaseRejected("DATABASE_CAPABILITY_DENIED")
    item = original(state, args)
    if not item:
        raise DatabaseRejected("DATABASE_REPORT_REFERENCE_REQUIRED")
    if time.time() >= item["expires"]:
        raise DatabaseRejected("DATABASE_REPORT_UNAVAILABLE")
    if args["arguments"].get("scope") == "all_matching" and (
            item["query_capability"] != ANALYZE or "top_n" not in item["arguments"]):
        raise DatabaseRejected("DATABASE_REPORT_SCOPE_UNAVAILABLE")
    return item


def mode(state, args):
    if state.get("limits", {}).get("noFetch"):
        return "reuse"
    return args["arguments"].get("mode", "auto")


def summary(state, args):
    """Project the exact export request without publishing SQL or private locators."""
    item = original(state, args)
    data = {k: v for k, v in item["public"].items() if k not in ("queryRef", "reportRef")}
    if args["capability"] == DOWNLOAD:
        return dict(data, scope="仅领取已生成文件，不重查")
    filters = item["arguments"]
    if item["query_capability"] == FREE:
        filters = {"本人原查询指纹": item["sql_hash"]}
    data["原条件"] = filters or "原查询未指定筛选条件"
    data["原已取行数"] = data.pop("row_count")
    data["scope"] = {
        "reuse": "只复用有效 CSV，不重查",
        "refresh": "按原条件重新查询并生成全部匹配行的 CSV",
        "auto": "优先复用，缺失时按原条件重查全部匹配行并生成 CSV",
    }[mode(state, args)] + "，不投递"
    if args["arguments"].get("scope") == "all_matching":
        data["导出范围"] = "去掉 top_n 排名上限，保留其他条件，导出全部匹配组"
    elif item["query_capability"] == ANALYZE and ("top_n" in filters or filters.get("group_by") == "project_hours_top10"):
        data["导出范围"] = "保留原排名上限，不扩大至所有分组"
        data["scope"] = data["scope"].replace("全部匹配行", "原排名范围")
    if data["partial"] and not any(k in data for k in ("total_matching", "total_people", "total_groups")):
        data["提示"] = "原结果只有部分行，全部匹配行数未知。"
    return data


def execute(service, row, state, db, args, grant, record, recheck):
    cap = args["capability"]
    if not state.get("confirmed"):
        raise DatabaseRejected("DATABASE_REPORT_INTENT_REQUIRED")
    item = require_original(state, row, args)
    owner, sid, query = row["subject"], item["source_id"], item["query_capability"]
    if (item["binding"] != _binding(row, sid, grant, record["revision"])
            or query not in EXPORTABLE_CAPABILITIES):
        raise PermissionError

    def authorized(saved=query):
        if saved != query:
            raise PermissionError
        if db.before_query:
            db.before_query()
        recheck()
        db.unchanged(owner, query, sid, grant, record)

    authorized()
    if cap == EXPORT:
        output = _export(state, row, db, item, record, authorized, mode(state, args),
                         all_matching=args["arguments"].get("scope") == "all_matching")
    else:
        from .conversation_tool_delivery import stage
        rid = item["report_id"]
        staged = state["private"]["database"].setdefault("staged", {})
        if rid in staged:
            Reports(db, check_query=authorized).describe(owner, sid, rid)
            return staged[rid]
        payload = db.execute(owner, DOWNLOAD, {"report_id": rid}, sid, check_report_query=authorized)
        authorized()
        if payload["report_id"] != rid or payload["source_id"] != sid:
            raise PermissionError
        output = stage(service, row, state, kind="database", payload=payload, reference=rid)
        staged[rid] = dict(status="succeeded", result=output)
    authorized()
    return dict(status="succeeded", result=output)


def _export(state, row, db, item, record, authorized, policy, *, all_matching=False):
    owner, sid, query = row["subject"], item["source_id"], item["query_capability"]
    original = item["public"]
    ref = original["queryRef"]
    reports = Reports(db, check_query=authorized)
    if policy != "refresh":
        for previous in reversed(_resume(state).get("reports", {}).values()):
            if (previous["queryRef"] != ref or previous["binding"] != item["binding"]
                    or previous.get("all_matching", False) != all_matching
                    or previous["expires"] <= time.time()):
                continue
            try:
                reports.describe(owner, sid, previous["report_id"])
            except DatabaseRejected as exc:
                if str(exc) != "DATABASE_REPORT_UNAVAILABLE":
                    raise
                continue
            return previous["public"]
        if policy == "reuse":
            raise DatabaseRejected("DATABASE_REPORT_NOT_FOUND")
    filters = dict(item["arguments"])
    if all_matching:
        del filters["top_n"]
    if query == FREE:
        normalized = validate_sql(filters["sql"], record["active"]["allowed_relations"])
        if item["sql_hash"] != sha256(normalized.encode()).hexdigest():
            raise PermissionError
        preview = db.execute(owner, FREE, {"sql": filters["sql"], "dry_run": True}, sid)
        authorized()
        if (not preview.get("dry_run") or preview["sql_sha256"] != item["sql_hash"]
                or preview["source_id"] != sid or preview["source_revision"] != record["revision"]):
            raise PermissionError
    namespace = "native-csv:all:" if all_matching else "native-csv:"
    request = dict(query_capability=query, query_arguments=filters,
                   request_key=namespace + (state.get("actionId", ref) if policy == "refresh" else ref))
    raw = db.execute(owner, EXPORT, request, sid, report_columns=item.get("columns"))
    authorized()
    if raw["source_id"] != sid:
        raise PermissionError
    same = reports.compare(owner, sid, raw["report_id"], item["result_digest"])
    comparison = "partial" if original["partial"] or all_matching or same is None else "unchanged" if same else "changed"
    report_ref = uuid4().hex
    public = dict(reportRef=report_ref, source_id=sid, source_revision=record["revision"], query_capability=query, status="generated",
                  original_queried_at=original["queried_at"], original_row_count=original["row_count"],
                  queried_at=raw["queried_at"], row_count=raw["row_count"], expires_at=raw["expires_at"],
                  comparison=comparison, note="按原条件重新查询，已生成 CSV。原结果为部分数据时无法比较全量。尚未交付。")
    if all_matching:
        public.update(scope="all_matching", original_top_n=item["arguments"]["top_n"],
                      note="按确认范围去掉 top_n 并重查全部匹配组，已生成 CSV。原排名结果无法比较全量。尚未交付。")
        if (total := original.get("total_people", original.get("total_groups"))) is not None:
            public.update(original_matching=total, matching_count_delta=raw["row_count"] - total)
    elif not original["partial"]:
        public["row_count_delta"] = raw["row_count"] - original["row_count"]
    _save(state, "reports", report_ref, dict(source_id=sid, query_capability=query, queryRef=ref,
          binding=item["binding"], report_id=raw["report_id"], public=public,
          turn=row.get("id"), all_matching=all_matching, expires=datetime.fromisoformat(raw["expires_at"]).timestamp()))
    return public
