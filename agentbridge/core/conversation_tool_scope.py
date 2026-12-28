"""Schedule authorized reads and preserve source-specific receipts for the full step."""
import json
from uuid import uuid4

from . import conversation_tool_catalog as catalog, conversation_tool_links as links
from . import conversation_tool_store as store

# These platform actions inspect authorized metadata or evidence. They may
# share preflight with unrelated reads but still run serially to preserve
# each call's provenance. Never infer eligibility from the platform prefix.
_PLATFORM_READS = frozenset(catalog.NAVIGATION | {
    "list_results",
    catalog.PROFILE, catalog.CATALOG, catalog.DETAIL,
    "analyze_results", "search_context", "read_context",
})


def enabled(state):
    analysis = state.get("analysis") or {}
    return (state.get("route", {}).get("autonomy") and not state.get("choice")
            and (analysis.get("mode") == "pause"
                 or (not analysis or analysis.get("expand")) and state.get("analysisTools") is None)
            and not state.get("indexSummaryOnly") and not state.get("private", {}).get("mediaLookup"))


def independent(call):
    """Classify using reviewed adapter actions, not the provider's readOnly hint."""
    from . import conversation_tool_database as database, conversation_tool_field as field
    from . import conversation_tool_oa as oa, conversation_tool_yuque as yuque

    key = call["key"]
    if key in oa._READS:
        return key not in oa.SINGLE_ONLY
    if key == database.EXECUTE:
        cap = call["args"].get("capability")
        return isinstance(cap, str) and cap in database.READS
    return key in field._READS or key in yuque._READS or key == database.CATALOG


def _invalid(state, call):
    spec = state["index"][call["key"]]["parameters"]
    args = call["args"]
    fields = spec.get("properties", {})
    missing = set(spec.get("required", ())) - args.keys()
    text = "检查参数的类型、范围、格式及组合，按函数定义修改后再试。"
    if missing:
        text = "缺少必填字段 " + "、".join(sorted(missing))
    elif fields and args.keys() - fields.keys():
        text = "包含未定义参数，只能使用 " + "、".join(sorted(fields))
    elif args.get("start_date") and args.get("end_date"):
        text = "日期请使用 YYYY-MM-DD，起始日不能晚于截止日。"
    elif call["key"] == "database_execute":
        text = "按该来源的 input_schema 修正参数。语句若有变化须重新预检。"
    elif call["key"] in ("oa_workflow_done_list", "oa_workflow_sent_list"):
        text = "每次选择一个时间段，传 temporal 或起止日期，两者不能混用。"
    return dict(status="invalid_arguments", executed=False, canRevise=True, constraint=text)


def reserve(db, service, token, row, host, state, calls):
    """Return per-call errors and whether these reads may run concurrently."""
    errors, reads, bindings = {}, [], []
    visible = catalog.visible(state)
    if state.get("analysis", {}).get("mode") == "pause":
        from . import conversation_tool_progress as progress
        progress.preflight(state, calls)
    # Keep provider call IDs, original arguments and the signed wire group
    # unchanged. Cache policy is not an argument to any downstream adapter.
    normalized = []
    for c in calls:
        try:
            normalized.append(dict(c, args=adapter_args(c)))
        except ValueError:
            normalized.append(c)  # the ordinary adapter validator rejects it
    calls = normalized
    pure = all(independent(c) for c in calls)
    separable = all(independent(c) or c["key"] in _PLATFORM_READS for c in calls)
    if not separable and len(calls) > 1:
        # Mixed groups keep their former atomic preflight and effect checks.
        for call in calls:
            catalog.validate(visible, call["key"], call["args"])
        scope = catalog.preflight(service, token, row, state, calls)
        if scope:
            key = next(c["key"] for c in calls if catalog.domain(c["key"]) == store.scope_domain(scope))
            store.bind_read(db, service, row, token, host, scope, key)
        return errors, False
    for i, call in enumerate(calls):
        key, args = call["key"], call["args"]
        try:
            catalog.validate(visible, key, args)
            if key == "read_result":
                catalog.page(state, args["resultRef"], args.get("offset", 0), fields=args.get("fields"))
            scope = catalog.preflight(service, token, row, state, [call])
        except (TypeError, ValueError):
            if not separable:
                raise
            errors[i] = (_invalid(state, call) if key in visible else
                         dict(status="invalid_arguments", executed=False, canRevise=True,
                              constraint="该操作不在本轮可见范围内。请按当前目录重新选择。"))
            continue
        if scope:
            bindings.append((i, scope, key))
            if store.scope_domain(scope) == "database":
                reads.append(i)
    if len(reads) > 1:
        from . import conversation_tool_database as database
        # Previews and statements are bound to a specific source.
        # Reject that subset without losing unrelated reads or other databases.
        batches = {}
        for i in reads:
            batches.setdefault(calls[i]["args"].get("source_id"), []).append(i)
        if None in batches:
            # An omitted source might resolve to a named sibling's source.
            batches = {None: reads}
        for batch in batches.values():
            try:
                database.preflight_group(service, token, row, state, [calls[i] for i in batch])
            except (TypeError, ValueError):
                for i in batch:
                    errors[i] = _invalid(state, calls[i])
                    errors[i]["constraint"] = "此库组合无法预检。请逐项确认来源、参数和前一步回执，分别发起。"
    for i, scope, key in bindings:
        if i not in errors:
            store.bind_read(db, service, row, token, host, scope, key)
    names = {catalog.domain(c["key"]) for c in calls}
    # Separate state per service. The database worker may be thread-affine
    # and several independent queries can still share a credential or browser page.
    return errors, pure and len(calls) > 1 and not errors and len(names) == len(calls) and "database" not in names


