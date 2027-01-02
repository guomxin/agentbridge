"""Owner-scoped OA watch proposals. Only the explicit confirmation may start observation."""
import time

from . import conversation_tool_oa as oa
from .business_watches import BusinessWatchError, WatchRecipientUnavailable, WATCH_STATES
from .conversation_tasks import _authorize
from .conversation_tool_catalog import _tool, digest
from .conversation_tool_oa_results import _issue, _project, _strings, _workflow_row, resolve

CREATE = "agentbridge_business_watch_create"
GET = "agentbridge_business_watch_get"
LIST = "agentbridge_business_watch_list"
UPDATE = "agentbridge_business_watch_update"
KEYS = (CREATE, GET, LIST, UPDATE)
SINGLE_ONLY = {CREATE, UPDATE}
_EVENTS = ("nodes", "handlers", "ended")
_REF = dict(type="string", minLength=32, maxLength=32)
_PROPOSAL = dict(type="object", additionalProperties=False, properties={
    "interval_seconds": dict(type="integer", minimum=900, maximum=86400),
    "expires_in_days": dict(type="integer", minimum=1, maximum=30),
    "event_types": dict(type="array", minItems=1, maxItems=3, items=dict(type="string", enum=list(_EVENTS))),
    "endpointRefs": dict(type="array", maxItems=8, items=_REF),
})


def _tools(create, autonomous=False):
    changes = {"preview": dict(_PROPOSAL, description="只看设置效果，不出卡。")} if create and autonomous else {}
    choices = (dict(proposal=dict(_PROPOSAL, description="准备本人确认卡，默认设置传 {}。确认前不执行。"),
                    **changes) if changes else {})
    actions = ["pause", "stop"] + (["resume"] if create else []) + (["configure"] if choices else [])
    help_text = (" 可传 preview 仅比较，或传 proposal 交本人确认。Telegram 提醒须从本轮 list 的"
                 " endpointRefs 选择本人端点，空数组仅在工作台查看。" if choices else "")
    return [
        _tool(LIST, "列出本人已设置的 OA 关注，非 OA 跟踪列表。续页保留状态筛选。",
              cursorRef=_REF, state=dict(type="string", enum=sorted(WATCH_STATES | {"all"})),
              limit=dict(type="integer", minimum=1, maximum=100)),
        _tool(GET, "用关注列表的 watchRef 查看本人关注的末次核验、观察时间及变化，非实时查询。"
              + ("可传 preview 比较候选频率、期限、事件和本人提醒端点。endpointRefs 来自 list，空数组只在工作台查看。"
                 "不会变更关注、发送或授权已读。" if changes else ""),
              ["watchRef"], watchRef=_REF, **changes),
        _tool(UPDATE, "仅按本人明确要求管理此前展示的关注。停止不会取消流程。"
              + ("需本人确认后生效。" if create else "当前只可暂停或停止。") + help_text,
              ["watchRef", "action", "expected_version"], watchRef=_REF,
              action=dict(type="string", enum=actions),
              expected_version=dict(type="integer", minimum=1), **choices),
        *([_tool(CREATE, "对 OA 历史行提议关注。默认每小时、7 天、所有变化、仅工作台，检查可能标为已读。"
                 + ("要求设置时用 proposal，另有分析可在出卡后继续。仅比较设置才用 preview。"
                    "提醒端点仅选 list 提供的 endpointRefs。" if choices else ""),
                 ["rowRef"], rowRef=_REF, **choices)] if create else []),
    ]


def _require(service, subject, credential, route):
    if route.get("oa") is not True or route.get("watches") is not True:
        raise PermissionError
    _authorize(service, subject, credential, {"oa:read"})
    service.business_watch.require_permission(subject)


def definitions(service, subject, credential, route):
    try:
        _require(service, subject, credential, route)
    except (KeyError, PermissionError):
        return []
    return _tools(route.get("watchCreate") is True, route.get("autonomy"))


