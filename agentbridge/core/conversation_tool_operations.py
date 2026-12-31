"""Owner-only operation receipts. Never expose raw result, error or interaction payloads."""
from datetime import date, datetime, timezone
import json
import sqlite3
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

from . import conversation_tasks as tasks
from . import conversation_operation_receipt as receipts
from .conversation_controls import enabled
from .conversation_tasks import _authorize
from .store_transactions import store_transaction
from .conversation_tool_catalog import _tool, digest

GET = "agentbridge_operation_get"
LIST = "agentbridge_operation_list"
INTERACTION = "agentbridge_interaction_get"
CANCEL = "agentbridge_task_cancel"
_INTERACTION_PAGE = 20
_REF = {"type": "string", "pattern": "^[0-9a-f]{32}$"}
_SYSTEMS = ("oa", "taihua", "smartlight", "yuque")
_SCOPES = tuple(name + ":read" for name in _SYSTEMS) + ("oa:read:addressbook",)
_DATES = ("start_date", "end_date_exclusive")
_ID = {"type": "string", "minLength": 1, "maxLength": 128}
_DATE = {"type": "string", "format": "date"}
_TOOLS = (
    _tool(GET, "按 operation_id 核对本人操作的脱敏结果、失败阶段和原任务。仅 verified 代表写入已核验。"
          "未知不可重做，核对卡不代表提交。请用会话轮次和卡片位置定位，不展示内部编号。",
          ["operation_id"], operation_id=_ID),
    _tool(LIST, "分页查看本人可核验的操作，按系统和北京时间筛选，结束日不含。续页保留条件。只给状态，不代表业务已核验。",
          limit={"type": "integer", "minimum": 1, "maximum": 100}, cursor=_ID,
          system={"type": "string", "enum": list(_SYSTEMS)}, start_date=_DATE, end_date_exclusive=_DATE),
)


def _scopes(service, subject, credential):
    _authorize(service, subject, credential, set())
    for scope in _SCOPES:
        try:
            _authorize(service, subject, credential, {scope})
        except (KeyError, PermissionError):
            continue
        yield scope


def definitions(service, subject, credential, route):
    if not route.get("operations") or not (scopes := set(_scopes(service, subject, credential))):
        return []
    tools = list(_TOOLS)
    if route.get("autonomy") and route.get("trustedCards") and enabled("presentation-use"):
        fields = dict(taskRef=_REF, offset=dict(type="integer", minimum=0))
        hint = "分页查看本会话交互状态，续页传 offset=nextOffset，或仅传 taskRef 复核一项。"
        if enabled("task-actions"):
            grants = service.user_grants.get(subject) or {}
            if route.get("oa") and "oa:read" in scopes and "oa.workflow.read" in grants.get("permissions", ()):
                fields.update(action=dict(type="string", enum=["adoptOpinion"]),
                              opinion=dict(type="string", minLength=1, maxLength=1000))
                hint += "带 taskRef 可提议变更，由本人另行确认，不提交。adoptOpinion 用 opinion 回填原卡意见。"
                if route.get("taihua"):
                    from . import conversation_tool_prepare as prepare
                    try:
                        prepare.check(service, subject, credential, prepare.LOG)
                    except (KeyError, PermissionError):
                        pass
                    else:
                        fields["action"]["enum"].append("refreshLog")
                        fields["hours"] = dict(type="number", minimum=0.5, maximum=16, multipleOf=0.5)
                        hint += "refreshLog 恢复过期日志卡，带 hours 则修改有效原卡工时。"
            tools.append(_tool(CANCEL, "请本人确认取消指定未提交卡，调用本身不会取消。",
                               ["taskRef"], taskRef=_REF))
        tools.append(_tool(INTERACTION, hint, **fields))
    return tools


def audience(service, subject, credential):
    grants = service.user_grants.get(subject) or {}
    scopes = list(_scopes(service, subject, credential))
    return digest([subject, grants.get("revision"), scopes]), (subject, scopes)


def pin(service, subject, credential, route):
    return audience(service, subject, credential)[0]