def stamp(db, tid):
    record = store.run(db, tid)
    return catalog.digest([record["session_pin"], links.dependencies(db, tid)])


def refresh_schema(tool):
    """Offer a per-call cache control on independent reads only."""
    key = tool["name"]
    if not independent({"key": key, "args": {}}) and key != "database_execute":
        return tool
    spec = tool["parameters"]
    fields = {**spec["properties"], "refresh": {"type": "boolean"}}
    return dict(tool, parameters=dict(spec, properties=fields))


def adapter_args(call):
    if "refresh" not in call["args"] or not independent(call):
        return call["args"]
    if type(call["args"]["refresh"]) is not bool:
        raise ValueError
    return {k: v for k, v in call["args"].items() if k != "refresh"}


def _read_key(state, call):
    parts = [call["key"], adapter_args(call)]
    if call["key"] == "database_execute":
        sources = state.get("private", {}).get("databaseSources", {})
        sid = call["args"].get("source_id")
        parts.append({k: data["schemaVersion"] for k, data in sources.items()
                      if (not sid or sid == k) and "schemaVersion" in data})
    return catalog.digest(parts)


def remember(state, call, output):
    """Expose references only to the already projected, authorized result."""
    if output.get("status") != "succeeded" or not isinstance(output.get("result"), dict):
        return
    if not independent(call) and call["key"] != "analyze_results":
        return
    # A refresh can be byte-identical to the cached page but has a new version.
    # Only an actual cache hit retains the previous reference, in either group order.
    if prior := state.get("private", {}).get("reused", {}).pop(call.get("callId"), None):
        return prior
    ref = uuid4().hex
    state["refs"][ref] = catalog.encode(output).decode()
    if independent(call):
        state.setdefault("cachedReads", {})[_read_key(state, call)] = ref
    return ref


def reuse(state, call):
    if not independent(call) or call["args"].get("refresh"):
        return
    # A preflight receipt can be consumed only once and must be refreshed.
    if call["key"] == "database_execute" and call["args"]["capability"] == "database.free.read":
        return
    ref = state.get("cachedReads", {}).get(_read_key(state, call))
    if ref and ref in state["refs"]:
        if "callId" in call:
            state.setdefault("private", {}).setdefault("reused", {})[call["callId"]] = ref
        return json.loads(state["refs"][ref])


def transfer(base, source, target):
    """Merge additive, disjoint result references. Refuse ambiguous collisions."""
    for key, value in source.items():
        if key in base and value == base[key]:
            continue
        if isinstance(value, dict):
            transfer(base.get(key, {}), value, target.setdefault(key, {}))
        elif key not in target or target[key] == value:
            target[key] = value
        else:
            raise PermissionError
