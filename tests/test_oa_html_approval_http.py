"""Two HTML approvals, from preparation to readback with no Page or browser.

This is a protocol experiment, never an adapter registration. The fake origin,
simulated application hooks and synthetic controls cannot prove live permission,
server-side locking or equivalence of the real trusted review.
"""
from hashlib import sha256
from html import escape
from io import BytesIO
import json
from unittest.mock import Mock
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import pytest

from agentbridge.adapters import seeyon_pending_actions as pending
from agentbridge.adapters.seeyon_central import _pending_action_source
from agentbridge.adapters.seeyon_home import _parse_html, parse_oa_detail
from agentbridge.adapters.seeyon_opinions_http import _read_summary_opinions
from agentbridge.adapters.seeyon_pending_verification import verify_pending_action
from agentbridge.adapters.seeyon_portal_http import read_pending_http
from agentbridge.adapters.seeyon_read_transport import read_html
from agentbridge.browser.central import CentralBrowserPageWorker, CentralBrowserWorker
from agentbridge.browser.read_budget import check_read_deadline
from tests.support.oa_html_approval import (
    AFFAIR, FIELDS, OPINION, PROCESS, PROFILES, SUMMARY, controls, decision, envelope,
    finish_code, finish_data, html_form, workflow_arguments,
)
from tests.test_oa_collaboration_http_simulation import BASE, FINISH, Collaboration, authorize_case
from tests.test_seeyon_opinions_http import comments, row
from tests.test_seeyon_portal_http import projection

SHELL = BASE + "collaboration/collaboration.do?method=summary&openFrom=listPending&affairId=" + AFFAIR + "&showTab=true"
BODY = BASE + "content/content.do?method=index&moduleId=" + SUMMARY + "&affairId=" + AFFAIR
LOCK = "checkAffairValidAndIsLock"
RENEW = "activeLockTime"
FLOW = "transBeforeInvokeWorkFlow"
EVENT = "executeBeforeEvent"
RELEASE = "releaseWorkflow"
ROLLBACK = "releaseWorkflowWithFrom"
LEAVE = "onDealPageLeave"
# Digests of synthetic bodies passed to the isolated native XHR send function.
# The two page-exit payloads differ in whether the client requests a release.
NATIVE_RPC = {
    LOCK: "d0b441a9bf2b09a745f618742da4f49c5b0d51f4212427b793613011b9c50791",
    RENEW: "ea5dd69a8261d8b769a27dc04cd80e6f502a79fb420c4815354e63a347746281",
    FLOW: "d8fab7f2035098d07d9187e9795a278b7d50a6ec73e0709b2c6bf70244b6d774",
    EVENT: "ec0de97a0cc0820b953f526698b31717a56b1af1944f61f17cd9caab8b0dabce",
    RELEASE: "e83962057e3be9ff42790ad34645ac3a97bfca0f8df175594c071b06853a43d8",
    ROLLBACK: "98532eb8686a15f30cef1059a5a6a807eb86333dd1d780484427994386be1d97",
    LEAVE: "1086ff2ead02bb1255abbca3648cea4f68408f79ebc7e7e98501adb2cd5e261b",
    "leave_unlock": "cc8e738c4668d0e1c73258fa884262909c655f0db531a4d9c04e6004cbebd78c",
}
MISMATCH = pending.PendingActionContractMismatch
RADIO_CHANGES = {
    "radio_after_authorization": ("fixture-agree", "collaboration.dealAttitude.agree"),
    "radio_changed": ("fixture-agree", "collaboration.dealAttitude.agree"),
    "radio_disabled": (" checked", " checked disabled"),
    "radio_unchecked": (" checked", ""),
    "radio_duplicate": (" checked>", ' checked><input type="radio" name="attitude" checked>'),
    "radio_empty": ("fixture-agree", ""),
    "radio_wrong_code": ('code="agree"', 'code="disagree"'),
    "radio_wrong_type": ('type="radio"', 'type="hidden"'),
}
FLOW_CHANGES = {
    "deny": {"canSubmit": "false"}, "confirm": {"submitConfirmMsg": "需确认"},
    "select": {"pop": True}, "cycle": {"circleNodes": ["301"]},
    "last": {"last": "true"}, "malformed": {"token": ""},
    "invalid": {"invalidateActivityMap": {"201": "无效"}}, "ambiguous": {"allSelectNodes": ["202"]},
    "return_path": {"toReGo": "true"}, "return_bool": {"toReGo": False},
    "node_last_bool": {"currentNodeLast": True}, "invalid_selection": {"allSelectNodes": [{"id": "201"}]},
    "skipped_only": {"allSelectNodes": []}, "last_bool": {"last": True},
}
# Synthetic responses only. A missing result must not imply approval.
END_EVENTS = {
    "end": {"weakBlock": False, "alertMessage": ""},
    "end_no_next": {"weakBlock": False, "alertMessage": ""},
    "end_stop": {"weakBlock": False, "alertMessage": "stop"},
    "end_confirm": {"weakBlock": True, "alertMessage": "confirm"},
    "end_unclear": {}, "end_lost": None,
}
UNCERTAIN_FINISH = {
    "unavailable": (503, {"code": 1}), "redirect": (302, {"code": 0}),
    "login": (200, "<html>login</html>"), "empty": (200, ""), "bad_json": (200, '{"code":'),
    "duplicate_code": (200, '{"code":0,"code":1}'), "extra_field": (200, {"code": 1, "error": "other"}),
    "false_code": (200, {"code": False}), "true_code": (200, {"code": True}),
    "float_code": (200, {"code": 0.0}), "string_code": (200, {"code": "1"}),
    "unknown_code": (200, {"code": 2}),
}