def limited(tool, limits):
    """Constrain each mutation at the schema and at dispatch, including signed retries."""
    key = tool["name"]
    if key not in SINGLE_ONLY or not any(limits.get(k) for k in ("noFetch", "previewOnly", "noSend")):
        return tool
    spec = tool["parameters"]
    fields = dict(spec["properties"])
    fields.pop("proposal", None)
    if key == CREATE or limits.get("previewOnly"):
        if "preview" not in fields:
            return None
        return dict(tool, description="本轮仅可传 preview 在本地核对关注设置。不会更改关注、回源或发送。",
                    parameters=dict(spec, required=[*spec["required"], "preview"], properties=fields))
    # Never resume a background check or preserve an implicit push target on
    # a restricted turn. GET.preview still compares the proposed configuration.
    fields["action"] = dict(type="string", enum=["pause", "stop"])
    fields.pop("preview", None)
    return dict(tool, description="仅可暂停或停止原关注，须本人确认。不会发送通知或取消流程。",
                parameters=dict(spec, properties=fields))


def positioned(tool, positions=None, *, requery=False):
    """Use only the original delivered list for a positional watch proposal."""
    spec = tool["parameters"]
    fields = dict(spec["properties"])
    if not requery:
        del fields["rowRef"]
    fields["displayPosition"] = dict(type="integer", minimum=1)
    if positions is not None:
        fields["displayPosition"]["enum"] = sorted(map(int, positions))
    if requery:
        return dict(tool, description=tool["description"] +
                    " 新查历史用本轮对应行 rowRef，不传序号。选原实收清单时同时传原 rowRef 和原 displayPosition。"
                    "来源不清时请先展示并请本人选择。",
                    parameters=dict(spec, properties=fields))
    required = ["displayPosition" if k == "rowRef" else k for k in spec["required"]]
    note = " 默认设置用 preview={}。" if "preview" in required else ""
    return dict(tool, description=tool["description"] + " 用 displayPosition 直接引用原实收清单，无需重查。详情读取顺序不改变序号。" + note,
                parameters=dict(spec, required=required, properties=fields))


def validate(key, args):
    if key not in KEYS:
        raise PermissionError
    tool = next(t for t in _tools(True, True) if t["name"] == key)
    if key == CREATE and "displayPosition" in args:
        tool = positioned(tool, requery="rowRef" in args)
    oa._validate(args, tool["parameters"])
    if (("preview" in args and "proposal" in args)
            or args.get("action") in ("stop", "pause") and "proposal" in args
            or args.get("action") == "configure" and not ("proposal" in args or "preview" in args)):
        raise ValueError
    if "preview" in args or "proposal" in args:
        preview = args.get("preview", args.get("proposal"))
        # On creation all settings are optional. An empty object requests the
        # advertised defaults. Comparing or changing an existing watch needs a field.
        if (not preview and key != CREATE) or any(len(set(v)) != len(v) for v in preview.values() if isinstance(v, list)):
            raise ValueError


def _resume(state):
    return state["private"].get("resume", {}).get("oa", {})


def requery(state):
    private = state["private"]
    return bool(private.get("watchRequery") and not private.get("watchSummaries")
                and "watchPreviewRows" not in private)


