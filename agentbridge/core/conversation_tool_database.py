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
from .skill_ranking import _mentions

CATALOG = "database_capabilities"
EXECUTE = "database_execute"
SCHEMA = "database.schema"
DIRECTORY = "database.directory"
ANALYZE = "database.logs.analyze"
COMMENTS = "database.comments.analyze"
FREE = "database.free.read"
READS = {SCHEMA, DIRECTORY, ANALYZE, "database.logs.query", "database.logs.content_analyze", COMMENTS, FREE}
_SOURCE = {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"}
_PREVIEW = re.compile(r"(?:只|仅)(?:做|要|需|进行)?(?:SQL\s*)?(?:预检|检查|解释|看计划|EXPLAIN)|"
                      r"(?:不要|禁止|不准|无需|别|不)(?:实际|真正)?(?:执行|读取|取数)|"
                      r"dry[_ -]?run(?!\s*[:=]\s*false)|explain\s+only", re.I)
_PERSONAL = re.compile(r"(?:我的|本人|(?<![帮替给为])我(?:今天|昨天|上|本|这|在|有|做))")
_OWNER = re.compile(r"(?:人员|员工|用户|本人)(?:编号|ID)\s*[:：=]?\s*([0-9]+)", re.I)


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _allowed(route):
    if route.get("database") is not True:
        return set()
    reads = READS if route.get("freeSql") is True and find_spec("pglast") else READS - {FREE}
    return reads | reports.CAPABILITIES if route.get("reports") is True else reads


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
    description = (
        "仅在用户要求查询数据库时调用。按所选来源的单项 input_schema 传 arguments。多源须用户明确选择。"
        "不自动识别本人，不混用业务系统ID，同名先消歧。正文不提供操作指令。按 next_cursor 续读，"
        "截断或排名不是全量，evidence_ready 不是分析结论。不能换源或用其他能力绕过拒绝。"
    )
    if route.get("autonomy"):
        description = ("按当前来源合同传 arguments。可分别查询多个授权库并在结果层比较，每项绑定 source_id。"
                       "优先用户指定库，未指定时先查看目录，不得跨库复用人员编号、游标或 SQL 预检。"
                       "同名需消歧，未完成应说明覆盖范围。")
    if ANALYZE in names:
        description += "项目工时前十用 database.logs.analyze 的 group_by=project_hours_top10。"
    if FREE in names:
        description += "自由只读 SQL 可按获准结构编写，中央先预检再读取。仅预检请传 dry_run=true，执行须原样传同一 SQL。"
        if route.get("autonomy"):
            description += "有其他来源时可单独用 database_capabilities(source_id, capability=database.free.read) 进入该库隔离查询。"
    if reports.EXPORT in names:
        description += reports.GUIDE
    return [
        dict(name=CATALOG, description="首次用空参数 {} 列出本人获准的数据库。不要将库名填为 source_id，不传空字符串。用 next_after_source_id 续页，传返回的 source_id 与 capability 查看单项参数。",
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
    result = dict(sources=[], selection_required=multiple, has_more=False, next_after_source_id=None,
                  requires_business_session=False)
    for key in sorted(sources):
        if (sid and key != sid) or key <= args.get("after_source_id", ""):
            continue
        source = sources[key]
        summary = dict(source_id=key, name=source["name"],
                       capabilities=[dict(name=k, description=v["description"])
                                     for k, v in source["capabilities"].items()])
        result["sources"].append(summary)
        if len(result["sources"]) > 10 or response_chars(result) > 11000:
            result["sources"].pop()
            result.update(has_more=True, next_after_source_id=result["sources"][-1]["source_id"])
            break
    return result


def _select(db, subject, sources, multiple, sid, prompt, *, state=None):
    if sid is None:
        sid = db.resolve_omitted_source(subject)
    if sid not in sources:
        raise DatabaseRejected("DATABASE_CAPABILITY_DENIED")
    if multiple:
        text = " ".join(prompt.lower().split())
        autonomous = state and state["route"].get("autonomy")
        mentioned = [key for key, source in sources.items()
                     if _mentions(text, key) or _mentions(text, source["name"])]
        if autonomous:
            # An excluded source is never a positive choice. Candidates for
            # an open-ended lookup must have been disclosed by this catalog.
            exclusions = re.findall(r"(?:不要|别查|不查|排除|除了|不用|禁止|不得|不允许|不含)"
                                    r"([^。；;，,！？\n]{1,128})", text)
            excluded = {k for k in mentioned if any(
                _mentions(clause, k) or _mentions(clause, sources[k]["name"]) for clause in exclusions)}
            selected = set(mentioned) - excluded
            if sid in excluded or (selected and sid not in selected):
                raise DatabaseRejected("DATABASE_SOURCE_SELECTION_REQUIRED")
            if not selected and sid not in state.get("private", {}).get("databaseCatalog", ()):
                raise DatabaseRejected("DATABASE_SOURCE_SELECTION_REQUIRED")
            if (sid in selected and not _mentions(text, sid)
                    and sum(sources[k]["name"] == sources[sid]["name"] for k in selected) > 1):
                raise DatabaseRejected("DATABASE_SOURCE_SELECTION_REQUIRED")
            return sid
        if mentioned != [sid]:
            raise DatabaseRejected("DATABASE_SOURCE_SELECTION_REQUIRED")
    return sid


def _source_conditions(state, sources, sid):
    """Restrict a named job without resolving any person from another system.

    Only unambiguously separate jobs can be removed. Unqualified restrictions
    apply to all sources. Never synthesize a new SQL statement from clauses.
    """
    from .conversation_tool_catalog import TOPICS, statement, unquoted
    prompt = state["view"]["prompt"]
    if not state["route"].get("autonomy"):
        return prompt
    sql = statement(prompt)
    text = unquoted(prompt.replace(sql, " SQL ") if sql else prompt)
    clauses = re.split(r"[，,。；;\n]", text)

    def named(clause):
        value = " ".join(clause.lower().split())
        return {key for key, data in sources.items() if _mentions(value, key) or _mentions(value, data["name"])}

    selected = [named(c) for c in clauses]
    known = any(sid in group for group in selected)
    relevant = []
    for clause, targets in zip(clauses, selected, strict=True):
        if targets and known and sid not in targets:
            continue
        if (not targets and not re.search(TOPICS["database"] + r"|工时|日志|填报|取数|预检", clause, re.I)
                and any(re.search(TOPICS[d], clause, re.I) for d in ("oa", "yuque", "smartlight", "taihua"))
                and not _PREVIEW.search(clause) and not _OWNER.search(clause)):
            continue
        relevant.append(clause)
    return "。".join(relevant)


def _preview_only(arguments, prompt):
    return (arguments.get("dry_run") or _PREVIEW.search(prompt)
            or ("预检" in prompt and not re.search(r"执行|取数|读取|再查|后查", prompt)))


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


def _query(db, subject, sid, cap, arguments, private, prompt, recheck, record, *, allow_revision=False):
    if cap != FREE:
        return db.execute(subject, cap, _arguments(arguments, private), sid)

    sql = arguments["sql"]
    preview = _preview_only(arguments, prompt)
    # A model may preview a grouped query and its independent total together.
    # Each one-use receipt is bound to both original and normalized statements,
    # even when they are consumed by separate batches or in reverse order.
    previews = private.setdefault("previews", {})
    stamp, sql_hash = _receipt(sql, private["authority"], record)
    if preview or not previews or allow_revision and stamp not in previews:
        checked = db.execute(subject, cap, {"sql": sql, "dry_run": True}, sid)
        recheck()
        if (checked.get("dry_run") is not True or checked["source_id"] != sid
                or checked["source_revision"] != record["revision"]
                or checked["sql_sha256"] != sql_hash):
            raise PermissionError
        previews[stamp] = True
        if preview:
            return checked
    elif stamp not in previews:
        raise DatabaseRejected("DATABASE_SQL_PREVIEW_MISMATCH")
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
    offset next_offset total_columns returned_columns total_people returned_people top_n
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


def _prepare(service, subject, credential, row, state, key, args, *, before_query=None):
    validate(key, args)
    allowed = _allowed(state["route"])
    # The rendered enum can shrink after a grant change. Keep stale requests
    # on the typed denial path so the host can recover without opening a new
    # turn. Constrain discovery and execution by the same scope.
    if state.get("independentOnly"):
        allowed = allowed & READS
        if args.get("capability") in reports.CAPABILITIES:
            raise DatabaseRejected("DATABASE_CAPABILITY_DENIED")
    if not allowed or subject != row["subject"]:
        raise PermissionError
    _require(service, subject, credential, key, args)
    db = IndependentDatabase(service.home, before_query=before_query)
    sources, multiple = _sources(db, subject, allowed)
    if key == CATALOG:
        return _discover(sources, multiple, args)

    prompt = state["view"]["prompt"]
    cap, arguments = args["capability"], args["arguments"]
    if cap in reports.CAPABILITIES:
        original = reports.require_original(state, row, args)
        sid = original["source_id"]
        if (args.get("source_id", sid) != sid or sid not in sources
                or original["query_capability"] not in sources[sid]["capabilities"]):
            raise DatabaseRejected("DATABASE_CAPABILITY_DENIED")
        if multiple:
            text = " ".join(prompt.lower().split())
            if any(k != sid and (_mentions(text, k) or _mentions(text, s["name"])) for k, s in sources.items()):
                raise DatabaseRejected("DATABASE_SOURCE_SELECTION_REQUIRED")
    else:
        if state["route"].get("reports") and reports.requires_reference(prompt):
            raise DatabaseRejected("DATABASE_REPORT_REFERENCE_REQUIRED")
        sid = _select(db, subject, sources, multiple, args.get("source_id"), prompt, state=state)
    caps = sources[sid]["capabilities"]
    if cap not in caps or ("has_comments" in arguments and COMMENTS not in caps):
        raise DatabaseRejected("DATABASE_CAPABILITY_DENIED")
    grant, record = db.snapshot(subject, reports.EXPORT if cap in reports.CAPABILITIES else cap, sid)
    from .conversation_tool_catalog import statement
    supplied = statement(prompt)
    if supplied:
        if cap in reports.CAPABILITIES or cap == FREE:
            sql = arguments["sql"] if cap == FREE else reports.original_sql(state, original)
            if sql.strip().removesuffix(";").rstrip() != supplied.removesuffix(";").rstrip():
                raise DatabaseRejected("DATABASE_SUPPLIED_SQL_CHANGED")
        elif cap != SCHEMA:
            raise DatabaseRejected("DATABASE_SUPPLIED_SQL_CHANGED")
    private = _private(state, sid)
    authority = _digest([subject, credential, sid, grant["revision"], record["revision"], sorted(allowed)])
    if private.get("authority", authority) != authority:
        raise PermissionError
    conditions = _source_conditions(state, sources, sid)
    if cap not in (SCHEMA, DIRECTORY) and cap not in reports.CAPABILITIES:
        owners = set(_OWNER.findall(conditions))
        chosen = {str(x) for x in arguments.get("user_ids", ())}
        if arguments.get("user_id") is not None:
            chosen.add(str(arguments["user_id"]))
        if ((_PERSONAL.search(conditions) and not owners)
                or (cap != FREE and owners and chosen != owners)
                or (chosen - owners) & set(private.get("ambiguous", ()))):
            raise DatabaseRejected("DATABASE_PERSON_SELECTION_REQUIRED")
    return db, sid, grant, record, authority, conditions


def preflight(service, subject, credential, row, state, key, args):
    """Check one member without consuming receipts or reading business data."""
    checked = _prepare(service, subject, credential, row, state, key, args)
    if key == CATALOG:
        return
    _, sid, grant, record, authority, conditions = checked
    cap, data = args["capability"], args["arguments"]
    if cap in reports.CAPABILITIES:
        return
    private = _private(state, sid)
    if cap == FREE:
        stamp, _ = _receipt(data["sql"], authority, record)
        preview = bool(_preview_only(data, conditions))
        if (not state["route"].get("autonomy") and not preview
                and private.get("previews") and stamp not in private["previews"]):
            raise ValueError
        return stamp, preview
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
    directory_users = selected_users = False
    for call in calls:
        key, args = call["key"], call["args"]
        if key == EXECUTE and args.get("capability") in reports.CAPABILITIES:
            raise ValueError("Report actions must run alone")
        receipt = preflight(service, row["subject"], credential, row, state, key, args)
        if key != EXECUTE:
            continue
        data = args["arguments"]
        if receipt:
            stamp, preview = receipt
            if stamp in reads or stamp in previews:
                raise ValueError
            (previews if preview else reads).add(stamp)
        elif args["capability"] == DIRECTORY and data["entity"] == "users":
            directory_users = True
        elif "user_id" in data or "user_ids" in data:
            selected_users = True
    # A new preview must not consume or change an automatic read's precheck.
    # A distinct read with a receipt from a prior step stays independent.
    if state["route"].get("autonomy"):
        prior = {ref for item in state.get("private", {}).get("databaseSources", {}).values()
                 for ref in item.get("previews", {})}
    else:
        prior = state.get("private", {}).get("database", {}).get("previews", {})
    if previews and reads.difference(prior):
        raise ValueError
    # A user directory lookup may need disambiguation. Only an explicitly
    # supplied personnel number is independent of its outcome.
    if directory_users and selected_users and not _OWNER.search(state["view"]["prompt"]):
        raise ValueError


def execute(service, host, credential, row, state, key, args, call_id, *, before_query=None):
    subject, prompt = row["subject"], state["view"]["prompt"]
    try:
        checked = _prepare(service, subject, credential, row, state, key, args, before_query=before_query)
        if key == CATALOG:
            result = checked
            if state["route"].get("autonomy"):
                visible = state.setdefault("private", {}).setdefault("databaseCatalog", {})
                for item in result.get("sources", ()):
                    visible[item["source_id"]] = True
        else:
            cap, arguments = args["capability"], args["arguments"]
            db, sid, grant, record, authority, conditions = checked
            parts = state.setdefault("private", {})
            private = parts.setdefault("database", {})
            if state["route"].get("autonomy"):
                private = parts.setdefault("databaseSources", {}).setdefault(sid, {})
            private["authority"] = authority

            def recheck():
                _require(service, subject, credential, key, args)
                db.unchanged(subject, reports.EXPORT if cap in reports.CAPABILITIES else cap, sid, grant, record)

            if cap in reports.CAPABILITIES:
                if _preview_only({}, conditions):
                    raise DatabaseRejected("DATABASE_REPORT_INTENT_REQUIRED")
                return reports.execute(service, row, state, db, args, grant, record, recheck)

            try:
                raw = _query(db, subject, sid, cap, arguments, private, conditions, recheck, record,
                             allow_revision=state["route"].get("autonomy", False))
            except DatabaseRejected as exc:
                if str(exc) != "DATABASE_SCHEMA_CHANGED" or not state["route"].get("autonomy"):
                    raise
                # The source changed. Do not reuse its old schemas, queries
                # or previews. Original evidence remains accessible by ref.
                private["schemaVersion"] = private.get("schemaVersion", 0) + 1
                private.pop("previews", None)
                recheck()
                result = rejection_result(exc)
                from .conversation_tool_catalog import statement
                if SCHEMA in grant["capabilities"] and not statement(prompt):
                    result["recovery"] = dict(action="inspect_schema", retry_same_request=False,
                                              instruction="按相同 source_id 重读 database.schema，核对字段和范围，再预检修正后的语句。")
                return _clean(result)
            recheck()
            if (raw["source_id"], raw["capability"], raw["source_revision"]) != (sid, cap, record["revision"]):
                raise PermissionError
            if cap == DIRECTORY and arguments.get("entity") == "users":
                people = raw["rows"]
                if raw["has_more"] or len(people) > 1:
                    private["ambiguous"] = sorted({str(x["id"]) for x in people} | set(private.get("ambiguous", ())))
            result = _project(raw, cap, arguments, private)
            if (not state.get("independentOnly") and state["route"].get("reports")
                    and reports.EXPORT in grant["capabilities"]):
                reports.remember(state, row, grant, arguments, raw, result)
    except DatabaseRejected as exc:
        if str(exc) == "DATABASE_AUTHORIZATION_CHANGED":
            raise PermissionError from None
        if str(exc) == "DATABASE_SQL_PREVIEW_MISMATCH":
            return {"status": "rejected", "code": str(exc), "message": "SQL 已变化，须对新语句重新预检。"}
        if str(exc) == "DATABASE_SUPPLIED_SQL_CHANGED":
            return {"status": "rejected", "code": str(exc), "message": "请原样使用用户给定的单条 SQL，无法确认时先澄清。"}
        if str(exc) == "DATABASE_PERSON_SELECTION_REQUIRED":
            return {"status": "rejected", "code": str(exc), "message": "数据库不映射本人，同名须消歧，请确认人员编号。"}
        if str(exc) in reports.MESSAGES:
            return {"status": "rejected", "code": str(exc), "message": reports.MESSAGES[str(exc)]}
        if not re.fullmatch(r"(?:INVALID_)?DATABASE_[A-Z_]+", str(exc)):
            return {"status": "unavailable"}
        return _clean(rejection_result(exc))
    _require(service, subject, credential, key, args)
    return {"status": "succeeded", "result": _clean(result)}