def response(url, value, status=200):
    raw = value if isinstance(value, str) else json.dumps(value)
    reply = BytesIO(raw.encode())
    reply.status, reply.headers, reply.geturl = status, {}, lambda: url
    return reply


class HtmlSite(Collaboration):
    """A closed in-memory OA model. No URLs or payloads from the real account."""

    def __init__(self, path, profile, *, event_enabled=False):
        super().__init__(path, profile)
        self.event_enabled = event_enabled
        self.done["subject"] = "合成普通协同" if profile == "standard_collaboration" else "合成效能数据"
        self.wire = {}

    def respond(self, req, *, timeout):
        url, method = req.full_url, req.get_method()
        assert BASE == "http://127.0.0.1:1/seeyon/" and url.startswith(BASE)
        query = parse_qs(urlsplit(url).query)
        title = self.done["subject"]
        if query.get("managerMethod") == ["doProjection"]:
            self.calls.append("pending")
            data = projection(0 if self.case["processed"] else 1)
            if data["Data"]["rows"]:
                data["Data"]["rows"][0]["cells"][0].update(
                    id=AFFAIR, linkURL=SHELL, cellContent=title, bodyType="10", className="AlreadyReadByCurrentUser")
            return response(url, data)
        if method == "GET" and url == SHELL:
            self.calls.append("summary")
            node = "inform" if self.fault == "node" else "approve"
            html = (html_form(title) + f'<iframe id="zwIframe" src="{escape(BODY)}"></iframe>'
                    f'<script>var nodePolicy = "{node}"; var replyCounts = "1";'
                    """var jsonArrBase = '[{"id":"ContinueSubmit"}]';</script>""")
            if self.event_enabled:
                html = html.replace("fixture-agree", "collaboration.dealAttitude.agree")
                if self.fault != "event_changed" or self.calls.count("summary") != 2:
                    html += '<script>var hasWorkflowEvent = "true";</script>'
            if self.fault in RADIO_CHANGES and (
                    self.fault == "radio_after_authorization" or self.calls.count("summary") == 2):
                html = html.replace(*RADIO_CHANGES[self.fault])
            return response(url, html)
        if method == "GET" and url == BODY:
            self.calls.append("body")
            name = "变更" if self.fault == "body" and self.calls.count("body") == 2 else "合成接收人"
            return response(url, f"<table><tr><td>接收人</td><td>{name}</td></tr></table>")
        if method == "POST" and url == BASE + "rest/collPC/findSummaryComments":
            self.calls.append("comments")
            params = json.loads(req.data)
            assert params["affairId"] == AFFAIR and params["moduleId"] == SUMMARY
            name = "乙" if self.fault == "comments" and self.calls.count("comments") == 2 else "甲"
            return response(url, comments(row(moduleId=int(SUMMARY), createName=name)))
        if method == "POST" and url == FINISH:
            self.wire["form"] = sha256(req.data).hexdigest()
            self.calls.append("finish")
            self.at_finish.append(self.authorization_state())
            form = parse_qs(req.data.decode(), strict_parsing=True)
            assert set(form) == {"CSRFTOKEN", "_json_params"} and form["CSRFTOKEN"] == ["fixture"]
            data = json.loads(form["_json_params"][0])
            assert set(data) == set(FIELDS) and sum(map(len, data.values())) == 77
            assert data["comment_deal"]["content"] == data["comment_deal"]["richContent"] == OPINION
            assert data["comment_deal"]["extAtt4"] == "agree" and data["comment_deal"]["moduleId"] == SUMMARY
            assert data["colSummaryData"]["processId"] == data["workflow_definition"]["processId"] == PROCESS
            assert data["workflow_definition"]["workflow_thisNodelast_input"] == "true"
            assert data["workflow_definition"]["workflow_last_input"] == ("true" if self.fault in END_EVENTS else "false")
            condition = json.loads(data["workflow_definition"]["workflow_node_condition_input"])
            if self.fault == "end_no_next":
                assert condition == {"matchRequestToken": "fixture-match"}
            else:
                assert condition["condition"] == [{"nodeId": "201", "isDelete": "false"},
                                                  {"nodeId": "202", "isDelete": "true"}]
            if self.fault == "reject":
                return response(url, {"code": 1})
            self.case["processed"] = self.fault != "not_done"
            if self.fault == "lost":
                raise ConnectionResetError("synthetic finish response lost")
            if self.fault in UNCERTAIN_FINISH:
                status, reply = UNCERTAIN_FINISH[self.fault]
                return response(url, reply, status)
            return response(url, {"code": 0})
        if method == "POST" and query.get("method") == ["ajaxAction"]:
            fields = parse_qs(req.data.decode(), strict_parsing=True)
            op, = fields["managerMethod"]
            if op == "getDoneList":
                return super().respond(req, timeout=timeout)
            self.calls.append(op)
            self.signals.append(self.authorization_state())
            assert query["managerName"] == ["colManager" if op in (LOCK, RENEW, LEAVE) else "WFAjax"]
            args = json.loads(fields["arguments"][0])
            key = "leave_unlock" if op == LEAVE and "DelLock" in args[0] else op
            assert sha256(req.data).hexdigest() == NATIVE_RPC[key]
            if op == RENEW:
                assert "formMasterId" not in args[0] and args[0]["loginPlatform"] == "pc"
                if self.fault == "renew_lost":
                    raise ConnectionResetError("synthetic renewal response lost")
                return response(url, {"renewed": True})
            if op == LOCK:
                assert args == [AFFAIR, None, "approve"]
                if self.fault == "lock_lost":
                    raise ConnectionResetError("synthetic lock response lost")
                if self.fault == "numeric_lock":
                    return response(url, {"code": 1})
                return response(url, {} if self.fault == "invalid_lock" else {"code": "1" if self.fault == "lock" else "0"})
            if op == FLOW:
                self.wire["workflow"] = sha256(fields["arguments"][0].encode()).hexdigest()
                assert args == workflow_arguments(controls(title))
                if self.fault in END_EVENTS:
                    answer = {**decision(), "last": "true"}
                    if self.fault == "end_no_next":
                        answer.update(allSelectNodes=[], allNotSelectNodes=[])
                    return response(url, answer)
                if self.fault == "release_lost":
                    return response(url, {**decision(), "canSubmit": "false"})
                return response(url, {**decision(), **FLOW_CHANGES.get(self.fault, {})})
            if op == EVENT:
                assert self.event_enabled and self.fault in END_EVENTS
                assert args[0] == args[1]["event"] == "BeforeProcessFinished"
                assert args[1]["bussinessId"] == SUMMARY and args[1]["affairId"] == AFFAIR
                assert args[1]["processTemplateId"] == args[1]["processId"] == PROCESS
                # Separate native function output, recorded with synthetic values only.
                assert sha256(fields["arguments"][0].encode()).hexdigest() == (
                    "29344304eaa9b065a8a1dde6c3cd8514075f4b41db7a5b0e62cd05dd384eb762"
                )
                if self.fault == "end_lost":
                    raise ConnectionResetError("synthetic event response lost")
                return response(url, END_EVENTS[self.fault])
            if op in (RELEASE, ROLLBACK):
                assert args == [PROCESS, "111", 14]
                if self.fault in ("release_lost", "rollback_lost"):
                    raise ConnectionResetError("synthetic release response lost")
            else:
                assert op == LEAVE and args[0]["ViewRecord"]["affairId"] == AFFAIR
                assert ("DelLock" in args[0]) == ("finish" not in self.calls or self.fault == "reject")
            return response(url, {})
        return super().respond(req, timeout=timeout)


