"""OpenClaw personal review, capture settings and feedback. No access grants or publishing."""
import re
from copy import deepcopy

from .conversation_tool_catalog import extended_authoring, unquoted
from . import conversation_tool_skill_choices as choices
from .chat_mirror import public_mirror_text
from .conversation_tasks import _authorize
from .conversation_tool_catalog import _tool
from .store_transactions import store_transaction
from .user_grants import UserGrantConflict

_PREFIX = "agentbridge_skill_authoring_"
REQUESTS, WITHDRAW, RECIPIENTS, PREFERENCES_GET, PREFERENCES_SET, SCOPES_GET, SCOPES_SET, FEEDBACK, METRICS = KEYS = tuple(
    _PREFIX + name for name in ("requests", "withdraw", "recipients", "preferences_get", "preferences_set",
                                "scopes_get", "scopes_set", "feedback", "metrics"))
SINGLE_ONLY = {WITHDRAW, PREFERENCES_SET, SCOPES_SET, FEEDBACK}
_ID = dict(type="string", minLength=1, maxLength=128)
_REV = dict(type="integer", minimum=0)
_SET = dict(enabled={"type": "boolean"}, expected_revision=_REV)
_RATING = {"useful": "有用", "incorrect": "不正确", "not_applicable": "不适用"}
TOOLS = {t["name"]: t for t in (
    _tool(REQUESTS, "查看本人助手送审申请、送审修订和状态。不展示他人或评审材料。"),
    _tool(WITHDRAW, "仅按本人明确提供的申请编号撤回待审批助手申请。先查 requests 核对送审修订。",
          ["request_id", "expected_revision"], request_id=_ID, expected_revision=dict(_REV, minimum=1)),
    _tool(RECIPIENTS, "应本人要求查看助手可共享对象的显示名。不会分配或共享。"),
    _tool(PREFERENCES_GET, "查看本人助手自动沉淀总开关及修订。"),
    _tool(PREFERENCES_SET, "本人明确要求时修改助手自动沉淀总开关。先读取原修订，不改变工作台范围。",
          list(_SET), **_SET),
    _tool(SCOPES_GET, "查看本人工作台助手自动沉淀范围、修订和总开关。"),
    _tool(SCOPES_SET, "本人明确要求时修改本人工作台范围的助手自动沉淀开关。先读范围修订，不改变总开关。",
          list(_SET), **_SET),
    _tool(FEEDBACK, "记录本人对当前目录助手和模式的明确评价。逐字引用本人备注，不接收私有任务绑定。",
          ["skill_id", "version", "profile", "rating"], skill_id=_ID, profile=_ID, version=_ID,
          rating=dict(type="string", enum=list(_RATING)), comment=dict(type="string", minLength=1, maxLength=1000)),
    _tool(METRICS, "仅查本人助手使用、作业和反馈汇总。反馈不代表独立评测通过。"),
)}


LEGACY_FEEDBACK = TOOLS[FEEDBACK]
TOOLS[FEEDBACK] = deepcopy(LEGACY_FEEDBACK)
TOOLS[FEEDBACK]["parameters"]["properties"].update(sampleRef=choices.REF, taskRef=choices.REF)
TOOLS[FEEDBACK]["description"] = ("记录本人对助手模式的明确评价。对历史试用或任务，分别传 get 的 sampleRef 或 list 的 taskRef。"
                                  "版本须与该来源相同。需本人明确给出试用编号或任务短码。备注逐字引用。")


def validate(key, args):
    if key not in KEYS:
        raise PermissionError
    schema = TOOLS[key]["parameters"]
    if (not isinstance(args, dict) or set(args) - schema["properties"].keys()
            or not set(schema["required"]).issubset(args)):
        raise ValueError
    if "taskRef" in args and "sampleRef" in args:
        raise ValueError
    for field, value in args.items():
        rule = schema["properties"][field]
        if rule["type"] == "boolean":
            if type(value) is not bool:
                raise ValueError
        elif rule["type"] == "integer":
            if type(value) is not int or value < rule["minimum"]:
                raise ValueError
        elif (not isinstance(value, str) or len(value) > rule.get("maxLength", 128)
              or public_mirror_text(value) != value or "enum" in rule and value not in rule["enum"]):
            raise ValueError


