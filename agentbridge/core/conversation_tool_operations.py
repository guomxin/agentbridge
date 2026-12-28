"""Owner-only operation receipts. Never load result, error or interaction payloads."""
from datetime import date, datetime, timezone
import json
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

from . import conversation_tasks as tasks
from .conversation_controls import enabled
from .conversation_tasks import _authorize
from .store_transactions import store_transaction
from .conversation_tool_catalog import _tool, digest

GET = "agentbridge_operation_get"
LIST = "agentbridge_operation_list"
INTERACTION = "agentbridge_interaction_get"
CANCEL = "agentbridge_task_cancel"
_REF = {"type": "string", "pattern": "^[0-9a-f]{32}$"}
_SYSTEMS = ("oa", "taihua", "smartlight", "yuque")
_SCOPES = tuple(name + ":read" for name in _SYSTEMS) + ("oa:read:addressbook",)
_DATES = ("start_date", "end_date_exclusive")
_ID = {"type": "string", "minLength": 1, "maxLength": 128}
_DATE = {"type": "string", "format": "date"}
_TOOLS = (
    _tool(GET, "按本人提供或本轮列表返回的 operation_id 查询操作状态。状态未知不可重做。",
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
        fields = dict(taskRef=_REF)
        hint = "查看本会话最近 20 个交互状态，或传 taskRef 复核一项。"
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


def pin(service, subject, credential, route):
    grants = service.user_grants.get(subject) or {}
    return digest([subject, grants.get("revision"), list(_scopes(service, subject, credential))])


def validate(key, args):
    if key in (INTERACTION, CANCEL):
        if key == INTERACTION and not args:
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


def _rows(service, subject, credential, args, after):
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
        for row in db.execute(query, params):
            item = dict(row)
            capability = item["capability_name"]
            try:
                spec = service.registry.get(capability)
                if spec.system not in _SYSTEMS or args.get("system", spec.system) != spec.system:
                    continue
                required = "oa:read:addressbook" if capability.startswith("oa.addressbook.") else spec.system + ":read"
                if required not in scopes:
                    continue
                service.user_grants.require_capability(subject, capability, json.loads(item.pop("input_summary_json")))
            except (KeyError, PermissionError, ValueError):
                continue
            yield item


def _page(private, args):
    scope = digest({k: v for k, v in args.items() if k != "cursor"})
    if "cursor" not in args:
        return scope, None
    page = private.get("pages", {}).get(args["cursor"])
    if not page or page["scope"] != scope:
        raise ValueError
    return scope, page["after"]


def _known(private, prompt, oid):
    return oid in private.get("seen", {}) or oid in prompt


def preflight_group(state, calls):
    private = state["private"].get("operations", {})
    listing = any(c["key"] == LIST for c in calls)
    for call in calls:
        args = call["args"]
        if call["key"] == LIST:
            _page(private, args)
        elif call["key"] == GET and listing and not _known(private, state["view"]["prompt"], args["operation_id"]):
            # A sibling list call cannot establish a new reference for this group.
            raise ValueError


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
    with store_transaction(service.tasks) as db:
        query = """SELECT b.task_id,a.turn,o.ticket,b.log_date FROM conversation_business_tasks b JOIN agent_tasks t USING(task_id)
            LEFT JOIN conversation_actions a ON a.task_id=b.task_id AND a.kind='card'
            LEFT JOIN conversation_turns o ON o.id=a.turn
            WHERE b.subject=? AND b.conversation=? AND b.epoch=? AND (? IS NULL OR b.task_id=?)
            AND b.kind IN ('controlled','single','batch','fill')
            ORDER BY t.created_at DESC,b.task_id LIMIT 20"""
        for task_id, turn, ticket, day in db.execute(query, (row["subject"], row["conversation"], row["epoch"], tid, tid)):
            try:
                task = tasks.describe(db, service, row, task_id=task_id)
            except (KeyError, PermissionError):
                continue
            # Match card order in the original manifest, including canceled siblings.
            if turn and task_id not in positions:
                cards = (a for a in conversation_actions.rows(db, turn) if a["kind"] == "card")
                for index, card in enumerate(cards, 1):
                    positions[card["task_id"]] = dict(originTicket=ticket, displayPosition=index, revision=card["revision"])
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
                summary = (f"确认取消第 {ticket} 轮第 {origin['displayPosition']} 张核对卡？" if origin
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
                                        args["opinion"], state["private"]["adoption"])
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
        return _change(service, host, credential, row, state, args, check_current)
    if key in (INTERACTION, CANCEL):
        return _interactions(service, row, state, key, args)
    private = state["private"].setdefault("operations", {"seen": {}, "pages": {}})
    if key == GET:
        oid = args["operation_id"]
        if not _known(private, state["view"]["prompt"], oid):
            return {"status": "not_found"}
        item = next(_rows(service, subject, credential, args, None), None)
        if not item:
            return {"status": "not_found"}
        return {"status": "succeeded", "result": {"operation": item}}
    scope, after = _page(private, args)
    items = []
    cursor = None
    for item in _rows(service, subject, credential, args, after):
        if len(items) == args.get("limit", 20):
            cursor = uuid4().hex
            last = items[-1]
            private["pages"][cursor] = dict(scope=scope, after=[last["created_at"], last["operation_id"]])
            break
        private["seen"][item["operation_id"]] = True
        items.append(item)
    return {"status": "succeeded", "result": dict(items=items, next_cursor=cursor, count=len(items))}