class HtmlExperiment:
    """Only installed by this test, with all external connections forbidden."""

    def __init__(self, fault):
        self.fault = fault

    def resolve(self, adapter, worker, affair_id, profile_key, *, frozen_target=None, revalidate=False):
        assert worker.request_only and adapter.base_url == BASE and profile_key in PROFILES and affair_id == AFFAIR
        profile = pending._profile(profile_key)
        items = read_pending_http(worker, base_url=BASE, verification=True)
        source = _pending_action_source(items, affair_id, None)
        pending._check_pending_identity(source, profile_key, frozen_target)
        if not source.get("_read_confirmed") or source["href"] != SHELL:
            raise MISMATCH("not a known read-only fixture")
        shell = read_html(worker, SHELL)
        nodes = list(_parse_html(shell).descendants())
        frames = [n.attr("src") for n in nodes if n.attr("id") == "zwIframe"]
        if frames != [BODY] or 'var nodePolicy = "approve";' not in shell:
            raise MISMATCH("unknown node or frame")
        body = read_html(worker, BODY)
        opinions = _read_summary_opinions(worker, BASE, source, shell, "10")
        # Only the controlled fixture's single, simple, visible comment is in scope.
        if len(opinions) != 1:
            raise MISMATCH("unconfirmed opinion projection")
        note = '<div class="opinion">' + escape(opinions[0]["text"]) + "</div>"
        detail = parse_oa_detail(shell + body + note, base_url=SHELL)
        pending._check_pending_materials(profile_key, profile, source, detail)
        data = {name: [] for name in FIELDS}
        for group in nodes:
            key = group.attr("id")
            if key not in FIELDS:
                continue
            inputs = [n for n in group.descendants() if n.tag == "input"]
            if [n.attr("id") for n in inputs] != FIELDS[key]:
                raise MISMATCH("unexpected controls")
            data[key] = {n.attr("id"): n.attr("value") for n in inputs} or []
        if data != controls(source["title"]):
            raise MISMATCH("unmodelled form state")
        self.data = data
        radios = [n for n in nodes if n.attr("name") == "attitude"]
        if len(radios) != 1:
            raise MISMATCH("ambiguous approval control")
        radio = radios[0]
        if (radio.tag != "input" or radio.attr("type") != "radio"
                or "checked" not in radio.attrs or "disabled" in radio.attrs
                or radio.attr("code") != profile["attitude_code"]
                or radio.attr("value") not in {"fixture-agree", "collaboration.dealAttitude.agree"}):
            raise MISMATCH("unconfirmed approval control")
        summary = data["colSummaryData"]
        signals = dict(affair_matches=data["comment_deal"]["affairId"] == AFFAIR,
                       comment_present=any(n.attr("id") == "content_deal_comment" for n in nodes),
                       submit_present=True, page_path=urlsplit(SHELL).path,
                       node_policy="approve", node_policy_name="审批", attitude_codes=[radio.attr("code")],
                       business_snapshot={"attitude_code": radio.attr("code"), "attitude_value": radio.attr("value"),
                                          "event_enabled": 'var hasWorkflowEvent = "true";' in shell},
                       identity=dict(summary_id=summary["summaryId"], process_id=summary["processId"],
                                     body_type=summary["bodyType"], template_id="", form_app_id="", form_record_id=""))
        pending._validate_target_signals(profile_key, profile, detail, signals, None)
        return profile, source, detail, signals

    def execute(self, adapter, worker, *, target, opinion, attitude_code, action_kind, enter_commit_boundary,
                outcome_error, revalidate_target, **kwargs):
        assert worker.request_only and adapter.base_url == BASE and action_kind == "approval" and attitude_code == "agree"
        assert target["affair_id"] == AFFAIR and target["summary_id"] == SUMMARY and target["process_id"] == PROCESS
        headers = {"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"}

        def rpc(op, args):
            manager = "colManager" if op in (LOCK, RENEW, LEAVE) else "WFAjax"
            url = BASE + "ajax.do?method=ajaxAction&managerName=" + manager
            payload = urlencode({"managerMethod": op, "arguments": json.dumps(
                args, ensure_ascii=False, separators=(",", ":"))}, quote_via=quote, safe="!*'()")
            result = worker.request("POST", url, headers={**headers, "RequestType": "AJAX"}, body=payload)
            assert result["status"] == 200 and result["url"] == url
            return result["json"]

        def leave(unlock):
            view = {}
            if unlock:
                view["DelLock"] = dict(summaryId=SUMMARY, bodyType="10", processId=PROCESS, fromRecordId="", formAppId="")
            view["ViewRecord"] = dict(affairId=AFFAIR, accountId="112", firstViewTime=0, signleViewPeriod=0)
            rpc(LEAVE, [view])

        def process_end(args):
            answer = rpc(EVENT, args)
            if (not isinstance(answer, dict) or set(answer) != {"weakBlock", "alertMessage"}
                    or type(answer["weakBlock"]) is not bool or not isinstance(answer["alertMessage"], str)):
                raise outcome_error("Unconfirmed process end event")
            if answer["weakBlock"] or answer["alertMessage"]:
                # Model the user declining an extra prompt. Never auto-confirm.
                rpc(ROLLBACK, [PROCESS, "111", 14])
                leave(True)
                raise outcome_error("Process end requires review")
            return True

        with CentralBrowserPageWorker(worker, None) as reader:
            enter_commit_boundary.before_pending_revalidation()
            revalidate_target()
            check_read_deadline()
            enter_commit_boundary()
            try:
                if self.fault in ("renew", "renew_lost"):
                    # One simulated timer tick. This fixture assumes no server TTL or lock ownership.
                    if rpc(RENEW, [dict(processId=PROCESS, loginPlatform="pc", affairId=AFFAIR,
                                        summaryId=SUMMARY)]) != {"renewed": True}:
                        raise outcome_error("Renewal unknown")
                lock = rpc(LOCK, [AFFAIR, None, "approve"])
                if lock != {"code": "0"}:
                    if lock == {"code": "1"}:
                        rpc(ROLLBACK, [PROCESS, "111", 14])
                        leave(True)
                    raise outcome_error("Lock not confirmed")
                answer = rpc(FLOW, workflow_arguments(self.data))
                try:
                    frozen = target["business_snapshot"]
                    data = finish_data(self.data, answer, opinion, frozen["attitude_value"],
                                       on_process_end=process_end if frozen["event_enabled"] else None)
                except ValueError as exc:
                    if isinstance(answer, dict) and (
                            answer.get("canSubmit") == "false" or answer.get("invalidateActivityMap")):
                        rpc(RELEASE, [PROCESS, "111", 14])
                    leave(True)
                    raise outcome_error("Workflow not confirmed") from exc
                if self.fault in ("callback", "rollback_lost"):
                    rpc(ROLLBACK, [PROCESS, "111", 14])
                    leave(True)
                    raise outcome_error("Simulated application veto")
                result = worker.request("POST", FINISH, headers=headers, body=envelope(data))
                code = finish_code(result, FINISH)
                if code is None:
                    # The effect may already exist. Neither replay the write
                    # nor infer that this attempt owns a lock it may release.
                    raise outcome_error("Uncertain finish response")
                if code == 1:
                    rpc(ROLLBACK, [PROCESS, "111", 14])
                    leave(True)
                    raise outcome_error("Synthetic finish explicitly rejected")
                leave(False)
                with adapter.capability_scope(reader):
                    proof = verify_pending_action(adapter, reader, target)
                if not proof["confirmed"]:
                    raise outcome_error("Independent verification failed")
                return {"verification": proof}
            except (ConnectionError, TimeoutError) as exc:
                raise outcome_error("Simulated reply lost") from exc


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("fault", [
    "ok", "body", "comments", "node", *RADIO_CHANGES, "lock", "invalid_lock", "lock_lost", *FLOW_CHANGES,
    "event_changed", "nonfinal", *END_EVENTS,
    "renew", "renew_lost", "numeric_lock", "release_lost", "rollback_lost",
    "callback", "reject", "lost", *UNCERTAIN_FINISH, "not_done", "conflict",
])
def test_http_only_html_approval(tmp_path, monkeypatch, profile, fault):
    forbidden = Mock(side_effect=AssertionError("no browser, page, or socket"))
    monkeypatch.setattr("socket.socket.connect", forbidden)
    monkeypatch.setattr("agentbridge.browser.central._start_playwright", forbidden)
    monkeypatch.setattr(CentralBrowserWorker, "page", property(forbidden))
    monkeypatch.setattr(CentralBrowserWorker, "ensure_browser", forbidden)
    site = HtmlSite(tmp_path / "fixture.json", profile,
                    event_enabled=fault in END_EVENTS or fault in ("nonfinal", "event_changed"))
    network = Mock(side_effect=site.respond)
    monkeypatch.setattr("agentbridge.browser.http.OpenerDirector.open", network)
    prototype = HtmlExperiment(fault)
    monkeypatch.setattr(pending, "_resolve_validated_target", prototype.resolve)
    monkeypatch.setattr(pending, "execute_pending_action", prototype.execute)
    run = authorize_case(tmp_path, monkeypatch, site, profile, OPINION, network)
    site.fault = fault
    result = run()
    forbidden.assert_not_called()
    if fault in ("body", "comments", "node", "event_changed") or fault in RADIO_CHANGES:
        assert result["status"] == "failed" and site.authorization_state() == "approved"
        assert not site.signals and "finish" not in site.calls
        if fault in RADIO_CHANGES:
            assert site.calls.count("summary") == (1 if fault == "radio_after_authorization" else 2)
        return
    assert set(site.signals) == {"consumed"}
    reads = ["pending", "summary", "body", "comments"] * 2
    assert site.calls[:len(reads)] == reads
    steps = site.calls[len(reads):]
    if fault == "renew_lost":
        assert steps == [RENEW]
    elif fault == "renew":
        assert steps == [RENEW, LOCK, FLOW, "finish", LEAVE, "pending", "done"]
    elif fault in ("release_lost", "rollback_lost"):
        assert steps == [LOCK, FLOW, RELEASE if fault == "release_lost" else ROLLBACK]
    elif fault in ("invalid_lock", "lock_lost", "numeric_lock"):
        assert steps == [LOCK]
    elif fault == "lock":
        assert steps == [LOCK, ROLLBACK, LEAVE]
    elif fault in ("deny", "invalid"):
        assert steps == [LOCK, FLOW, RELEASE, LEAVE]
    elif fault == "callback":
        assert steps == [LOCK, FLOW, ROLLBACK, LEAVE]
    elif fault in FLOW_CHANGES:
        assert steps == [LOCK, FLOW, LEAVE]
    elif fault in ("end_stop", "end_confirm"):
        assert steps == [LOCK, FLOW, EVENT, ROLLBACK, LEAVE]
    elif fault in ("end_unclear", "end_lost"):
        assert steps == [LOCK, FLOW, EVENT]
    elif fault in ("end", "end_no_next"):
        assert steps == [LOCK, FLOW, EVENT, "finish", LEAVE, "pending", "done"]
    elif fault == "reject":
        assert steps == [LOCK, FLOW, "finish", ROLLBACK, LEAVE]
    elif fault == "lost" or fault in UNCERTAIN_FINISH:
        assert steps == [LOCK, FLOW, "finish"]
        assert site.case["processed"] and site.at_finish == ["consumed"]
    else:
        assert steps == [LOCK, FLOW, "finish", LEAVE, "pending"] + ([] if fault == "not_done" else ["done"])
    if fault in ("ok", "renew", "nonfinal", "end", "end_no_next"):
        assert result["status"] == "succeeded" and result["result"]["transport"] == "central_http_session"
        assert result["result"]["verification"]["done_identity_confirmed"]
        # Independent reference from the offline native OA functions, using
        # only html_form(), synthetic workflow answers and the fixture opinion.
        # Compare the workflow argument JSON and the encoded form byte for byte.
        assert site.wire["workflow"] == "f0b3184e26fca07644ec0e130476268887db8245206bbda11c8e6516d3001c4d"
        assert site.wire["form"] == {
            "ok": ("16ede5ba48931102253242009fd00f1bd7f287b3dfb3271136244a7bd5f60a13",
                   "a6168f9dc36d19a89b0635a87ba3750382694cf80780d2af52bd108f7cbb4769"),
            "nonfinal": ("95477169f4a50362e5ae5655a4404beaacdcb9ea8ca03259262b5a73f003ec29",
                         "2ca1152cdcb47e529da902ed3579a1021d03b2351d4babf118ef76eb8eb69d60"),
            "end": ("bd7abdd6f8a77cc14cf06ff0f9a1b9964f94c255ddd01435cd75592a714d1ede",
                    "aa5a6b67afc93a36a2052bcd5064d0b1028c0fb3b399e1082dbc0c69c25d3e5a"),
            "end_no_next": ("c609cd501ec42dee6e6c9ae2d0eeacb44f15ab90ebfb365d7fd7f6efe56fa7be",
                            "d2bbb728d4ad3ad6b157303860d44055b0b1f419d60a3693d34f34ece7e58448"),
        }["ok" if fault == "renew" else fault][PROFILES.index(profile)]
    else:
        assert result["status"] == "unknown" and result["error"]["code"] == "RESULT_UNKNOWN"
    count = network.call_count
    assert run()["error"]["code"] == "WRITE_AUTHORIZATION_UNAVAILABLE"
    assert network.call_count == count and steps.count("finish") <= 1
    forbidden.assert_not_called()