def validate(key, args):
    if key in (INTERACTION, CANCEL):
        if key == INTERACTION and set(args) <= {"offset"}:
            if type(args.get("offset", 0)) is not int or args.get("offset", 0) < 0:
                raise ValueError
            return
        ref = args.get("taskRef")
        if not isinstance(ref, str) or len(ref) != 32 or any(c not in "0123456789abcdef" for c in ref):
            raise ValueError
        if key == INTERACTION and args.get("action") == "refreshLog":
            h = args.get("hours", 1)
            if (set(args) - {"taskRef", "action", "hours"} or type(h) not in (int, float)
                    or not 0.5 <= h <= 16 or h * 2 != int(h * 2)):
                raise ValueError
        elif key == INTERACTION and args.get("action") == "adoptOpinion":
            text = args.get("opinion")
            if (set(args) != {"taskRef", "action", "opinion"} or not isinstance(text, str)
                    or not text.strip() or len(text) > 1000 or "\0" in text):
                raise ValueError
        elif set(args) != {"taskRef"}:
            raise ValueError
    elif key == GET:
        if set(args) != {"operation_id"}:
            raise ValueError
    elif key == LIST:
        if set(args) - {"system", "limit", "cursor", *_DATES}:
            raise ValueError
        if "system" in args and args["system"] not in _SYSTEMS:
            raise ValueError
        if type(args.get("limit", 20)) is not int or not 1 <= args.get("limit", 20) <= 100:
            raise ValueError
        for name in _DATES:
            if name in args and (not isinstance(args[name], str) or date.fromisoformat(args[name]).isoformat() != args[name]):
                raise ValueError
        if all(k in args for k in _DATES) and args[_DATES[0]] >= args[_DATES[1]]:
            raise ValueError
    else:
        raise ValueError
    for name in ("operation_id", "cursor"):
        if name in args and (not isinstance(args[name], str) or not 1 <= len(args[name].strip()) <= 128):
            raise ValueError


def _scope(capability, system):
    return "oa:read:addressbook" if capability.startswith("oa.addressbook.") else system + ":read"


def _rows(service, subject, credential, args, after, *, detail_for=None):
    scopes = set(_scopes(service, subject, credential))
    where, params = ["user_subject=?"], [subject]
    for key, op in zip(_DATES, (">=", "<"), strict=True):
        if key in args:
            bound = datetime.fromisoformat(args[key]).replace(tzinfo=ZoneInfo("Asia/Shanghai"))
            params.append(bound.astimezone(timezone.utc).isoformat())
            where.append("created_at " + op + " ?")
    if after:
        where.append("(created_at, operation_id) < (?, ?)")
        params.extend(after)
    if "operation_id" in args:
        where.append("operation_id=?")
        params.append(args["operation_id"])
    query = """SELECT operation_id, capability_name, input_summary_json, status, created_at, updated_at,
               finished_at FROM operations WHERE """ + " AND ".join(where) + " ORDER BY created_at DESC, operation_id DESC"
    with service.operations._connect() as db:
        if detail_for is not None:
            db.execute("BEGIN")
        for row in db.execute(query, params):
            item = dict(row)
            capability = item["capability_name"]
            try:
                spec = service.registry.get(capability)
                if spec.system not in _SYSTEMS or args.get("system", spec.system) != spec.system:
                    continue
                if _scope(capability, spec.system) not in scopes:
                    continue
                summary = item.pop("input_summary_json")
                service.user_grants.require_capability(subject, capability, json.loads(summary))
                stamp = digest(summary)
                if detail_for is not None:
                    projection = receipts.detail(db, service, detail_for, item["operation_id"], set())
                    stamp = [stamp, digest(projection)]
                    item.update(projection)
            except (KeyError, PermissionError, ValueError, TypeError):
                continue
            yield item, stamp


def history_source(state, key, args, result):
    if key == INTERACTION and "action" not in args:
        refs = state["private"]["taskRefs"]
        return [refs[i["taskRef"]][:2] for i in result["items"]]
    if key not in (GET, LIST):
        raise PermissionError
    items = result["items"] if key == LIST else [result["operation"]]
    stamps = state["private"]["operations"].pop("summaries")
    return [[i["operation_id"], i["capability_name"], i["created_at"], stamp]
            for i, stamp in zip(items, stamps, strict=True)]


