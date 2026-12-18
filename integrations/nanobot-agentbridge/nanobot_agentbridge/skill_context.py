"""Public, per-turn skill selection context for the two Python host adapters."""
import re

from agentbridge.core.skill_selection import runtime_selection


# Hosts use these cues only to fail closed if the authenticated catalog cannot
# be reached. The central response owns the actual decision and scope.
LIMIT_CUE = re.compile(
    r"^(?:请(?:你)?\s*)?(?:(?:这次|本次|本轮)\s*)?(?:(?:只(?:能|准|允许)?|仅(?:限|能|允许)?|务必只)(?:使用|调用|选用|启用|用)|"
    r"(?:用|使用|选用|启用|调用)(?=[\s\S]*?(?:没|无|未|不)[^。！？\n]{0,24}(?:停|别用其他|不要继续)))|"
    r"^(?:please\s+)?(?:only\s+use|use\s+only)\s+", re.I)
SKILL_CUE = re.compile(r"助手|助理|技能|账号|帐号|账户|名为|[“「《\x22\x60]|(?:skill|assistant)\b|[a-z0-9]+[-_.][a-z0-9]+", re.I)
UNCONFIRMED = "未能核实你点名的助手及其分配。已停止。"


COMMAND = re.compile(
    r"^(?:(?:请)?查看(?:我的)?可用助手(?:\s*第\s*[1-9][0-9]{0,4}\s*页)?[。.!?？]?$"
    r"|(?:这次|本轮|本次)?(?:不要|不)(?:使用|用)(?:任何)?(?:业务)?(?:助手|技能)(?=[,，。.!?？\s:：]|$))")
PICK = re.compile(r"^(?:请)?只使用(?:技能|助手)\s*ID\s*[:：=]", re.I)


def selection_request(message):
    if not isinstance(message, str):
        return None
    text = message.strip()
    if COMMAND.match(text) or PICK.match(text):
        return text.partition("，请求：")[0][:20000]
    if LIMIT_CUE.search(text) and SKILL_CUE.search(text):
        return text[:20000]
    return None


async def skill_context(session, host_meta=None, *, request=None, skill_run=None, prompt="",
                        available=None, tracker=None, verify=None, emit=None, calendar_pinned=False):
    current = prompt.strip()
    query = request or current[:20000]
    # A picker prefix pins the identity. The following user request supplies this turn's
    # scope only when the entire message fits the authenticated catalog contract.
    if request and PICK.match(request) and current.startswith(request + "，请求：") and len(current) <= 20000:
        query = current
    try:
        result = await session.call_tool("agentbridge_skill_catalog", {"selection_request": query} if query else {}, meta=host_meta)
        catalog = None if result.isError else result.structuredContent
    except Exception:
        catalog = None
    if not isinstance(catalog, dict) or not isinstance(catalog.get("items"), list):
        if request and skill_run is not None:
            skill_run.exclusive_stop = UNCONFIRMED
            return ""
        return "本轮未取得目录。需要使用助手时，先调用业务助手目录核实。禁止凭历史目录加载或绕过原方法。"
    decision = catalog.get("exclusive_selection")
    route = catalog.get("routing")
    if (not isinstance(route, dict) or route.get("schema") != "agentbridge.skill-routing.v1"
            or not isinstance(route.get("context"), str)):
        # A legacy central may have matched the ID without validating a newer
        # version, profile, source or per-turn opt-out.
        if request and skill_run is not None and (COMMAND.match(request) or PICK.match(request)):
            skill_run.exclusive_stop = UNCONFIRMED
            return ""
        route = None
    if request and skill_run is not None:
        if not isinstance(decision, dict) or decision.get("status") not in {"ordinary", "selected", "stop", "directory", "disabled"}:
            skill_run.exclusive_stop = UNCONFIRMED
        elif (COMMAND.match(request) or PICK.match(request)) and (
            route["kind"] != decision["status"] or decision["status"] == "ordinary"
        ):
            skill_run.exclusive_stop = UNCONFIRMED
        elif decision["status"] in {"stop", "directory"}:
            skill_run.exclusive_stop = decision.get("message") or UNCONFIRMED
        elif decision["status"] == "selected":
            pinned = [entry for entry in catalog["items"] if entry.get("id") == decision.get("id")
                      and entry.get("version") == decision.get("version")]
            if len(pinned) == 1:
                skill_run.exclusive_id = pinned[0]["id"]
                skill_run.exclusive_version = pinned[0]["version"]
                skill_run.exclusive_profile = decision.get("profile")
                skill_run.exclusive_source = decision.get("source_id")
            else:
                skill_run.exclusive_stop = UNCONFIRMED
        if skill_run.exclusive_stop:
            return ""
    authenticated_route = route is not None
    if route is None:
        route = runtime_selection(catalog, query, decision if request else {"status": "ordinary"})
    if route["kind"] in {"direct", "disabled"} and skill_run is not None:
        skill_run.without_skills = True
    precheck = route.get("pending_check")
    if precheck and route["kind"] == "ordinary" and skill_run is not None:
        if not isinstance(precheck, dict) or not any(
                row.get("id") == precheck.get("skill_id") == "oa-pending"
                and row.get("version") == precheck.get("expected_version")
                and precheck.get("profile") in ("single", "batch")
                and row.get("profiles", {}).get(precheck["profile"], {}).get("available")
                for row in catalog["items"]):
            skill_run.exclusive_stop = UNCONFIRMED
            return ""
        skill_run.exclusive_id = precheck["skill_id"]
        skill_run.exclusive_version = precheck["expected_version"]
        skill_run.exclusive_profile = precheck["profile"]
        skill_run.pending_check = True
    if not calendar_pinned and isinstance(route.get("calendar"), str):
        route = {**route, "context": route["calendar"] + "\n" + route["context"]}
    if authenticated_route and skill_run is not None and available is not None and len(current) <= 20000:
        from .skill_turn import prepare_turn
        return await prepare_turn(skill_run, catalog["items"], route, available, tracker, verify=verify, emit=emit)
    return route["context"]
