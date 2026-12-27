"""Owner-bound database CSV requests. Only sealed read receipts supply query parameters."""

from copy import deepcopy
from hashlib import sha256
import json
import re
import time
from uuid import uuid4

from agentbridge.database.independent import DatabaseRejected, validate_sql
from agentbridge.database.registry import EXPORTABLE_CAPABILITIES
from agentbridge.database.reports import Reports, result_digest

EXPORT = "database.report.export"
DOWNLOAD = "database.report.download"
FREE = "database.free.read"
CAPABILITIES = {EXPORT, DOWNLOAD}
GUIDE = (
    "只有用户明确要导出时，单独调用 database.report.export，arguments 仅传已查结果的 queryRef。"
    "这会按原条件重查，须说明两次时间和变化。领取 CSV 单独调用 database.report.download，"
    "arguments 仅传 reportRef。没有可定位的结果时先询问，不能构造引用或宣称送达。"
)
MESSAGES = {
    "DATABASE_REPORT_INTENT_REQUIRED": "仅在本人明确要求导出或领取 CSV 时操作。本次请求未执行。",
    "DATABASE_REPORT_REFERENCE_REQUIRED": "请明确本次要导出的查询结果或要领取的报告。",
    "DATABASE_REPORT_UNAVAILABLE": "原查询引用或报告已失效。若要重新查询并导出，请明确说明。",
    "DATABASE_REPORT_SCOPE_REQUIRED": "原查询仅返回部分数据。请确认是否按原条件导出全部匹配行。",
}
_KEYS = {EXPORT: ("queries", "queryRef"), DOWNLOAD: ("reports", "reportRef")}
SCHEMAS = {cap: dict(type="object", required=[field], additionalProperties=False,
                     properties={field: dict(type="string", pattern="^[a-f0-9]{32}$", maxLength=32)})
           for cap, (_, field) in _KEYS.items()}