def target(state, args):
    rows = _resume(state).get("rows", {})
    positions = state["private"].get("watchPositions")
    # Only cross-turn previews need the receipt-bound map and its expiry.
    # Locally held rows still use the normal preview-only schema in preflight.
    if "watchPreviewRows" in state["private"]:
        if (not state.get("limits", {}).get("noFetch") or not positions
                or "preview" not in args or "proposal" in args
                or state["private"].get("resumeExpiry", 0) <= time.time()):
            raise PermissionError
        rows = state["private"]["watchPreviewRows"]
    ref = args.get("rowRef")
    fresh = state["private"].get("watchHistoryRows", {})
    if ref in fresh and (not positions or requery(state)):
        if "displayPosition" in args or state.get("limits", {}).get("noFetch"):
            raise ValueError
        item = state["private"]["oa"].get(ref)
        if not item or item.get("collection") != fresh[ref]:
            raise PermissionError
    elif positions is not None:
        rank = args.get("displayPosition")
        if type(rank) is not int or (ref != positions.get(str(rank)) if requery(state) else ref is not None):
            raise ValueError
        item = rows.get(positions.get(str(rank)))
        if not item or item.get("displayPosition") != rank:
            raise PermissionError
    else:
        item = rows.get(args.get("rowRef"))
    if not item or item["kind"] != "rowRef" or not item.get("target_ref") or item["collection"] not in ("sent", "done"):
        raise PermissionError
    return item


def _hosts(state, refs):
    known = state["private"].get("watchHosts", {})
    if len(refs) > 8 or not set(refs) <= known.keys():
        raise ValueError
    return [known[ref] for ref in refs]


def preflight(service, subject, credential, row, state, key, args):
    validate(key, args)
    route = state["route"]
    if row["subject"] != subject or (route.get("watchCreate") is not True and (
            key == CREATE or key == UPDATE and args["action"] not in ("pause", "stop"))):
        raise PermissionError
    if key in SINGLE_ONLY and (limits := state.get("limits")):
        original = next(t for t in _tools(route.get("watchCreate"), route.get("autonomy")) if t["name"] == key)
        selected = limited(original, limits)
        if not selected:
            raise PermissionError
        if key == CREATE and (positions := state["private"].get("watchPositions")):
            selected = positioned(selected, positions, requery=requery(state))
        oa._validate(args, selected["parameters"])
    _require(service, subject, credential, route)
    if ("preview" in args or "proposal" in args) and not (route.get("autonomy") and route.get("watchCreate")):
        raise PermissionError
    if "proposal" in args:
        _hosts(state, args["proposal"].get("endpointRefs", []))
    if key == LIST:
        if "cursorRef" not in args:
            return None
        page = resolve(state, args["cursorRef"], "watchCursor")
        if page["filter"] != args.get("state", "all"):
            raise ValueError
        return page["cursor"]
    if key == CREATE:
        if summaries := state["private"].get("watchSummaries"):
            rank = args.get("displayPosition")
            summary = summaries.get(state["private"]["watchPositions"].get(str(rank)))
            if (type(rank) is not int or not summary or summary["displayPosition"] != rank
                    or set(args) != {"displayPosition", "preview"}
                    or state["private"]["watchSummaryPin"] != oa.pin(service, subject, credential, route)
                    or not any(state.get("limits", {}).get(k) for k in ("previewOnly", "noFetch"))
                    or state.get("confirmed") or state["private"].get("resumeExpiry", 0) <= time.time()):
                raise PermissionError
            return summary
        return target(state, args)
    watches = _resume(state).get("watches", {})
    source = watches.get(args["watchRef"])
    if not source or key == UPDATE and source["version"] != args["expected_version"]:
        raise PermissionError
    return source


