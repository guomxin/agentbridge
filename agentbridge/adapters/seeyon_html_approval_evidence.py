"""Compare an authorized HTML approval's outgoing fields in memory.

Only fixed boolean observations may leave this module. These comparisons
establish neither lock ownership nor a successful callback or approval.
"""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qs


_EMPTY_DOMAINS = {
    "trackDiv_detail", "attFileDomain", "assDocDomain", "attActionLogDomain",
    "mainbodyDataDiv_0", "secretLevelData",
}
_DOMAINS = _EMPTY_DOMAINS | {"comment_deal", "colSummaryData", "superviseDiv", "workflow_definition"}


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Ambiguous OA fields")
    return obj


def _ids(*values):
    return all(isinstance(v, str) and re.fullmatch(r"-?[0-9]{1,20}", v) for v in values)


class HtmlApprovalEvidence:
    @classmethod
    def bind(cls, page, affair, target):
        if (not target or target.get("profile") not in {"standard_collaboration", "efficiency_data"}
                or target.get("body_type") != "10" or target.get("node_policy") != "approve"
                or target.get("node_policy_name") != "审批" or target.get("affair_id") != affair
                or any(target.get(k) for k in ("template_id", "form_app_id", "form_record_id"))
                or not _ids(affair, target.get("summary_id"), target.get("process_id"))):
            return None
        query = parse_qs(page.query, keep_blank_values=True, max_num_fields=32)
        if query.get("method") != ["summary"] or query.get("affairId") != [affair]:
            return None
        return cls(affair, target["summary_id"], target["process_id"])

    def __init__(self, affair, summary, process):
        self._affair, self._summary, self._process = affair, summary, process
        self._flow_ids = None
        self._flow_count = 0

    def discard_flow(self):
        # A failed or repeated preprocessing attempt makes the association ambiguous.
        self._flow_count += 1
        self._flow_ids = None

    def rpc(self, phase, form, query):
        if phase not in {"affair_lock_check", "affair_lock_renewal", "deal_page_leave",
                         "workflow_preprocessing", "workflow_before_event"}:
            return None
        if phase == "workflow_preprocessing":
            self._flow_count += 1
        if "arguments" in query or len(form.get("arguments", [])) != 1:
            return None
        args = json.loads(form["arguments"][0], object_pairs_hook=_unique)
        if not isinstance(args, list):
            return None
        if phase == "affair_lock_check":
            if len(args) == 3 and args[0] == self._affair:
                return {"empty_form_flag": args[1] is None, "approve_policy": args[2] == "approve"}
            return None
        if phase == "workflow_before_event":
            return self._before_event(args)
        if phase in {"affair_lock_renewal", "deal_page_leave"}:
            if len(args) != 1 or not isinstance(args[0], dict):
                return None
            param = args[0]
            if phase == "affair_lock_renewal":
                if (param.get("affairId") != self._affair or param.get("summaryId") != self._summary
                        or param.get("processId") != self._process or param.get("loginPlatform") != "pc"):
                    return None
                return {"simple_html_lock": "formMasterId" not in param}
            view = param.get("ViewRecord")
            if not isinstance(view, dict) or view.get("affairId") != self._affair:
                return None
            if "DelLock" in param:
                lock = param["DelLock"]
                if (not isinstance(lock, dict) or lock.get("summaryId") != self._summary
                        or lock.get("processId") != self._process or lock.get("bodyType") != "10"):
                    return None
            return {"unlock_requested": "DelLock" in param}
        if len(args) != 2 or not all(isinstance(x, dict) for x in args):
            return None
        flow, choices = args
        if flow.get("processId") != self._process or flow.get("appName") != "collaboration":
            return None
        ids = (flow.get("caseId"), flow.get("currentActivityId"), flow.get("currentWorkitemId"))
        identified = _ids(*ids) and flow.get("workitemId") == ids[-1]
        if identified and self._flow_count == 1:
            self._flow_ids = ids
        return {"node_identified": identified, "no_popup_requested": choices.get("pop") is False}

    def _before_event(self, args):
        if len(args) != 2 or not isinstance(args[1], dict):
            return None
        event, obj = args
        activity = obj.get("currentActivityId")
        # OA spells its summary reference "bussinessId" in this callback.
        if (event not in ("BeforeProcessFinished", "BeforeFinishWorkitem") or obj.get("event") != event
                or obj.get("appName") != "collaboration" or obj.get("bussinessId") != self._summary
                or obj.get("affairId") != self._affair or obj.get("processId") != self._process
                or not _ids(activity)):
            return None
        result = {"before_process_finished": event == "BeforeProcessFinished"}
        if self._flow_count == 1 and self._flow_ids:
            result["same_activity"] = activity == self._flow_ids[1]
        return result

    def finish(self, request, url):
        # The caller already checked the response origin, path, method and affair.
        if request.url != url:
            return None
        media = [v.split(";", 1)[0].strip().lower() for k, v in request.headers.items()
                 if k.lower() == "content-type"]
        if media != ["application/x-www-form-urlencoded"]:
            return None
        body = request.post_data
        if not isinstance(body, str) or len(body) > 65536:
            return None
        form = parse_qs(body, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=8)
        if set(form) != {"_json_params", "CSRFTOKEN"} or any(len(v) != 1 for v in form.values()):
            return None
        data = json.loads(form["_json_params"][0], object_pairs_hook=_unique)
        comment, summary, flow = data["comment_deal"], data["colSummaryData"], data["workflow_definition"]
        if (comment.get("affairId") != self._affair
                or comment.get("moduleId") != self._summary or summary.get("summaryId") != self._summary
                or summary.get("processId") != self._process or flow.get("processId") != self._process
                or summary.get("bodyType") != "10"):
            return None
        result = {
            "expected_domains": set(data) == _DOMAINS,
            "empty_auxiliary_domains": all(data.get(k) == [] for k in _EMPTY_DOMAINS),
            "agree_pair": (comment.get("extAtt1"), comment.get("extAtt4"))
                          == ("collaboration.dealAttitude.agree", "agree"),
            "node_condition_present": bool(flow.get("workflow_node_condition_input")),
        }
        for field, name in (("workflow_last_input", "workflow_last"),
                            ("workflow_thisNodelast_input", "current_node_last")):
            value = flow.get(field)
            if value in ("true", "false"):
                result[name] = value == "true"
        if self._flow_count == 1 and self._flow_ids:
            result["same_workflow_node"] = self._flow_ids == (
                flow.get("caseId"), flow.get("currentNodeId"), flow.get("subObjectId"))
        return result