def _oa_text_binding(db, service, task, grant):
    """Validate the principal and permissions bound to a sealed task. Confer no authority."""
    from . import actionable_results as actions, conversation_pending as pending
    from . import conversation_task_import as imported, conversation_tool_store as store
    from .business_content_identity import principal_binding
    from .conversations import digest as task_digest
    from .conversation_history_catalog import capability
    from .conversation_tool_revalidation import continuous

    owner, tid = task["subject"], task["task_id"]
    revision, stamp = grant
    controlled = task["kind"] == "controlled"
    if controlled:
        imported._check_grants(db, service, task)
        binding = None
    else:
        source = pending.task_source(db, owner, tid)
        tasks._require(source and source["profile"] == task["kind"] and pending._check_source(service, db, source))
        _, command = actions._load_command(db, owner, tid, source["command"])
        binding = tasks._binding(service, db, owner, tid, task["kind"])
        tasks._require(binding and binding["binding_id"] == task["binding"]
                       and binding["snapshot"]["content_hash"] == task["content_hash"])
        # Validate the exact items in addition to the manifest's any-of profile.
        # Keep the original proof format for answers issued before this check.
        permissions = {"oa.workflow.read"}
        for item in command["selectedItems"]:
            for name in ("prepare_capability", "commit_capability"):
                capability(service, owner, item["display_summary"][name], {}, permissions)
        tasks._require(continuous(db, owner, service.user_grants.get(owner), revision, stamp, permissions))
    original = []

    def matches(sid, state, expected, principal, generation):
        if state != "active":
            return False
        session = dict(system_id="oa", expected_principal_ref=expected, downstream_principal_ref=principal,
                       session_id=sid, authority_generation=generation)
        if controlled:
            identity_hash = task_digest(owner, tid, principal_binding(session), sid, generation, revision)
            if identity_hash != task["content_hash"]:
                return False
        else:
            identity = actions._oa_identity(session)
            if identity != command["oaIdentity"] or actions._hash([identity, revision]) != source["authority"]:
                return False
        original.extend([sid, generation])
        return True

    tasks._require(store._session_history_matches(service, owner, "oa", matches))
    return binding, original


def renewed_review(db, service, task, *, status_only=False):
    """Revalidate an input or its decided status. Neither check confers execution authority."""
    from .conversation_history_catalog import capability
    from .conversation_tool_revalidation import continuous
    from .write_catalog import _TRUSTED_WRITE_DEFINITIONS

    owner, tid = task["subject"], task["task_id"]
    controlled = task["kind"] == "controlled" and task["request_hash"].startswith("oa.")
    tasks._require(controlled or task["kind"] in ("single", "batch"))
    if status_only:
        tasks._require(db.execute("""SELECT 1 FROM business_draft_decisions
            WHERE task_id=? AND user_subject=? AND json_extract(binding_json,'$.oaReview') IS NOT NULL""",
            (tid, owner)).fetchone())
    else:
        tasks._require(task["status"] == "waiting_user" and db.execute("""SELECT 1
            FROM conversation_actions a JOIN interactions i ON i.interaction_id=a.interaction_id
            JOIN conversation_turns o ON o.id=a.turn AND o.subject=i.user_subject AND o.state='answered'
            WHERE a.task_id=? AND i.user_subject=? AND o.conversation=? AND o.epoch=?
              AND a.kind='card' AND a.state='waiting' AND a.expires>? AND i.interaction_id=?
              AND i.interaction_type='business_input' AND julianday(i.expires_at)>julianday('now')""",
            (tid, owner, task["conversation"], task["epoch"], time.time(), task["current_interaction_id"])).fetchone())
    original = db.execute("""SELECT g.revision,g.after_json FROM agent_tasks t
        JOIN user_business_grant_events g ON g.user_subject=t.user_subject AND g.created_at<=t.created_at
        WHERE t.task_id=? AND t.user_subject=? ORDER BY g.revision DESC LIMIT 1""", (tid, owner)).fetchone()
    session = service.sessions.find(user_subject=owner, system_id="oa")
    tasks._require(original and session and session["state"] == "active")
    revision, permissions = original[0], digest(json.loads(original[1]))
    # The original revision must also match the immutable command / task hash.
    binding, identity = _oa_text_binding(db, service, task, (revision, permissions))
    if controlled:
        required = set()
        name = task["request_hash"]
        capability(service, owner, name, {}, required)
        if name == "oa.workflow.pending.batch.prepare":
            for (summary,) in db.execute("""SELECT i.display_summary_json FROM task_batch_items i
                    JOIN task_batches b USING(batch_id) WHERE b.parent_task_id=? AND b.user_subject=?""",
                    (tid, owner)):
                for field in ("prepare_capability", "commit_capability"):
                    capability(service, owner, json.loads(summary)[field], {}, required)
        else:
            capability(service, owner, _TRUSTED_WRITE_DEFINITIONS[name]["commit_capability"], {}, required)
        tasks._require(continuous(db, owner, service.user_grants.get(owner), revision, permissions, required))
    return binding, identity