def _watch(state, watch):
    resume = state["private"].setdefault("resume", {}).setdefault("oa", {}).setdefault("watches", {})
    hints = state["private"].setdefault("hints", {}).setdefault("oa", {}).setdefault("watches", {})
    source = {k: watch[k] for k in ("watch_id", "version", "title", "interval_seconds", "expires_at", "event_types")}
    source["pushCount"] = len(watch.get("endpoint_ids", []))
    if source["pushCount"]:
        source["recipientCodes"] = [_recipient_code(eid) for eid in watch["endpoint_ids"]]
    # Replace older versions, never promote a newly observed version to a user selection.
    for ref, old in list(resume.items()):
        if old["watch_id"] == watch["watch_id"] and old != source:
            del resume[ref]
            hints.pop(ref, None)
    ref = next((k for k, v in resume.items() if v == source), None)
    if not ref:
        ref = _issue(state, "watchRef", **source)
        resume[ref] = source
    hints[ref] = _project(watch, "title version state")
    public = _project(watch, "title state version created_at updated_at expires_at interval_seconds allow_mark_read "
                      "last_checked_at next_check_at last_verified_at last_source_observed_at last_check_status "
                      "background_paused change_seq pause_reason consecutive_failures")
    public.update(watchRef=ref, **_strings(watch, "event_types"), pushCount=len(watch.get("endpoint_ids", [])))
    if state["route"].get("autonomy"):
        # A visible comparison aid only. An operation still needs an issued
        # reference, owner binding, version and an explicit confirmation.
        public["watchCode"] = hints[ref]["watchCode"] = _watch_code(watch)
        if source["pushCount"]:
            public["recipientCodes"] = source["recipientCodes"]
    if watch.get("snapshot"):
        public["snapshot"] = _workflow_row(watch["snapshot"])
    return public


def _watch_code(watch):
    return digest(["watch", watch["watch_id"]])[:12].upper()


def _recipient_code(eid):
    return digest(["watch-recipient", eid])[:12].upper()


def _event(item):
    result = {**_project(item, "sequence event_type observed_at created_at"), **_strings(item, "change_types")}
    changes = {}
    for rule, pair in item["diff"].items():
        if rule == "ended":
            changes[rule] = _project(pair, "before after")
        elif rule == "nodes":
            changes[rule] = _strings(pair, "before after")
        elif rule == "handlers":
            changes[rule] = {side: _workflow_row(dict(current_nodes=data["nodes"], current_handlers=data["current_handlers"]))
                             for side, data in pair.items() if side in ("before", "after")}
    return dict(result, diff=changes)


def _creation_options(options):
    return dict({"interval_seconds": 3600, "expires_in_days": 7,
                 "event_types": list(_EVENTS), "endpointRefs": []}, **options)


def summary(state, args):
    """Make the defaults and actual host choices explicit on the signed confirmation."""
    options = dict(args.get("proposal", {}))
    if "rowRef" in args or "displayPosition" in args:
        options = _creation_options(options)
    elif args["action"] in ("resume", "configure"):
        current = _resume(state)["watches"][args["watchRef"]]
        options = {**{k: current[k] for k in ("interval_seconds", "event_types") if k in current}, **options}
        if "expires_in_days" not in options and "expires_at" in current:
            options["expires_at"] = current["expires_at"]
        if "endpointRefs" not in options and "pushCount" in current:
            options["保留原提醒端点数"] = current["pushCount"]
            if current.get("recipientCodes"):
                options["保留原提醒端核对码"] = current["recipientCodes"]
    if "endpointRefs" in options:
        selected = options.pop("endpointRefs")
        options["telegram"] = _hosts(state, selected)
        if selected:
            codes = {ref: _recipient_code(eid) for eid, ref in state["private"]["watchEndpoints"].items()}
            options["提醒端核对码"] = [codes[ref] for ref in selected]
    if "watchRef" in args and state["route"].get("autonomy"):
        return dict(args, 关注核对码=_watch_code(_resume(state)["watches"][args["watchRef"]]), proposal=options)
    if "displayPosition" in args:
        return dict(原清单序号=args["displayPosition"], proposal=options)
    if args.get("rowRef") in state["private"].get("watchHistoryRows", {}):
        return dict(来源="本轮新查的流程历史", proposal=options)
    return dict(args, proposal=options)


def _candidate(service, row, state, proposal):
    requested = proposal.get("endpointRefs", [])
    if not requested:
        return []
    available = _endpoints(service, row, state)
    by_ref = {ref: eid for eid, ref in state["private"]["watchEndpoints"].items()
              if ref in available and available[ref]["channel"] == "telegram"}
    if len(requested) > 8 or set(requested) - by_ref.keys():
        raise ValueError
    return [by_ref[r] for r in requested]