@pytest.mark.parametrize("profile", PROFILES)
def test_completed_attitude_enum_round_trips_as_a_synthetic_radio_value(profile):
    # Completed comments supply a test vector only. The pending radio still
    # determines the value, and its short action code is a separate field.
    title = {"standard_collaboration": "合成普通协同", "efficiency_data": "合成效能数据"}[profile]
    observed = "collaboration.dealAttitude.agree"
    shell = html_form(title).replace('value="fixture-agree"', f'value="{observed}"')
    radio, = [n for n in _parse_html(shell).descendants() if n.attr("name") == "attitude"]
    assert radio.attr("code") == pending._profile(profile)["attitude_code"] == "agree"
    encoded = envelope(finish_data(controls(title), decision(), OPINION, radio.attr("value")))

    # Only the radio value may differ from the form covered by the native hashes.
    baseline = envelope(finish_data(controls(title), decision(), OPINION, "fixture-agree"))
    assert baseline.count("fixture-agree") == 1
    assert encoded == baseline.replace("fixture-agree", observed)
    document, = parse_qs(encoded, strict_parsing=True, errors="strict")["_json_params"]
    decoded = json.loads(document)
    comment = decoded["comment_deal"]
    assert (comment["extAtt1"], comment["extAtt4"]) == (observed, radio.attr("code"))
    assert comment["content"] == comment["richContent"] == OPINION
    assert envelope(decoded) == encoded
