"""Synthetic HTML-only collaboration contract. No live origins, sessions or transport.

The three populated summary domains use field names observed on completed HTML
items. The comment controls use the readable pending form as a hypothesis.
No sample values or OA program code are retained. This fixture is deliberately
limited to a read-only body, plain text, no attachments and no user choice.
"""
from html import escape
import json
from urllib.parse import urlencode

AFFAIR = "-9111111111111111111"
SUMMARY = "9111111111111111112"
PROCESS = "9111111111111111113"
OPINION = "同意，已核对 A+B & C=1"
PROFILES = ("standard_collaboration", "efficiency_data")
# Control names in DOM order. The native form serializer prefers id over name.
FIELDS = {
    "comment_deal": (
        "postInfo id draftCommentId pid clevel path moduleType moduleId extAtt1 extAtt4 ctype content hidden "
        "showToId affairId relateInfo pushMessage pushMessageToMembers atAllMembers praiseInput richContent"
    ).split(),
    "colSummaryData": (
        "contentstr summaryId isDeleteSupervisior processId subject createDate canDeleteORarchive "
        "cancelOpinionPolicy disAgreeOpinionPolicy bodyType modifyFlag isLoadNewFile attModifyFlag "
        "flowPermAccountId templateColSubject templateWorkflowId _viewState"
    ).split(),
    "trackDiv_detail": [],
    "superviseDiv": (
        "detailId supervisorIds supervisorNames awakeDate title unCancelledVisor role templateDateTerminal "
        "superviseType moduleId description isModifySupervise hasLoad"
    ).split(),
    "workflow_definition": (
        "process_desc_by process_xml readyObjectJSON process_info process_info_selectvalue process_subsetting "
        "moduleType workflow_newflow_input process_rulecontent workflow_node_peoples_input "
        "workflow_node_condition_input processId caseId subObjectId currentNodeId process_message_data "
        "processChangeMessage process_event process_properties toReGo dynamicFormMasterIds workflow_last_input "
        "workflow_thisNodelast_input workflow_data_flag newGenerateNodeId newGenerateOtherNodeIds"
    ).split(),
    "attFileDomain": [], "assDocDomain": [], "attActionLogDomain": [], "mainbodyDataDiv_0": [], "secretLevelData": [],
}


def controls(title):
    result = {domain: dict.fromkeys(keys, "") if keys else [] for domain, keys in FIELDS.items()}
    result["comment_deal"].update(moduleType="1", moduleId=SUMMARY, affairId=AFFAIR, ctype="0", praiseInput="0")
    result["colSummaryData"].update(summaryId=SUMMARY, processId=PROCESS, subject=title, bodyType="10",
                                    flowPermAccountId="112", modifyFlag="0", _viewState="0")
    result["workflow_definition"].update(processId=PROCESS, currentNodeId="108", caseId="107",
                                        subObjectId="110", moduleType="1")
    return result


def html_form(title):
    pieces = ['<div id="layout">']
    for name, obj in controls(title).items():
        if name in {"trackDiv_detail", "mainbodyDataDiv_0"}:
            continue
        pieces.append(f'<div id="{name}">')
        for key, value in dict(obj).items():
            pieces.append(f'<input type="hidden" id="{key}" value="{escape(value)}">')
        pieces.append('</div>')
    pieces.append('<textarea id="content_deal_comment"></textarea><div id="content_deal_attach"></div>'
                  '<input type="radio" name="attitude" code="agree" value="fixture-agree" checked></div>')
    return "".join(pieces)


def workflow_arguments(data):
    flow, summary = data["workflow_definition"], data["colSummaryData"]
    return [{
        "appName": "collaboration", "processXml": flow["process_xml"], "processId": flow["processId"],
        "caseId": flow["caseId"], "currentActivityId": flow["currentNodeId"],
        "currentWorkitemId": flow["subObjectId"], "currentUserId": "111",
        "currentAccountId": summary["flowPermAccountId"], "formData": "", "mastrid": "", "debugMode": False,
        "processTemplateId": "", "currentWorkItemIsInSpecial": False, "matchRequestToken": "fixture-match",
        "useNowexpirationTime": "true", "NPS": "default", "canBugReport": True, "workitemId": flow["subObjectId"],
        "newGenerateNodeId": flow["newGenerateNodeId"], "isValidate": "true", "postInfo": data["comment_deal"]["postInfo"],
    }, {"allNotSelectNodes": [], "allSelectNodes": [], "allSelectInformNodes": [], "pop": False,
        "token": "", "last": "false", "alreadyChecked": "false"}]