def _verify_target(watches, subject, source):
    target = watches.resolve_reference(subject, source["target_ref"])
    if (target["collection"] != source["collection"] or target["source"]["title"] != source["title"]
            or target["source"]["affair_id"] != source["affair_id"]):
        raise PermissionError


def _manage(service, row, state, key, args, source):
    subject, watches = row["subject"], service.business_watch
    if "preview" in args:
        candidate = args["preview"]
        if key == CREATE:
            candidate = _creation_options(candidate)
            _candidate(service, row, state, candidate)
            _verify_target(watches, subject, source)
            preview = dict(proposed=candidate, changed=False, sent=False, requiresConfirmation=True,
                           markReadConsent=False)
            if "displayPosition" in args:
                preview.update(_project(source, "displayPosition title date collection"))
        else:
            current = watches.get(subject, source["watch_id"])["watch"]
            if current["version"] != source["version"]:
                return {"status": "stale"}
            preview = _preview(service, row, state, current, candidate)
        return dict(status="succeeded", result=dict(preview=preview))
    if not state.get("confirmed"):
        return dict(status="confirmation_required", executed=False)
    options = dict(args.get("proposal", {}))
    if "endpointRefs" in options:
        try:
            options["endpoint_ids"] = _candidate(service, row, state, options)
        except ValueError:
            return {"status": "stale", "nextStep": "尚未更改关注，请重新选择本人已绑定的提醒端。"}
        if options["endpoint_ids"]:
            options["recipient_choices"] = {eid: state["private"]["watchEndpointProofs"][eid]
                                            for eid in options["endpoint_ids"]}
        del options["endpointRefs"]
    if key == CREATE:
        _verify_target(watches, subject, source)
        options.update(target_ref=source["target_ref"], idempotency_key=digest(["native-watch", subject, state["actionId"]]))
        outcome = watches.create(subject, options)
    else:
        current = watches.get(subject, source["watch_id"])["watch"]
        if any(current[k] != source[k] for k in ("watch_id", "title", "version")):
            return {"status": "stale", "nextStep": "关注已变化，请重新查看并确认。"}
        if args["action"] == "resume" and not current["allow_mark_read"]:
            return {"status": "unavailable", "nextStep": "该关注已限制标为已读。请本人在工作台调整后再恢复。"}
        options.update(action=args["action"], expected_version=source["version"])
        outcome = watches.update(subject, source["watch_id"], options)
    saved = outcome["watch"]
    verified = watches.get(subject, saved["watch_id"])["watch"]
    if any(saved[k] != verified[k] for k in ("watch_id", "version", "state")):
        raise RuntimeError("watch changed during verification")
    return {"status": "succeeded", "result": dict(watch=_watch(state, verified), reused=bool(outcome.get("reused")))}


def _endpoints(service, row, state):
    """Expose opaque, turn-local choices only. Never return downstream identifiers."""
    from uuid import uuid4
    from .business_watch_authority import choice_id
    refs = state["private"].setdefault("watchEndpoints", {})
    stamps = state["private"].setdefault("watchEndpointProofs", {})
    options = {}
    for endpoint in service.business_watch._recipient_endpoints(row["subject"]):
        if endpoint["client_type"] != "telegram":
            continue
        identity = endpoint["endpoint_id"]
        stamp = choice_id(identity, endpoint["_proof"])
        if stamps.get(identity) != stamp:
            stamps[identity] = stamp
            refs[identity] = uuid4().hex
        ref = refs[identity]
        options[ref] = dict(endpointRef=ref, recipientCode=_recipient_code(identity), channel=endpoint["client_type"],
                            host=endpoint["agent_host"], current=identity == row["endpoint"])
    state["private"]["watchHosts"] = {k: v["host"] for k, v in options.items() if v["channel"] == "telegram"}
    return options


