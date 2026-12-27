"""Owner-only operation receipts. Never load result, error or interaction payloads."""
from datetime import date, datetime, timezone
import json
from uuid import uuid4
from zoneinfo import ZoneInfo

from .conversation_tasks import _authorize
from .conversation_tool_catalog import _tool, digest

GET = "agentbridge_operation_get"
LIST = "agentbridge_operation_list"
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
    if not route.get("operations") or not any(_scopes(service, subject, credential)):
        return []
    return list(_TOOLS)


def pin(service, subject, credential, route):
    grants = service.user_grants.get(subject) or {}
    return digest([subject, grants.get("revision"), list(_scopes(service, subject, credential))])


def validate(key, args):
    if key == GET:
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
        elif listing and not _known(private, state["view"]["prompt"], args["operation_id"]):
            # A sibling list call cannot establish a new reference for this group.
            raise ValueError


def execute(service, host, credential, row, state, key, args, call_id):
    validate(key, args)
    subject = row["subject"]
    service.user_grants.require_tool(subject, key, args)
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
