"""Database reads and explicitly requested CSV files for a centrally authorized turn."""

from copy import deepcopy
from hashlib import sha256
from importlib.util import find_spec
import json
import re

from jsonschema import Draft202012Validator

from agentbridge.adapters.yuque_content import redact_sensitive_text
from agentbridge.database.content import compile_query
from agentbridge.database.evidence import response_chars
from agentbridge.database.independent import (
    INPUT_SCHEMAS, DatabaseRejected, IndependentDatabase, directory_filters, rejection_result, schema_offset,
    validate_sql,
)
from agentbridge.database.sources import Sources, source_id
from .conversation_tasks import _authorize
from . import conversation_tool_reports as reports

CATALOG = "database_capabilities"
EXECUTE = "database_execute"
SCHEMA = "database.schema"
DIRECTORY = "database.directory"
ANALYZE = "database.logs.analyze"
COMMENTS = "database.comments.analyze"
FREE = "database.free.read"
READS = {SCHEMA, DIRECTORY, ANALYZE, "database.logs.query", "database.logs.content_analyze", COMMENTS, FREE}
_SOURCE = {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"}
PERSON_SCOPE = (
    "独立数据库不提供当前账号到库内人员的本人映射。库权限、人员目录和业务系统登录状态均不能证明本人身份。"
    "若要查本人但没有明确的库内人员条件，直接说明缺口并请用户补充，不要为此反复查目录、尝试登录或改查其他系统。"
)


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _allowed(route):
    if route.get("database") is not True:
        return set()
    reads = READS if route.get("freeSql") is True and find_spec("pglast") else READS - {FREE}
    return reads | reports.CAPABILITIES if route.get("reports") is True else reads


def allowed_capabilities(state):
    allowed = _allowed(state["route"])
    limits = state.get("limits", {})
    return allowed & READS if limits.get("previewOnly") or limits.get("noSend") else allowed


def free_sql_report(state, args):
    return reports.original(state, args).get("query_capability") == FREE


def _require(service, subject, credential, key, args):
    # The original database MCP tools require a live central identity and
    # source grants. They have no OA/Taihua scope or downstream identity.
    _authorize(service, subject, credential, set())
    service.user_grants.require_tool(subject, key, args)


def pin(service, subject, credential, route):
    """Include revisions even if a grant is revoked and restored verbatim."""
    allowed = _allowed(route)
    stamps = []
    if allowed:
        _require(service, subject, credential, EXECUTE, {})
        db = IndependentDatabase(service.home)
        for record in Sources(service.home).list():
            if record["state"] != "enabled":
                continue
            sid = record["source_id"]
            grant = db.grants.get(subject, sid)
            names = allowed.intersection(grant["capabilities"], Sources.capabilities(record["active"]))
            if names:
                stamps.append([sid, record["revision"], grant["revision"], sorted(names)])
    return _digest([subject, sorted(allowed), stamps])


def _sources(db, subject, allowed):
    catalog = db.catalog(subject)
    sources = {}
    for source in catalog["sources"]:
        caps = {c["name"]: c for c in source["capabilities"] if c["name"] in allowed}
        reports.filter_catalog(caps)
        if caps:
            sources[source["source_id"]] = {**source, "capabilities": caps}
    # A source excluded by rollout must not make another source implicitly selectable.
    return sources, catalog["selection_required"]


def definitions(service, subject, credential, route):
    allowed = _allowed(route)
    if not allowed:
        return []
    try:
        for key in (CATALOG, EXECUTE):
            _require(service, subject, credential, key, {})
    except (PermissionError, KeyError):
        return []
    sources, _ = _sources(IndependentDatabase(service.home), subject, allowed)
    if not sources:
        return []
    names = sorted({name for source in sources.values() for name in source["capabilities"]})
    fields = {"source_id": _SOURCE, "capability": {"type": "string", "enum": names}}
    description = ("按每个授权库的 input_schema 传 arguments。多源时每项指定 source_id。"
                   "人员编号、游标及 SQL 预检按库独立。同名需消歧，分页或截断时注明覆盖范围。")
    if FREE in names:
        description += "自由只读 SQL 每次执行前按来源和语句核验，修改语句后重新预检。仅预检传 dry_run=true。"
    if reports.EXPORT in names:
        description += reports.GUIDE
    return [
        dict(name=CATALOG, description="查询库内数据时先用 {} 取有权来源和参数，再用 database_execute 查数据。"
             "目录没有业务数据。续页传 next_after_source_id 的值到 after_source_id。"
             "查看单项参数须同时传 source_id 和 capability，库名不能当作 id。" + PERSON_SCOPE,
             parameters=dict(type="object", properties={**fields, "after_source_id": _SOURCE},
                             required=[], additionalProperties=False)),
        dict(name=EXECUTE, description=description,
             parameters=dict(type="object", properties={**fields, "arguments": {"type": "object"}},
                             required=["capability", "arguments"], additionalProperties=False)),
    ]


def validate(key, args):
    if key not in (CATALOG, EXECUTE):
        raise PermissionError
    extra = "arguments" if key == EXECUTE else "after_source_id"
    if type(args) is not dict or args.keys() - {"source_id", "capability", extra}:
        raise ValueError
    for name in ("source_id", "after_source_id"):
        if name in args:
            source_id(args[name])
    cap = args.get("capability")
    if "capability" in args and (not isinstance(cap, str) or cap not in READS | reports.CAPABILITIES):
        raise ValueError
    if key == CATALOG:
        if ("source_id" in args and "after_source_id" in args) or (cap and "source_id" not in args):
            raise ValueError
    elif (not cap or type(args.get("arguments")) is not dict
          or not Draft202012Validator(reports.SCHEMAS.get(cap) or INPUT_SCHEMAS[cap]).is_valid(args["arguments"])):
        raise ValueError


def _discover(sources, multiple, args):
    sid, cap = args.get("source_id"), args.get("capability")
    if sid and sid not in sources:
        raise DatabaseRejected("DATABASE_CAPABILITY_DENIED")
    if cap:
        source = sources[sid]
        caps = source["capabilities"]
        if cap not in caps:
            raise DatabaseRejected("DATABASE_CAPABILITY_DENIED")
        item = deepcopy(caps[cap])
        properties = item["input_schema"]["properties"]
        if COMMENTS not in caps:
            properties.pop("has_comments", None)
        if "include_diagnostics" in properties:
            properties["include_diagnostics"]["description"] = "可返回字段、组织范围等诊断信息，省略 SQL。"
        return dict(source_id=sid, name=source["name"], capability=item, requires_business_session=False)
    # Bound pages after filtering; never emit a cursor identifying a hidden source.
    def page(rows):
        # Count authorized sources, including distinct sources with the same label.
        directory = dict(count=len(rows), names=[row["name"] for row in rows])
        return dict(database_page=directory, sources=rows, selection_required=multiple,
                    has_more=False, next_after_source_id=None, requires_business_session=False)

    result = page([])
    for key in sorted(sources):
        if (sid and key != sid) or key <= args.get("after_source_id", ""):
            continue
        source = sources[key]
        summary = dict(source_id=key, name=source["name"],
                       capabilities=[dict(name=k, description=v["description"])
                                     for k, v in source["capabilities"].items()])
        candidate = page([*result["sources"], summary])
        if len(candidate["sources"]) > 10 or response_chars(candidate) > 11000:
            result.update(has_more=True, next_after_source_id=result["sources"][-1]["source_id"])
            break
        result = candidate
    return result


def _private(state, sid):
    parts = state.get("private", {})
    if state["route"].get("autonomy"):
        return parts.get("databaseSources", {}).get(sid, {})
    return parts.get("database", {})


def _receipt(sql, authority, record):
    normalized = validate_sql(sql, record["active"]["allowed_relations"])
    sql_hash = sha256(normalized.encode()).hexdigest()
    return _digest([authority, sql, sql_hash]), sql_hash


def _arguments(arguments, private):
    if "comment_scope" not in arguments:
        return arguments
    scope = private.get("comments", {}).get(arguments["comment_scope"])
    if not scope:
        raise DatabaseRejected("DATABASE_COMMENT_SCOPE_CHANGED")
    return {**arguments, "comment_scope": scope}


def _query(db, subject, sid, cap, arguments, private, recheck, record):
    if cap != FREE:
        return db.execute(subject, cap, _arguments(arguments, private), sid)

    sql = arguments["sql"]
    preview = arguments.get("dry_run", False)
    # A model may preview a grouped query and its independent total together.
    # Each one-use receipt is bound to both original and normalized statements,
    # even when they are consumed by separate batches or in reverse order.
    previews = private.setdefault("previews", {})
    stamp, sql_hash = _receipt(sql, private["authority"], record)
    if preview or stamp not in previews:
        checked = db.execute(subject, cap, {"sql": sql, "dry_run": True}, sid)
        recheck()
        if (checked.get("dry_run") is not True or checked["source_id"] != sid
                or checked["source_revision"] != record["revision"]
                or checked["sql_sha256"] != sql_hash):
            raise PermissionError
        previews[stamp] = True
        if preview:
            return checked
    del previews[stamp]
    result = db.execute(subject, cap, arguments, sid)
    if result["sql_sha256"] != sql_hash:
        raise PermissionError
    return result


_SECRET = re.compile(r"(?i)(?:^|[_-])(?:token|password|passwd|pwd|secret|authorization|cookie|"
                     r"credentials?|api[_-]?key|private[_-]?key|session[_-]?id)$|密码|口令|密钥")
_UNSAFE = re.compile(r"(?i)(?:[a-z][a-z0-9+.-]{0,24}:)?//[^\s<>()，。]+|"
                     r"(?:authorization|cookie|bearer|principal[_-]?ref|session[_-]?id)(?:\s*[:=：]\s*|\s+)[^\r\n]+")
_FIELDS = frozenset("""
    capability source_id source_name source_revision queried_at columns rows truncated row_limit
    semantic_catalog freshness resolved_department_scope has_more next_after_id directory_semantics
    offset next_offset total_columns returned_columns total_people returned_people total_groups top_n
    dry_run total_matching returned next_cursor date_basis coverage snapshot_scope order pagination_note
    evidence_format analysis content_complete
""".split())


def _clean(value):
    if isinstance(value, str):
        return _UNSAFE.sub("[已隐藏]", redact_sensitive_text(value)[0])
    if isinstance(value, list):
        return [_clean(item) for item in value]
    if isinstance(value, dict):
        return {_clean(k): "[已隐藏]" if _SECRET.search(k) else _clean(v) for k, v in value.items()}
    if type(value) is int and abs(value) > 2**53 - 1:
        return str(value)
    return value


def _project(raw, cap, arguments, private):
    result = {k: raw[k] for k in _FIELDS if k in raw}
    if cap == SCHEMA:
        result["notes"] = raw.get("notes", [])
    if cap == COMMENTS:
        for row in result["rows"]:
            if "comment_scope" in row:
                scope = row["comment_scope"]
                ref = _digest([private["authority"], scope])
                private.setdefault("comments", {})[ref] = scope
                row["comment_scope"] = ref
    if cap == FREE and raw.get("dry_run"):
        result["explain_summary"] = {k: v for k, v in raw["explain_summary"].items()
                                     if k in {"node_type", "startup_cost", "total_cost", "plan_rows", "plan_width"}}
    if cap == ANALYZE:
        limit = 10 if arguments.get("group_by") == "project_hours_top10" else arguments.get("top_n")
        if limit:
            result.update(coverage="top_n", limit=limit)
        elif raw["truncated"] and "coverage" not in result:
            result["coverage"] = "partial"
    return result


def _authority(subject, credential, sid, grant, record, allowed):
    return _digest([subject, credential, sid, grant["revision"], record["revision"], sorted(allowed)])


def _prepare(service, subject, credential, row, state, key, args, *, before_query=None):
    validate(key, args)
    limits = state.get("limits", {})
    if limits.get("noFetch") and (key != EXECUTE or args["capability"] not in reports.CAPABILITIES):
        raise PermissionError
    allowed = allowed_capabilities(state)
    if not allowed or subject != row["subject"]:
        raise PermissionError
    _require(service, subject, credential, key, args)
    db = IndependentDatabase(service.home, before_query=before_query)
    sources, multiple = _sources(db, subject, allowed)
    if key == CATALOG:
        return _discover(sources, multiple, args)

    cap, arguments = args["capability"], args["arguments"]
    if cap not in allowed:
        raise DatabaseRejected("DATABASE_CAPABILITY_DENIED")
    if cap in reports.CAPABILITIES:
        if limits.get("noSend") or limits.get("previewOnly"):
            raise PermissionError
        original = reports.require_original(state, row, args)
        sid = original["source_id"]
        if (args.get("source_id", sid) != sid or sid not in sources
                or original["query_capability"] not in sources[sid]["capabilities"]):
            raise DatabaseRejected("DATABASE_CAPABILITY_DENIED")
    else:
        sid = args.get("source_id") or db.resolve_omitted_source(subject)
        if sid not in sources:
            raise DatabaseRejected("DATABASE_CAPABILITY_DENIED")
    caps = sources[sid]["capabilities"]
    if cap not in caps or ("has_comments" in arguments and COMMENTS not in caps):
        raise DatabaseRejected("DATABASE_CAPABILITY_DENIED")
    grant, record = db.snapshot(subject, reports.EXPORT if cap in reports.CAPABILITIES else cap, sid)
    private = _private(state, sid)
    authority = _authority(subject, credential, sid, grant, record, allowed)
    if private.get("authority", authority) != authority:
        raise PermissionError
    return db, sid, grant, record, authority


def preflight(service, subject, credential, row, state, key, args):
    """Check one member without consuming receipts or reading business data."""
    checked = _prepare(service, subject, credential, row, state, key, args)
    if key == CATALOG:
        return
    _, sid, grant, record, authority = checked
    cap, data = args["capability"], args["arguments"]
    if cap in reports.CAPABILITIES:
        return
    private = _private(state, sid)
    if cap == FREE:
        stamp, _ = _receipt(data["sql"], authority, record)
        return stamp, data.get("dry_run", False)
    if cap == SCHEMA:
        schema_offset(data)
    elif cap == DIRECTORY:
        directory_filters(data)
    else:
        actual = _arguments(data, private)
        plan = compile_query(cap, actual, source_scope=f"{sid}:{record['revision']}:{subject}:{grant['revision']}:")
        if cap == COMMENTS:
            from agentbridge.database.evidence import verify_comment_scope
            verify_comment_scope(plan, sid, actual)


def preflight_group(service, credential, row, state, calls):
    """All members must be independent of changes made by their siblings."""
    previews, reads = set(), set()
    for call in calls:
        key, args = call["key"], call["args"]
        if key == EXECUTE and args.get("capability") in reports.CAPABILITIES:
            raise ValueError("Report actions must run alone")
        receipt = preflight(service, row["subject"], credential, row, state, key, args)
        if receipt:
            stamp, preview = receipt
            if stamp in reads or stamp in previews:
                raise ValueError
            (previews if preview else reads).add(stamp)
    # A new preview must not consume or change an automatic read's precheck.
    # A distinct read with a receipt from a prior step stays independent.
    if state["route"].get("autonomy"):
        prior = {ref for item in state.get("private", {}).get("databaseSources", {}).values()
                 for ref in item.get("previews", {})}
    else:
        prior = state.get("private", {}).get("database", {}).get("previews", {})
    if previews and reads.difference(prior):
        raise ValueError


def execute(service, host, credential, row, state, key, args, call_id, *, before_query=None):
    subject = row["subject"]
    try:
        checked = _prepare(service, subject, credential, row, state, key, args, before_query=before_query)
        if key == CATALOG:
            result = checked
            # Describe the link from a source to its optional analysis methods.
            # Discovery never selects or runs an assistant on the user's behalf.
            if (result.get("sources") and state["route"].get("autonomy")
                    and {"agentbridge_skill_catalog", "search_context"} <= state.get("index", {}).keys()):
                result["methodLookup"] = (
                    "库内内容的分析或复盘可先用 agentbridge_skill_catalog(source_id=本库标识) 核对可用方法。"
                    "用 search_context(kind=method,query=助手id,profile=模式,source_id=本库标识) 读取匹配规范。"
                    "尊重本人禁用或选定的方法，未读取不得声称采用。方法不提供数据或权限。"
                )
        else:
            cap, arguments = args["capability"], args["arguments"]
            db, sid, grant, record, authority = checked
            parts = state.setdefault("private", {})
            private = parts.setdefault("database", {})
            if state["route"].get("autonomy"):
                private = parts.setdefault("databaseSources", {}).setdefault(sid, {})
            private["authority"] = authority

            def recheck():
                _require(service, subject, credential, key, args)
                db.unchanged(subject, reports.EXPORT if cap in reports.CAPABILITIES else cap, sid, grant, record)

            if cap in reports.CAPABILITIES:
                return reports.execute(service, row, state, db, args, grant, record, recheck)

            try:
                raw = _query(db, subject, sid, cap, arguments, private, recheck, record)
            except DatabaseRejected as exc:
                if str(exc) != "DATABASE_SCHEMA_CHANGED" or not state["route"].get("autonomy"):
                    raise
                # The source changed. Do not reuse its old schemas, queries
                # or previews. Original evidence remains accessible by ref.
                private["schemaVersion"] = private.get("schemaVersion", 0) + 1
                private.pop("previews", None)
                recheck()
                result = rejection_result(exc)
                if SCHEMA in grant["capabilities"]:
                    result["recovery"] = dict(action="inspect_schema", retry_same_request=False,
                                              instruction="按相同 source_id 重读 database.schema，核对字段和范围，再预检修正后的语句。")
                return _clean(result)
            recheck()
            if (raw["source_id"], raw["capability"], raw["source_revision"]) != (sid, cap, record["revision"]):
                raise PermissionError
            result = _project(raw, cap, arguments, private)
            if reports.EXPORT in allowed_capabilities(state) and reports.EXPORT in grant["capabilities"]:
                reports.remember(state, row, grant, arguments, raw, result)
    except DatabaseRejected as exc:
        if str(exc) == "DATABASE_AUTHORIZATION_CHANGED":
            raise PermissionError from None
        if str(exc) in reports.MESSAGES:
            return {"status": "rejected", "code": str(exc), "message": reports.MESSAGES[str(exc)]}
        if not re.fullmatch(r"(?:INVALID_)?DATABASE_[A-Z_]+", str(exc)):
            return {"status": "unavailable"}
        return _clean(rejection_result(exc))
    _require(service, subject, credential, key, args)
    return {"status": "succeeded", "result": _clean(result)}