def _scope(db, owner):
    account = db.execute("SELECT account_id FROM workspace_accounts WHERE user_subject=? AND state='active'",
                         (owner,)).fetchone()
    if not account:
        raise PermissionError
    scope = "workspace:" + account[0]
    setting = db.execute("SELECT enabled FROM skill_auto_scopes WHERE owner_subject=? AND scope=?",
                         (owner, scope)).fetchone()
    # The original scope table has no revision column. Each change, including
    # via Workspace, writes one event in the same transaction as the flag.
    revision, = db.execute("""SELECT count(*) FROM skill_authoring_events
        WHERE owner_subject=? AND kind='scope.changed' AND object_id=?""", (owner, scope)).fetchone()
    return scope, {"scope": "workspace", "revision": revision, "enabled": bool(setting and setting[0])}


def _settings(service, owner, key, args):
    if key in (PREFERENCES_GET, PREFERENCES_SET):
        data = {} if key == PREFERENCES_GET else {
            "value": {"auto_draft": args["enabled"]}, "expected_revision": args["expected_revision"]}
        return service.skill_authoring.dispatch(owner, "preferences", data)
    # The public scopes command accepts any free-form scope without a CAS.
    # Keep its existing table and event contract under one guarded transaction.
    with store_transaction(service.skills) as db:
        scope, current = _scope(db, owner)
        if key == SCOPES_SET:
            if args["expected_revision"] != current["revision"]:
                raise UserGrantConflict("工作台范围设置已更新")
            db.execute("""INSERT INTO skill_auto_scopes(owner_subject,scope,enabled) VALUES(?,?,?)
                ON CONFLICT(owner_subject,scope) DO UPDATE SET enabled=excluded.enabled""",
                (owner, scope, int(args["enabled"])))
            service.skill_authoring._event(db, owner, "scope.changed", scope, {"enabled": args["enabled"]})
            _, current = _scope(db, owner)
        current["effective"] = service.skill_authoring.workbench._auto_allowed(db, owner, scope)
        return current


def _intent(prompt, key, args, source=""):
    start = r"(?:请|帮我|为我|现在|\s)*"
    if key == WITHDRAW:
        command = r"撤回(?:我的)?(?:业务)?助手(?:送审|审核|发布)申请(?:编号)?[\s:：]*" + re.escape(args["request_id"])
    elif key in (PREFERENCES_SET, SCOPES_SET):
        switch = "(?:开启|打开|启用)" if args["enabled"] else "(?:关闭|停用|禁用)"
        target = (r"(?:业务)?助手自动(?:沉淀|提炼)总开关" if key == PREFERENCES_SET
                  else r"(?:工作台(?:业务)?助手自动(?:沉淀|提炼)(?:范围|开关)?|助手自动沉淀的工作台范围)")
        command = switch + r"(?:我的)?" + target
    else:
        identifier, profile = re.escape(args["skill_id"]), re.escape(args["profile"])
        command = (r"(?:提交|记录)?(?:业务)?助手(?:反馈|评价)[\s:：]*" + identifier
                   + r"[\s/]+(?:模式)?\s*" + profile + r"[\s,，:：]+" + _RATING[args["rating"]])
        if source:
            target = re.escape(source[:2]) + r"(?:编号)?[：:\s]*" + re.escape(source[2:])
            command += r"[,，\s]+" + target
        if "comment" in args:
            command += r"[，,]备注[：:]" + re.escape(args["comment"])
    return bool(re.fullmatch(start + command + r"[。！!\s]*", prompt))