def _task_authority(db, service, row, tid, version, required, text_grant):
    from .conversation_context import _task_version
    from .conversation_history_catalog import capability
    from .write_catalog import _TRUSTED_WRITE_DEFINITIONS

    owner = row["subject"]
    task = db.execute(tasks._JOIN + " WHERE b.task_id=? AND b.subject=? AND b.conversation=? AND b.epoch=?",
                      (tid, owner, row["conversation"], row["epoch"])).fetchone()
    tasks._require(task)
    controlled_oa = task["kind"] == "controlled" and task["request_hash"].startswith("oa.")
    original = None
    if text_grant is not None and (controlled_oa or task["kind"] in ("single", "batch")):
        try:
            binding, original = _oa_text_binding(db, service, task, text_grant)
        except PermissionError:
            binding, original = renewed_review(db, service, task)
    else:
        tasks._require(digest(_task_version(db, tid)) == version)
        try:
            binding = tasks._check(db, service, task)
        except PermissionError:
            binding, original = renewed_review(db, service, task)
    if task["kind"] == "controlled":
        prepare = task["request_hash"]
        capability(service, owner, prepare, {}, required)
        if prepare == "oa.workflow.pending.batch.prepare":
            for (summary,) in db.execute("""SELECT i.display_summary_json FROM task_batch_items i JOIN task_batches b
                    USING(batch_id) WHERE b.parent_task_id=? AND b.user_subject=?""", (tid, owner)):
                for field in ("prepare_capability", "commit_capability"):
                    capability(service, owner, json.loads(summary)[field], {}, required)
        else:
            capability(service, owner, _TRUSTED_WRITE_DEFINITIONS[prepare]["commit_capability"], {}, required)
        if original:
            return [task["content_hash"], *original]
        session = service.sessions.find(user_subject=owner, system_id=prepare.partition(".")[0])
        return [task["content_hash"], session["session_id"], session["authority_generation"]]
    tasks._require(binding and task["kind"] in ("single", "batch", "fill"))
    policy = binding["snapshot"]["manifest"]["profiles"][binding["profile"]]
    required.update(policy.get("all", []))
    if options := policy.get("any"):
        required.add("any:" + "|".join(sorted(options)))
    return [binding["binding_id"], task["content_hash"], task["request_hash"]]


def history_authority(db, service, row, token, key, source, required, *, text_grant=None):
    from .conversation_history_catalog import capability

    owner = row["subject"]
    scopes = set(_scopes(service, owner, token))
    tasks._require(scopes)
    if key == INTERACTION:
        tasks._require(enabled("presentation-use"))
        return [_task_authority(db, service, row, tid, version, required, text_grant) for tid, version in source]
    tasks._require(key == LIST or key == GET and len(source) == 1)
    evidence = []
    for oid, name, created, stamp in source:
        item = db.execute("""SELECT input_summary_json,capability_version FROM operations
            WHERE operation_id=? AND user_subject=? AND capability_name=? AND created_at=?""",
                          (oid, owner, name, created)).fetchone()
        system = service.registry.get(name).system
        scope = _scope(name, system)
        tasks._require(item and system in _SYSTEMS and scope in scopes)
        capability(service, owner, name, json.loads(item[0]), required)
        if key == GET and isinstance(stamp, list):
            projection = receipts.detail(db, service, row, oid, required)
            tasks._require([digest(item[0]), digest(projection)] == stamp)
        else:
            tasks._require(digest(item[0]) == stamp)
        evidence.append([scope, item[1]])
    return evidence


def _page(private, args):
    scope = digest({k: v for k, v in args.items() if k != "cursor"})
    if "cursor" not in args:
        return scope, None
    page = private.get("pages", {}).get(args["cursor"])
    if not page or page["scope"] != scope:
        raise ValueError
    return scope, page["after"]


def preflight_group(state, calls):
    private = state["private"].get("operations", {})
    for call in calls:
        if call["key"] == LIST:
            _page(private, call["args"])