def _preview(service, row, state, watch, proposal):
    endpoints = _endpoints(service, row, state)
    if not set(proposal.get("endpointRefs", ())) <= endpoints.keys():
        raise ValueError
    before = {k: watch[k] for k in ("interval_seconds", "event_types") if k in proposal}
    if "expires_in_days" in proposal:
        before["expires_at"] = watch["expires_at"]
    if "endpointRefs" in proposal:
        refs = state["private"]["watchEndpoints"]
        before["endpointRefs"] = [refs[k] for k in watch.get("endpoint_ids", ()) if refs.get(k) in endpoints]
        before["unavailable"] = len(watch.get("endpoint_ids", ())) - len(before["endpointRefs"])
    return dict(before=before, proposed=proposal, changed=False, sent=False,
                requiresConfirmation=True, markReadConsent=watch["allow_mark_read"])


def execute(service, host, credential, row, state, key, args, call_id):
    subject, route = row["subject"], state["route"]
    if route["host"] != host["agentHost"]:
        raise PermissionError
    before = oa.pin(service, subject, credential, route)
    source = preflight(service, subject, credential, row, state, key, args)
    watches = service.business_watch
    try:
        if key == LIST:
            page = watches.list(subject, cursor=source, limit=args.get("limit", 32), state=args.get("state"))
            public = {"items": [_watch(state, item) for item in page["items"]], "hasMore": page["hasMore"]}
            if route.get("autonomy") and route.get("watchCreate"):
                public["endpoints"] = list(_endpoints(service, row, state).values())
            if page["hasMore"]:
                public["cursorRef"] = _issue(state, "watchCursor", cursor=page["nextCursor"],
                                             filter=args.get("state", "all"))
            result = {"status": "succeeded", "result": public}
        elif key == GET:
            detail = watches.get(subject, source["watch_id"])
            if "preview" in args and source["version"] != detail["watch"]["version"]:
                return {"status": "stale", "nextStep": "关注已更新，请重新查看后再比较设置。"}
            result = {"status": "succeeded", "result": dict(watch=_watch(state, detail["watch"]),
                      events=[_event(item) for item in detail["events"]])}
            if "preview" in args:
                result["result"]["preview"] = _preview(service, row, state, detail["watch"], args["preview"])
        elif key == CREATE and state["private"].get("watchSummaries"):
            # A settings comparison has no target_ref. Keep it out of the management path.
            candidate = _creation_options(args["preview"])
            _candidate(service, row, state, candidate)
            preview = dict(source, proposed=candidate, settingsOnly=True, changed=False, sent=False,
                           requiresConfirmation=True, markReadConsent=False)
            result = dict(status="succeeded", result=dict(preview=preview))
        else:
            result = _manage(service, row, state, key, args, source)
    except BusinessWatchError as exc:
        if exc.code == "WATCH_SESSION_UNAVAILABLE":
            return {"status": "login_required", "nextStep": "登录 OA"}
        if isinstance(exc, WatchRecipientUnavailable) or (
                exc.code in ("WATCH_ENDPOINT_DENIED", "BUSINESS_WATCH_ENDPOINT_DENIED") and key == UPDATE):
            return {"status": "stale", "nextStep": "提醒端已失效，请重新选择本人已绑定的私聊。"}
        if exc.code in ("WATCH_REFERENCE_EXPIRED", "WATCH_REFERENCE_INVALID", "BUSINESS_WATCH_VERSION_CONFLICT",
                        "WATCH_ENDPOINT_CHANGED", "WATCH_AUTHORITY_CHANGED"):
            return {"status": "stale", "nextStep": "请重新查看流程或关注列表后再确认。"}
        if key in SINGLE_ONLY and state.get("confirmed"):
            raise
        return {"status": "unavailable"}
    _require(service, subject, credential, route)
    if before != oa.pin(service, subject, credential, route):
        raise PermissionError
    return result