_DESCRIPTIONS = {
    EXPORT: "用已查结果的 queryRef 按原条件重查生成 CSV。须本人明确要求导出。仅生成，不代表送达。",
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
        public = dict(queryRef=ref, source_id=sid, query_capability=cap, queried_at=raw["queried_at"],
                      row_count=len(raw["rows"]), partial=partial)
        _save(state, "queries", ref, dict(source_id=sid, query_capability=cap, public=public, binding=binding,
              arguments=filters, sql_hash=raw["sql_sha256"], result_digest=digest,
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


def _request(prompt):
    # Ignore quoted examples, pasted instructions and SQL literals. A request
    # to retrieve an existing file does not authorize another database query.
    from .conversation_tool_catalog import statement, unquoted
    text = unquoted(prompt)
    if sql := statement(text):
        text = text.partition(sql)[0]
    return re.sub(r"\s+", "", text)


def requires_reference(prompt):
    """An unspecified previous query is never authority to invent a new one."""
    from .conversation_tool_catalog import statement
    if statement(prompt):
        return False
    text = _request(prompt)
    if not re.search("导出|生成|领取|下载|取回", text):
        return False
    if re.fullmatch(r"(?:请|帮我|麻烦|把|将)*(?:导出|生成|领取|下载|取回)?(?:数据库)?的?(?:查询)?的?(?:结果)?"
                    r"(?:导出|生成)?(?:为|成|到)?(?:CSV)?(?:文件)?[。！!]*", text, re.I):
        return True
    if re.search("(?:不|别|勿|无需|禁止).{0,4}重(?:新)?查", text):
        return True
    return bool(re.search("刚才|刚刚|上次|上一轮|之前|此前|上一个|那份|原文件", text)
                and not re.search("重新查|再查|重查", text))


def _intent(prompt, cap):
    text = _request(prompt)
    if re.search(r"(?:只|仅)(?:查|读(?!SQL|数据库)|看|预检)|(?:不|别|勿|禁止|无需|取消|拒绝|暂缓|停止)[^，。,！!]{0,8}(?:导出|生成|制作|文件|CSV)"
                 r"|如何|怎么|能否|是否|可否|如果|假设|解释|引用|转述|复述|示例|翻译|提示词|提到|原话|[?？吗]"
                 r"|转发|转交|(?:发给|发送到|发送给)(?!我)", text, re.I):
        return False
    export = re.search(r"导出|(?:生成|制作).{0,10}CSV", text, re.I)
    if cap == EXPORT:
        return bool(export and not re.search(r"(?:不|勿|禁止|无需|别).{0,4}(?:重查|重新查)", text))
    return bool((export or re.search("下载|领取|取回|取件|发给我|重发", text)) and not re.search(
        r"(?:只|仅)(?:生成|导出)|(?:不|别|禁止|无需|勿).{0,5}(?:发|交付|领取|下载)", text))


def require_original(state, row, args):
    if state["route"].get("reports") is not True:
        raise DatabaseRejected("DATABASE_CAPABILITY_DENIED")
    cap = args["capability"]
    prompt = state["view"]["prompt"]
    if not _intent(prompt, cap):
        raise DatabaseRejected("DATABASE_REPORT_INTENT_REQUIRED")
    item = original(state, args)
    if not item or cap == EXPORT and item["turn"] == row.get("id") and requires_reference(prompt):
        raise DatabaseRejected("DATABASE_REPORT_REFERENCE_REQUIRED")
    if time.time() >= item["expires"]:
        raise DatabaseRejected("DATABASE_REPORT_UNAVAILABLE")
    if item["turn"] != row.get("id"):
        kind, field = _KEYS[cap]
        siblings = _resume(state)[kind]
        if len(siblings) > 1 and args["arguments"][field] not in prompt:
            raise DatabaseRejected("DATABASE_REPORT_REFERENCE_REQUIRED")
    if cap == EXPORT and item["public"]["partial"] and not re.search("全部|所有|完整|全量|按原条件", _request(prompt)):
        raise DatabaseRejected("DATABASE_REPORT_SCOPE_REQUIRED")
    return item


def execute(service, row, state, db, args, grant, record, recheck):
    cap = args["capability"]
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
        output = _export(state, row, db, item, record, authorized)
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


def _export(state, row, db, item, record, authorized):
    owner, sid, query = row["subject"], item["source_id"], item["query_capability"]
    original = item["public"]
    ref = original["queryRef"]
    previous = next((r for r in _resume(state).get("reports", {}).values() if r["queryRef"] == ref), None)
    reports = Reports(db, check_query=authorized)
    if previous:
        reports.describe(owner, sid, previous["report_id"])
        return previous["public"]
    filters = item["arguments"]
    if query == FREE:
        normalized = validate_sql(filters["sql"], record["active"]["allowed_relations"])
        if item["sql_hash"] != sha256(normalized.encode()).hexdigest():
            raise PermissionError
        preview = db.execute(owner, FREE, {"sql": filters["sql"], "dry_run": True}, sid)
        authorized()
        if (not preview.get("dry_run") or preview["sql_sha256"] != item["sql_hash"]
                or preview["source_id"] != sid or preview["source_revision"] != record["revision"]):
            raise PermissionError
    request = dict(query_capability=query, query_arguments=filters, request_key="native-csv:" + ref)
    raw = db.execute(owner, EXPORT, request, sid)
    authorized()
    if raw["source_id"] != sid:
        raise PermissionError
    same = reports.compare(owner, sid, raw["report_id"], item["result_digest"])
    comparison = "partial" if original["partial"] or same is None else "unchanged" if same else "changed"
    report_ref = uuid4().hex
    public = dict(reportRef=report_ref, source_id=sid, query_capability=query, status="generated",
                  original_queried_at=original["queried_at"], original_row_count=original["row_count"],
                  queried_at=raw["queried_at"], row_count=raw["row_count"], expires_at=raw["expires_at"],
                  comparison=comparison, note="按原条件重新查询，已生成 CSV。原结果为部分数据时无法比较全量。尚未交付。")
    if not original["partial"]:
        public["row_count_delta"] = raw["row_count"] - original["row_count"]
    _save(state, "reports", report_ref, dict(source_id=sid, query_capability=query, queryRef=ref,
          binding=item["binding"], report_id=raw["report_id"], public=public,
          turn=row.get("id"), expires=item["expires"]))
    return public