def decision():
    return {"token": "WORKFLOW", "canSubmit": "true", "pop": False, "last": "false",
            "currentNodeLast": "true", "toReGo": "false", "circleNodes": [], "humenNodeMatchAlertMsg": "{}",
            "allSelectNodes": ["201"], "allNotSelectNodes": ["202"], "allDeleteInfoNodeSet": []}


def process_end_arguments(data, opinion):
    """Non-template HTML branch only. The event precedes final radio serialization."""
    flow, comment = data["workflow_definition"], data["comment_deal"]
    event = "BeforeProcessFinished"
    return [event, {
        "event": event, "formData": "", "mastrid": "", "processTemplateId": flow["processId"],
        "processId": flow["processId"], "currentActivityId": flow["currentNodeId"],
        "bussinessId": comment["moduleId"], "affairId": comment["affairId"], "appName": "collaboration",
        "formAppId": "", "formViewOperation": "", "matchRequestToken": "fixture-match",
        "processXml": flow["process_xml"], "currentNodeLast": flow["workflow_thisNodelast_input"],
        "selectTargetNodeId": "", "submitStyleAfterStepBack": "",
        "businessData": {"attribute": comment["extAtt1"] or "common.agree.label", "commentContent": opinion},
    }]


def finish_data(data, answer, opinion, attitude, *, on_process_end=None):
    """Apply the simple branch of the native workflow and plain comment callbacks."""
    if (not isinstance(answer, dict) or answer.get("token") != "WORKFLOW" or answer.get("canSubmit") != "true"
            or answer.get("pop") is not False or answer.get("circleNodes") != []
            or answer.get("humenNodeMatchAlertMsg") != "{}" or answer.get("last") not in ("false", "true")
            or answer.get("currentNodeLast") != "true" or answer.get("toReGo") != "false"
            or answer.get("allDeleteInfoNodeSet") != [] or answer.keys() != decision().keys()):
        raise ValueError("unconfirmed workflow branch")
    selected, skipped = answer["allSelectNodes"], answer["allNotSelectNodes"]
    last = answer["last"] == "true"
    if (not isinstance(selected, list) or not isinstance(skipped, list)
            or (not selected and (skipped or not last)) or (last and on_process_end is None)):
        raise ValueError("unconfirmed selection")
    ids = selected + skipped
    if (any(not isinstance(key, str) or not key.isascii() or not key.isdecimal() for key in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("ambiguous selection")
    condition = [{"nodeId": key, "isDelete": "false" if key in selected else "true"}
                 for key in selected + skipped]
    match = {"matchRequestToken": "fixture-match"}
    if condition:
        match["condition"] = condition
    data["workflow_definition"].update(
        workflow_node_condition_input=json.dumps(match, separators=(",", ":")),
        workflow_last_input=answer["last"], workflow_thisNodelast_input=answer["currentNodeLast"],
        toReGo=answer["toReGo"],
    )
    if last and on_process_end(process_end_arguments(data, opinion)) is not True:
        raise ValueError("process end event not confirmed")
    data["comment_deal"].update(content=opinion, richContent=opinion, extAtt1=attitude, extAtt4="agree",
                                hidden="false", relateInfo="[]", pushMessageToMembers="[]")
    return data


def envelope(data):
    return urlencode({"CSRFTOKEN": "fixture", "_json_params": json.dumps(data, ensure_ascii=False, separators=(",", ":"))})


def finish_code(reply, expected_url):
    """Only the two exact synthetic replies have a known meaning in this fixture."""
    if reply.get("status") != 200 or reply.get("url") != expected_url:
        return None
    try:
        # Preserve duplicates that the transport's decoded dict would discard.
        fields = json.loads(reply.get("text"), object_pairs_hook=tuple)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(fields, tuple) or len(fields) != 1:
        return None
    key, code = fields[0]
    if key == "code" and type(code) is int and code in (0, 1):
        return code
    return None