def _interactions(service, row, state, key, args):
    """Opaque references bind one task version, never a turn's first matching card."""
    from . import conversation_actions, conversation_tool_store
    from .conversation_context import _task_version

    refs = state["private"].setdefault("taskRefs", {})
    ref = args.get("taskRef")
    selected = refs.get(ref)
    if ref and not selected:
        return {"status": "not_found"}
    tid = selected and selected[0]
    items, positions = [], {}
    skip = args.get("offset", 0)
    with store_transaction(service.tasks) as db:
        query = """SELECT b.task_id,a.turn,o.ticket,b.log_date FROM conversation_business_tasks b JOIN agent_tasks t USING(task_id)
            LEFT JOIN conversation_actions a ON a.task_id=b.task_id AND a.kind='card'
            LEFT JOIN conversation_turns o ON o.id=a.turn
            WHERE b.subject=? AND b.conversation=? AND b.epoch=? AND (? IS NULL OR b.task_id=?)
            AND b.kind IN ('controlled','single','batch','fill')
            ORDER BY t.created_at DESC,b.task_id"""
        for task_id, turn, ticket, day in db.execute(query, (row["subject"], row["conversation"], row["epoch"], tid, tid)):
            try:
                task = tasks.describe(db, service, row, task_id=task_id, review=key == INTERACTION)
            except (KeyError, PermissionError):
                continue
            if skip:
                skip -= 1
                continue
            if len(items) == _INTERACTION_PAGE:
                return dict(status="succeeded", result=dict(items=items, nextOffset=args.get("offset", 0) + len(items)))
            # Match card order in the original manifest, including canceled siblings.
            if turn and task_id not in positions:
                number = receipts.turn_number(db, dict(row, ticket=ticket))
                cards = (a for a in conversation_actions.rows(db, turn) if a["kind"] == "card")
                for index, card in enumerate(cards, 1):
                    positions[card["task_id"]] = dict(originTicket=number, displayPosition=index, revision=card["revision"])
            origin = positions.get(task_id, {})
            current = _task_version(db, task_id)
            public = dict(title=task["title"], status=task["status"], kind=task["kind"], **origin)
            if task["kind"] == "fill":
                public.update(logDate=day, canModify=bool(task.get("canModify")), canRestore=bool(task.get("canRestore")))
            stamp = [task_id, digest(current), public]
            if selected and stamp != selected:
                return {"status": "stale"}
            if key == CANCEL:
                if not enabled("task-actions") or not task.get("canCancel") or not current[0] or task["card"]["action"] != "open":
                    return {"status": "unavailable"}
                deadline, = db.execute("""SELECT expires_at FROM interactions WHERE interaction_id=?
                    AND user_subject=?""", (current[0], row["subject"])).fetchone()
                deadline = datetime.fromisoformat(deadline).timestamp()
                now = time.time()
                summary = (f"确认取消第 {origin['originTicket']} 轮第 {origin['displayPosition']} 张核对卡？" if origin
                           else "确认取消这张未提交的核对卡？")
                sealed = conversation_tool_store.seal(service, "action/" + state["actionId"], dict(summary=summary))
                if deadline <= now or not db.execute("""UPDATE conversation_actions SET state='waiting',
                        task_id=?,interaction_id=?,sealed=?,expires=?,updated=? WHERE turn=? AND action_id=?
                        AND kind='cancellation' AND state='reserved'""",
                        (task_id, current[0], sealed, min(deadline, now + 900), now, row["id"], state["actionId"])).rowcount:
                    raise PermissionError
                return dict(status="confirmation_required", executed=False, nextStep="请本人在原会话工作台确认取消。")
            handle = next((k for k, v in refs.items() if stamp == v), None) or uuid4().hex
            refs[handle] = stamp
            items.append(dict(taskRef=handle, canCancel=bool(task.get("canCancel")), **public))
    if selected and not items:
        return {"status": "not_found"}
    return dict(status="succeeded", result=dict(items=items))


def summary(state, args):
    selected = state["private"].get("taskRefs", {}).get(args["taskRef"])
    limits = state.get("limits", {})
    fields = state["index"][INTERACTION]["parameters"]["properties"]
    if (not selected or not enabled("task-actions") or state.get("analysisTools")
            or args["action"] not in fields.get("action", {}).get("enum", ())
            or any(limits.get(k) for k in ("noHistory", "noFetch", "previewOnly"))):
        raise ValueError
    info = selected[2]
    if args["action"] == "refreshLog":
        # A replacement can notify the original task's Telegram endpoint.
        if limits.get("noSend") or info["kind"] != "fill" or not info["canModify" if "hours" in args else "canRestore"]:
            raise ValueError
        effect = "改原卡工时" if "hours" in args else "恢复原卡，原卡人工修改不自动带入"
    else:
        effect = "回填意见到原卡草稿"
    return {**info, **{k: v for k, v in args.items() if k != "taskRef"}, "后果": effect + "，不提交"}