def preflight(service, subject, credential, row, state, key, args):
    validate(key, args)
    route, private = state["route"], state["private"]
    if (not subject or subject != row["subject"] or route.get("authoring") is not True
            or not extended_authoring(route, state["binding"])
            or route.get("channel") != row["channel"]):
        raise PermissionError
    _authorize(service, subject, credential, set())
    prompt = state["view"]["prompt"]
    if (key == RECIPIENTS and not re.search(r"助手.{0,8}(?:共享对象|接收人|共享用户)", unquoted(prompt))
            and not (route.get("autonomy") and re.search("送审.*共享给|送审.*分享给", unquoted(prompt)))):
        raise PermissionError
    if key not in SINGLE_ONLY:
        return
    source = choices.feedback(service, row, state, args)[1] if key == FEEDBACK else ""
    if (route.get("authoringManage") is not True or private.get("draftCommand")
            or not _intent(prompt, key, args, source)):
        raise PermissionError
    if key == WITHDRAW:
        if private.get("pendingReviews", {}).get(args["request_id"]) != args["expected_revision"]:
            raise ValueError
    elif key in (PREFERENCES_SET, SCOPES_SET):
        prior = private.get(PREFERENCES_GET if key == PREFERENCES_SET else SCOPES_GET)
        if prior != args["expected_revision"]:
            raise ValueError
    elif not source:
        item = service.skills.available_item(subject, args["skill_id"], args["profile"])
        if item["manifest"]["version"] != args["version"]:
            raise ValueError


def _read(service, owner, key, private):
    authoring = service.skill_authoring
    if key in (PREFERENCES_GET, SCOPES_GET):
        current = _settings(service, owner, key, {})
        private[key] = current["revision"]
        return current
    if key == REQUESTS:
        items = authoring.dispatch(owner, "requests", {})["items"]
        private["pendingReviews"] = {v["request_id"]: v["draft_revision"] for v in items if v["state"] == "submitted"}
        return {"items": [{k: v[k] for k in ("request_id", "draft_id", "draft_revision", "state", "created_at")}
                          | {"name": public_mirror_text(v["name"])} for v in items]}
    if key == RECIPIENTS:
        directory = authoring.dispatch(owner, "recipients", {})["items"]
        return {"items": [{"name": label} for item in directory if (label := public_mirror_text(item["name"]))],
                "submissionAudience": "self_only"}
    metrics = authoring.dispatch(owner, "metrics", {})
    return {"usage": {k: metrics["usage"][k] for k in ("loads", "truncated", "presented", "tasks")},
            "jobs": metrics["jobs"], "verification": metrics["verification"],
            "feedback": {r: sum(x["count"] for x in metrics["feedback"] if x["rating"] == r) for r in _RATING}}


def execute(service, host, credential, row, state, key, args, call_id, *, check_current):
    owner = row["subject"]
    preflight(service, owner, credential, row, state, key, args)
    if not extended_authoring(state["route"], host):
        raise PermissionError
    try:
        if key not in SINGLE_ONLY:
            if key == RECIPIENTS and state["route"].get("autonomy") and state["route"].get("authoringManage"):
                result = choices.recipients(service, owner, state)
            else:
                result = _read(service, owner, key, state["private"])
        else:
            check_current()
            if key == WITHDRAW:
                reviews = service.skill_authoring.dispatch(owner, "requests", {})["items"]
                if not any(item["request_id"] == args["request_id"] and item["state"] == "submitted"
                           and item["draft_revision"] == args["expected_revision"] for item in reviews):
                    return {"status": "conflict"}
                result = service.skill_authoring.dispatch(owner, "withdraw", {"request_id": args["request_id"]})
            elif key == FEEDBACK:
                data, _ = choices.feedback(service, row, state, args)
                recorded = service.skill_authoring.dispatch(owner, "feedback", data)
                result = {k: recorded[k] for k in ("status", "feedback_id", "profile", "version")}
            else:
                result = _settings(service, owner, key, args)
        return {"status": "succeeded", "result": result}
    except UserGrantConflict:
        return {"status": "conflict"}
