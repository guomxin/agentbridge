"""Schedule authorized reads and preserve source-specific receipts for the full step."""
import json
from uuid import uuid4

from . import conversation_tool_catalog as catalog, conversation_tool_links as links
from . import conversation_tool_store as store, conversation_tool_display as display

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
    spec = catalog.visible(state).get(call["key"], state["index"][call["key"]])["parameters"]
    args = call["args"]
    fields = spec.get("properties", {})
    missing = set(spec.get("required", ())) - args.keys()
    text = "检查参数的类型、范围、格式及组合，按函数定义修改后再试。"
    if call["key"] == "oa_workflow_pending_list" and ("recheckRef" in args or "rowRefs" in args):
        from . import conversation_workflow_lists
        text = conversation_workflow_lists.recheck_hint(state, args)
    elif missing:
        text = "缺少必填字段 " + "、".join(sorted(missing))
    elif fields and args.keys() - fields.keys():
        text = "包含未定义参数，只能使用 " + "、".join(sorted(fields))
    elif args.get("start_date") and args.get("end_date"):
        text = "日期请使用 YYYY-MM-DD，起始日不能晚于截止日。"
    elif call["key"] == "database_execute":
        text = "按该来源的 input_schema 修正参数。语句若有变化须重新预检。"
    elif call["key"] in ("oa_workflow_done_list", "oa_workflow_sent_list"):
        text = "每次选择一个时间段，传 temporal 或起止日期，两者不能混用。"
    from time import time
    reason = "invalid_combination"
    revise = sorted(fields.keys() & args.keys())
    if missing:
        reason, revise = "missing_fields", sorted(missing)
    elif "display" in args or "positions" in args:
        reason = "invalid_display"
        if state["private"].get("groupedLists"):
            text = "本轮有组合清单，请省略 display 和 positions，核对各项结果后自行整理答复。"
        else:
            text = "重排需单独调用，使用完整结果的 resultRef 和不重复的原行号，不传分页或字段。"
    elif "listRef" in args:
        ref = args["listRef"]
        source = state["private"].get("workflowLists", {}).get(ref) if isinstance(ref, str) else None
        if not source:
            reason, text = "row_unavailable", "请使用可核实的同一清单及其已展示原行。"
        elif source["expires"] <= time() or source.get("until", float("inf")) <= time():
            reason, text = "source_expired", "本轮来源已过期。保留原选择，获准后再核对。"
        elif not source["scope"]["complete"]:
            reason, text = "incomplete_scope", "清单尚未取全，请核对缺口和补查条件。"
        elif "rowRef" in args or "rowRefs" in args:
            reason, text = "row_unavailable", "请核对同一清单的有序原行，不能混用其他版本的行。"
    elif "resultRef" in args:
        reason, text = "result_unavailable", "核对可用的 resultRef、字段和续读位置。"
    if call["key"] in ("agentbridge_task_plan_catalog", "agentbridge_task_plan_preview"):
        from . import conversation_tool_plans
        reason, revise, text = conversation_tool_plans.invalid_input(call["key"], args, state["private"])
    return dict(status="invalid_arguments", executed=False, canRevise=True, constraint=text,
                reason=reason, reviseFields=revise)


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
    for i, c in enumerate(calls):
        try:
            args = adapter_args(c)
            display.validate(state, c, len(calls))
            normalized.append(dict(c, args=args))
        except (TypeError, ValueError, KeyError):
            errors[i] = _invalid(state, c)
            normalized.append(c)
    calls = normalized
    pure = all(independent(c) for c in calls)
    for i, call in enumerate(calls):
        if i in errors:
            continue
        key, args = call["key"], call["args"]
        try:
            catalog.validate(visible, key, args)
            if key == "read_result":
                catalog.page(state, args["resultRef"], args.get("offset", 0), fields=args.get("fields"))
            scope = catalog.preflight(service, token, row, state, [call])
        except (TypeError, ValueError):
            errors[i] = (_invalid(state, call) if key in visible else
                         dict(status="invalid_arguments", executed=False, canRevise=True, reason="restricted",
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
    fields = display.fields(key)
    if key == "yuque_document_read":
        fields["resultRef"] = dict(type="string", minLength=1, maxLength=256,
            description="核对原版时传原目录、搜索或正文的 resultRef，document 填原文档 id。已有正文优先用 read_result 续读。")
    if independent({"key": key, "args": {}}) or key == "database_execute":
        fields["refresh"] = {"type": "boolean"}
    if not fields:
        return tool
    spec = tool["parameters"]
    return dict(tool, parameters=dict(spec, properties={**spec["properties"], **fields}))


def adapter_args(call):
    args = display.arguments(call)
    if "refresh" not in args or not independent(call):
        return args
    if type(args["refresh"]) is not bool:
        raise ValueError
    return {k: v for k, v in args.items() if k != "refresh"}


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
    if (call["key"] not in (catalog.CATALOG, catalog.DETAIL) or not isinstance(output.get("items"), list)) and (
            output.get("status") != "succeeded" or not isinstance(output.get("result"), dict)):
        return
    if not independent(call) and call["key"] not in display.LAYOUTS and call["key"] != "analyze_results":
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


def cached(state, call):
    if not independent(call) or call["args"].get("refresh"):
        return
    # A preflight receipt can be consumed only once and must be refreshed.
    if call["key"] == "database_execute" and call["args"]["capability"] == "database.free.read":
        return
    ref = state.get("cachedReads", {}).get(_read_key(state, call))
    if ref and ref in state["refs"]:
        return ref


def reuse(state, call):
    if ref := cached(state, call):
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
