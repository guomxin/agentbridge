"""Owned OA watches. The user's original words authorize changes, never tool arguments."""
import re

from . import conversation_tool_oa as oa
from .business_watches import BusinessWatchError, WATCH_STATES
from .conversation_tasks import _authorize
from .conversation_tool_catalog import _tool, digest
from .conversation_tool_oa_results import _issue, _project, _strings, _workflow_row, resolve

CREATE = "agentbridge_business_watch_create"
GET = "agentbridge_business_watch_get"
LIST = "agentbridge_business_watch_list"
UPDATE = "agentbridge_business_watch_update"
KEYS = (CREATE, GET, LIST, UPDATE)
SINGLE_ONLY = {CREATE, UPDATE}
_ACTIONS = {"pause": "暂停", "stop": "停止", "resume": "恢复", "configure": "调整"}
_EVENTS = {"节点变化": "nodes", "处理人变化": "handlers", "流程结束": "ended"}
_REF = dict(type="string", minLength=32, maxLength=32)
_CREATE_HELP = ("请按已展示的唯一完整标题确认，例如“关注《流程标题》7天，每小时检查一次，"
                "不推送，我同意关注期间将事项标为已读”。也可指定在当前私聊提醒。")
_UPDATE_HELP = ("请用完整标题指明操作，例如“停止关注《流程标题》”或“调整《流程标题》的关注，"
                "每30分钟检查一次”。恢复时请确认关注期间的已读同意。")


_PROPOSAL = dict(type="object", additionalProperties=False, properties={
    "interval_seconds": dict(type="integer", minimum=900, maximum=86400),
    "expires_in_days": dict(type="integer", minimum=1, maximum=30),
    "event_types": dict(type="array", minItems=1, maxItems=3, items=dict(type="string", enum=list(_EVENTS.values()))),
    "endpointRefs": dict(type="array", maxItems=20, items=_REF),
})