def check_selection(db, service, row, state, args):
    """Check the same private task revision before consumption and again at the swap."""
    from .conversation_context import _task_version
    from . import conversation_resume, conversation_lifecycle, conversation_worklog

    summary(state, args)
    tid, stamp, _ = state["private"]["taskRefs"][args["taskRef"]]
    task = db.execute(tasks._JOIN + " WHERE b.task_id=? AND b.subject=? AND b.conversation=? AND b.epoch=?",
                      (tid, row["subject"], row["conversation"], row["epoch"])).fetchone()
    tasks._require(task and stamp == digest(_task_version(db, tid)))
    if args["action"] == "refreshLog":
        restore = "hours" not in args
        tasks._require(task["kind"] == "fill")
        conversation_resume._validate(db, service, None, task, allow_expired=restore)
        card = conversation_lifecycle._card(db, task)
        tasks._require(card and card[1] == restore and (restore or not card[0]["edited"]))
        conversation_worklog.check_refresh(db, task)
    return task


def verify_refresh(db, service, action_id, task_id, hours):
    from . import conversation_actions

    row, state, _, key, args = conversation_actions._check(db, service, action_id)
    tasks._require(key == INTERACTION and args["action"] == "refreshLog" and args.get("hours") == hours)
    tasks._require(check_selection(db, service, row, state, args)["task_id"] == task_id)


def _change(service, host, credential, row, state, args, check_current):
    from . import conversation_lifecycle, conversation_opinions, conversation_tools, conversation_worklog
    from .conversation_tool_proposal import _claim

    if not state.get("confirmed") or not state.get("actionId") or not check_current:
        raise PermissionError
    with store_transaction(service.tasks) as db:
        check_current(db)
        task = check_selection(db, service, row, state, args)
        if args["action"] == "adoptOpinion":
            conversation_opinions.adopt(db, service, row, credential, task["task_id"],
                                        args["opinion"], state["private"]["adoption"], action_id=state["actionId"])
            return dict(status="succeeded", result=dict(updated=True, submitted=False))
        entry = _claim(db, row)
    group = conversation_tools.Claim(row["id"], state["view"]["step"], [], row["snapshot"])
    claim = conversation_tools.NativeEffect(entry.row, service, host, credential, group,
                                            entry.message, entry.run, state["actionId"])
    try:
        result = conversation_lifecycle.handle(service, row["subject"], credential, claim, task,
            "修改" if "hours" in args else "恢复", check_current, hours=args.get("hours"))
    except conversation_worklog.WorkLogRequestError as exc:
        return dict(status="conflict", code=exc.reason)
    except PermissionError:
        # A changed lease or source rejects the atomic swap. No submission is attempted.
        return dict(status="stale")
    if not result or result["reason"] not in ("hours_changed", "card_restored"):
        return dict(status="stale", code=result and result["reason"])
    return dict(status="succeeded", result=dict(updated=True, submitted=False))


def execute(service, host, credential, row, state, key, args, call_id, *, check_current=None):
    validate(key, args)
    subject = row["subject"]
    service.user_grants.require_tool(subject, key, args)
    if key == INTERACTION and "action" in args:
        if args.get("action") == "adoptOpinion":
            from .conversation_opinions import _UNAVAILABLE
            try:
                return _change(service, host, credential, row, state, args, check_current)
            except (*_UNAVAILABLE, sqlite3.IntegrityError):
                # The local editor transaction was rolled back. No OA call was made.
                return dict(status="stale", message="意见未更新，未提交 OA。请在原卡核对当前草稿。",
                            result=dict(updated=False, submitted=False))
        return _change(service, host, credential, row, state, args, check_current)
    if key in (INTERACTION, CANCEL):
        return _interactions(service, row, state, key, args)
    private = state["private"].setdefault("operations", {"pages": {}})
    stamps = []
    if state.get("route", {}).get("autonomy"):
        private["summaries"] = stamps
    if key == GET:
        item, stamp = next(_rows(service, subject, credential, args, None, detail_for=row), (None, None))
        if not item:
            return {"status": "not_found"}
        stamps.append(stamp)
        return {"status": "succeeded", "result": {"operation": item}}
    scope, after = _page(private, args)
    items = []
    cursor = None
    for item, stamp in _rows(service, subject, credential, args, after):
        if len(items) == args.get("limit", 20):
            cursor = uuid4().hex
            last = items[-1]
            private["pages"][cursor] = dict(scope=scope, after=[last["created_at"], last["operation_id"]])
            break
        items.append(item)
        stamps.append(stamp)
    return {"status": "succeeded", "result": dict(items=items, next_cursor=cursor, count=len(items))}