def _tools(create, autonomous=False):
    changes = {"preview": _PROPOSAL} if create and autonomous else {}
    choices = dict(changes, proposal=_PROPOSAL) if changes else {}
    help_text = (" 可传 preview 仅比较，或按本人原话传 proposal。具名 Telegram 私聊提醒须从本轮 list 的"
                 " endpointRefs 选择本人指定的全部宿主。已读同意只能来自本人。" if choices else "")
    return [
        _tool(LIST, "列出本人已设置的 OA 关注，非 OA 跟踪列表。续页保留状态筛选。",
              cursorRef=_REF, state=dict(type="string", enum=sorted(WATCH_STATES | {"all"})),
              limit=dict(type="integer", minimum=1, maximum=100)),
        _tool(GET, "用关注列表的 watchRef 查看本人关注的末次核验、观察时间及变化，非实时查询。"
              + ("可传 preview 比较候选频率、期限、事件和本人提醒端点。endpointRefs 来自 list，空数组只在工作台查看。"
                 "不会变更关注、发送或授权已读。" if changes else ""),
              ["watchRef"], watchRef=_REF, **changes),
        _tool(UPDATE, "仅按本人明确要求管理此前展示的关注。停止不会取消流程。"
              + (_UPDATE_HELP if create else "当前只可暂停或停止。") + help_text,
              ["watchRef", "action", "expected_version"], watchRef=_REF,
              action=dict(type="string", enum=list(_ACTIONS) if create else ["pause", "stop"]),
              expected_version=dict(type="integer", minimum=1), **choices),
        *([_tool(CREATE, "使用此前展示的 OA 历史行设置持续关注。由中央核对本人原话中的选项。" + _CREATE_HELP + help_text,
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


def validate(key, args):
    if key not in KEYS:
        raise PermissionError
    oa._validate(args, next(t["parameters"] for t in _tools(True, True) if t["name"] == key))
    if "preview" in args and "proposal" in args:
        raise ValueError
    if "preview" in args or "proposal" in args:
        preview = args.get("preview", args.get("proposal"))
        if not preview or any(len(set(v)) != len(v) for v in preview.values() if isinstance(v, list)):
            raise ValueError


def _resume(state):
    return state["private"].get("resume", {}).get("oa", {})


def preflight(service, subject, credential, row, state, key, args):
    validate(key, args)
    route = state["route"]
    if row["subject"] != subject or (route.get("watchCreate") is not True and (
            key == CREATE or key == UPDATE and args["action"] not in ("pause", "stop"))):
        raise PermissionError
    _require(service, subject, credential, route)
    if ("preview" in args or "proposal" in args) and not (route.get("autonomy") and route.get("watchCreate")):
        raise PermissionError
    if key == LIST:
        if "cursorRef" not in args:
            return None
        page = resolve(state, args["cursorRef"], "watchCursor")
        if page["filter"] != args.get("state", "all"):
            raise ValueError
        return page["cursor"]
    if key == CREATE:
        item = _resume(state).get("rows", {}).get(args["rowRef"])
        if not item or item["kind"] != "rowRef" or not item.get("target_ref") or item["collection"] not in ("sent", "done"):
            raise PermissionError
        return item
    watches = _resume(state).get("watches", {})
    source = watches.get(args["watchRef"])
    if not source or key == UPDATE and (args["watchRef"] not in state["private"].get("watchInput", watches)
                                        or source["version"] != args["expected_version"]):
        raise PermissionError
    return source


def _options(row, key, args, source, peers, recipients=None):
    # Match complete clauses. Quoted examples, negations, conditional requests,
    # multiple targets and choices supplied by a model confer no authority.
    title = source["title"].strip()
    if not title or any(c in title for c in "《》\n\r"):
        return None
    # A clause separator inside an unquoted title could swallow an instruction
    # such as “，暂不执行”. Only accept that title inside explicit delimiters.
    escaped = re.escape(title)
    name = rf"《{escaped}》" if re.search(r"[,，;；。！!？?]", title) else rf"(?:《{escaped}》|{escaped})"
    action = args.get("action")
    verb = _ACTIONS.get(action, "")
    target = rf"(?:{verb}关注{name}|{verb}{name}的关注)" if action else rf"关注{name}"
    match = re.fullmatch(rf"(?:请)?(?:帮我)?{target}(.*?)[。！!]?", row["prompt"].strip())
    if not match:
        return None
    clauses = re.split("[,，;；]", match[1].strip().lstrip("，,").strip()) if match[1].strip() else []
    options, identity = {}, {}
    for clause in clauses:
        part = re.sub(r"[ \t]", "", clause)
        if period := re.fullmatch(r"(?:持续|关注|期限|改为)?([1-9][0-9]?)天", part):
            field, value = "expires_in_days", int(period[1])
            if value > 30:
                return None
        elif regular := re.fullmatch(r"(?:改为)?每(?:隔)?(半小时|一刻钟|天|日)(?:检查|查询)?(?:一次|1次)?", part):
            field = "interval_seconds"
            value = {"半小时": 1800, "一刻钟": 900, "天": 86400, "日": 86400}[regular[1]]
        elif interval := re.fullmatch(r"(?:改为)?每([1-9][0-9]{0,4})?(分钟|小时|秒)(?:检查|查询)?(?:一次|1次)?", part):
            field = "interval_seconds"
            value = int(interval[1] or 1) * {"分钟": 60, "小时": 3600, "秒": 1}[interval[2]]
            if not 900 <= value <= 86400:
                return None
        elif re.fullmatch(r"(?:仅|只)?(?:在)?(?:工作台查看|工作台提醒|工作台通知|不推送)", part):
            field, value = "endpoint_ids", []
        elif re.fullmatch(r"(?:仅|只)?(?:在)?当前(?:Telegram)?私聊(?:提醒|通知)", part, re.I):
            if row["channel"] != "telegram":
                return None
            field, value = "endpoint_ids", [row["endpoint"]]
        elif recipients and (named := re.fullmatch(
                r"(?:仅|只)?(?:在)?([a-z]+(?:[、和与][a-z]+)*)(?:Telegram)?私聊(?:提醒|通知)", part, re.I)):
            hosts = re.split("[、和与]", named[1].lower().removesuffix("telegram"))
            if any(h not in recipients for h in hosts) or len(set(hosts)) != len(hosts):
                return None
            field, value = "endpoint_ids", [recipients[h] for h in hosts]
        elif re.fullmatch(r"(?:我)?(?:明确)?(?:同意|允许)关注(?:期间|检查时?)(?:可能)?(?:将|把)?(?:事项|流程)?(?:标为|标记为)已读", part):
            field, value = "allow_mark_read", True
        elif part == "撤销已读同意":
            field, value = "allow_mark_read", False
        elif events := re.fullmatch(r"(?:仅|只)?提醒(.+)", part):
            names = events[1].split("、")
            if not set(names) <= _EVENTS.keys() or len(set(names)) != len(names):
                return None
            field, value = "event_types", [_EVENTS[n] for n in names]
        elif key == CREATE and (selector := re.fullmatch(r"(日期|发起人)(.+)", part)):
            field = "date" if selector[1] == "日期" else "sender"
            if field in identity:
                return None
            identity[field] = selector[2]
            continue
        else:
            return None
        if field in options:
            return None
        options[field] = value
    matches = [item for item in peers if item["title"].strip() == title
               and all(re.sub(r"[ \t]", "", str(item.get(k) or "")) == v for k, v in identity.items())]
    if matches != [source]:
        return None
    if key == CREATE:
        if not options.get("allow_mark_read") or not {"interval_seconds", "expires_in_days", "endpoint_ids"} <= options.keys():
            return None
    elif action == "resume" and not options.get("allow_mark_read"):
        return None
    elif action == "configure" and not options or action in ("pause", "stop") and options:
        return None
    return options


def _watch(state, watch):
    resume = state["private"].setdefault("resume", {}).setdefault("oa", {}).setdefault("watches", {})
    hints = state["private"].setdefault("hints", {}).setdefault("oa", {}).setdefault("watches", {})
    source = {k: watch[k] for k in ("watch_id", "version", "title")}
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
    if watch.get("snapshot"):
        public["snapshot"] = _workflow_row(watch["snapshot"])
    return public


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


def _display_selection(row, state, key, args, source):
    """Resolve only the original user's visible number, never a proposed index."""
    if not state["route"].get("autonomy"):
        return row
    from .conversation_oa_selection import ordinal

    kind, field = ("rows", "rowRef") if key == CREATE else ("watches", "watchRef")
    hints = state["private"].get("hints", {}).get("oa", {}).get(kind, {})
    ref = args[field]
    hint = hints.get(ref, {})
    position = hint.get("displayPosition")
    if not position or hint.get("title") != source["title"] or not re.fullmatch(r"[^《》\r\n]+", source["title"]):
        return row
    match = re.fullmatch(r"(?:请|帮我|请帮我)?(暂停|停止|恢复|调整)?关注(?:刚才|上面|上次)?(?:的)?第"
                         r"([1-9]\d{0,2}|[一二三四五六七八九十百两]+)[项个条份](.*)", row["prompt"].strip())
    if not match or ordinal(match[2].replace("两", "二")) != position:
        return row
    return {**row, "prompt": (match[1] or "") + "关注《" + source["title"] + "》" + match[3]}


def _command(row):
    # Reorder only complete clauses; never mine a quoted example for a command.
    text = row["prompt"].strip().rstrip("。！!")
    parts = re.split(r"[,，;；](?![^《》]*》)", text)
    heads = [i for i, part in enumerate(parts) if re.match(
        r"^(?:请)?(?:帮我)?(?:暂停|停止|恢复|调整)?(?:关注(?:《|刚才|第|上面|上次)|《)", part.strip())]
    if len(heads) == 1 and heads[0]:
        parts.insert(0, parts.pop(heads[0]))
        return dict(row, prompt="，".join(p.strip() for p in parts))
    return row


def _candidate(service, row, state, proposal):
    # A turn-local reference is necessary, but cannot select the recipient
    # by itself. The user must separately identify a unique active host.
    refs = state["private"].get("watchEndpoints", {})
    requested = proposal.get("endpointRefs", [])
    if len(requested) > 8 or set(requested) - set(refs.values()):
        raise ValueError
    if not requested:
        return {}, []
    available = _endpoints(service, row, state)
    hosts = {}
    for identity, ref in refs.items():
        if ref in available and available[ref]["channel"] == "telegram":
            hosts.setdefault(available[ref]["host"], []).append(identity)
    by_ref = {refs[e]: e for ids in hosts.values() for e in ids}
    if set(requested) - by_ref.keys():
        raise ValueError
    return {h: ids[0] for h, ids in hosts.items() if len(ids) == 1}, [by_ref[r] for r in requested]


def _verify_target(watches, subject, source):
    target = watches.resolve_reference(subject, source["target_ref"])
    if (target["collection"] != source["collection"] or target["source"]["title"] != source["title"]
            or target["source"]["affair_id"] != source["affair_id"]):
        raise PermissionError


def _manage(service, row, state, key, args, source):
    subject, watches = row["subject"], service.business_watch
    peers = _resume(state)["rows" if key == CREATE else "watches"].values()
    proposal = args.get("proposal", {})
    recipients, ids = _candidate(service, row, state, proposal)
    if "preview" in args:
        candidate = args["preview"]
        if key == CREATE:
            _candidate(service, row, state, candidate)
            _verify_target(watches, subject, source)
            preview = dict(proposed=candidate, changed=False, sent=False, requiresConfirmation=True,
                           markReadConsent=False)
        else:
            current = watches.get(subject, source["watch_id"])["watch"]
            if current["version"] != source["version"]:
                return {"status": "stale"}
            preview = _preview(service, row, state, current, candidate)
        return dict(status="succeeded", result=dict(preview=preview))
    if state["route"].get("autonomy"):
        from .conversation_tool_effect_scope import effect_sentence
        row = _command(dict(row, prompt=effect_sentence(row["prompt"])))
    selected = _display_selection(row, state, key, args, source)
    options = _options(selected, key, args, source, peers, recipients)
    expected = dict(proposal)
    if "endpointRefs" in expected:
        del expected["endpointRefs"]
        expected["endpoint_ids"] = ids
    if options is None or any(
            k not in options or (set(v) != set(options[k]) if isinstance(v, list) else v != options[k])
            for k, v in expected.items()):
        return {"status": "confirmation_required", "nextStep": _CREATE_HELP if key == CREATE else _UPDATE_HELP}
    if state["private"].get("watchChanged"):
        return {"status": "already_processed"}
    if options.get("endpoint_ids"):
        if set(options["endpoint_ids"]) - {e["endpoint_id"] for e in watches.options(subject)["endpoints"]
                                          if e["client_type"] == "telegram"}:
            raise PermissionError
    if key == CREATE:
        _verify_target(watches, subject, source)
        options.update(target_ref=source["target_ref"], idempotency_key=digest(["native-watch", subject, row["id"]]))
        state["private"]["watchChanged"] = True
        outcome = watches.create(subject, options)
    else:
        current = watches.get(subject, source["watch_id"])["watch"]
        if any(current[k] != source[k] for k in ("watch_id", "title", "version")):
            return {"status": "stale", "nextStep": "关注已变化，请重新查看并确认。"}
        options.update(action=args["action"], expected_version=source["version"])
        state["private"]["watchChanged"] = True
        outcome = watches.update(subject, source["watch_id"], options)
    saved = outcome["watch"]
    verified = watches.get(subject, saved["watch_id"])["watch"]
    if any(saved[k] != verified[k] for k in ("watch_id", "version", "state")):
        raise RuntimeError("watch changed during verification")
    return {"status": "succeeded", "result": dict(watch=_watch(state, verified), reused=bool(outcome.get("reused")))}


def _endpoints(service, row, state):
    """Expose opaque, turn-local choices only. Never return downstream identifiers."""
    from uuid import uuid4
    from .oa_daily_digest import check_digest_telegram_endpoint
    subject = row["subject"]
    owned = {e["endpoint_id"]: e for e in service.tasks.list_endpoints(
        user_subject=subject, active_only=True, limit=500)}
    refs = state["private"].setdefault("watchEndpoints", {})
    stamps = state["private"].setdefault("watchEndpointProofs", {})
    options = {}
    for endpoint in service.business_watch.options(subject)["endpoints"]:
        identity = endpoint["endpoint_id"]
        if identity not in owned:
            continue
        if endpoint["client_type"] == "telegram":
            try:
                with service.tasks._connect() as db:
                    db.execute("BEGIN")
                    checked = check_digest_telegram_endpoint(db, subject, identity)
            except (ValueError, PermissionError):
                continue
            if stamps.get(identity) != checked["_binding_hash"]:
                stamps[identity] = checked["_binding_hash"]
                refs[identity] = uuid4().hex
        ref = refs.setdefault(identity, uuid4().hex)
        options[ref] = dict(endpointRef=ref, channel=endpoint["client_type"],
                            host=owned[identity]["agent_host"], current=identity == row["endpoint"])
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
    state["private"].setdefault("watchInput", list(_resume(state).get("watches", {})))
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
            result = {"status": "succeeded", "result": dict(watch=_watch(state, detail["watch"]),
                      events=[_event(item) for item in detail["events"]])}
            if "preview" in args:
                result["result"]["preview"] = _preview(service, row, state, detail["watch"], args["preview"])
        else:
            result = _manage(service, row, state, key, args, source)
    except BusinessWatchError as exc:
        if exc.code == "WATCH_SESSION_UNAVAILABLE":
            return {"status": "login_required", "nextStep": "登录 OA"}
        if exc.code in ("WATCH_REFERENCE_EXPIRED", "WATCH_REFERENCE_INVALID", "BUSINESS_WATCH_VERSION_CONFLICT"):
            return {"status": "stale", "nextStep": "请重新查看流程或关注列表后再确认。"}
        if key in SINGLE_ONLY and state["private"].get("watchChanged"):
            raise
        return {"status": "unavailable"}
    _require(service, subject, credential, route)
    if before != oa.pin(service, subject, credential, route):
        raise PermissionError
    return result
