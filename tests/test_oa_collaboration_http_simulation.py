"""Offline feasibility test for the five single-finish collaboration profiles.

Assume the required materials, locks and OA callbacks are already satisfied.
The synthetic form supplies those signals to the real pending executor. Only
the finishWorkItem POST envelope, nine fixed domains and comment_deal are modelled.
All data is synthetic. This cannot establish that locks, callbacks, CAP4
saves or the page can be skipped. No browser or network access is allowed.
"""
from contextlib import nullcontext
from io import BytesIO
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from agentbridge.adapters.seeyon_central import SeeyonCentralAdapter
from agentbridge.adapters.seeyon_pending_actions import PENDING_ACTION_CAPABILITY_DEFINITIONS
from agentbridge.browser.central import CentralBrowserWorker
from tests.authorization_fixtures import authorized_service
from tests.support.business_view_acceptance import HTTP_ORIGIN
from tests.support.full_business_acceptance import FullOaTransport, FullOaWorker, oa_case
from tests.test_oa_request_only import activate
from tests.test_seeyon_history_http import DONE, payload
from tests.test_seeyon_portal_http import portal_html, projection, script


BASE = HTTP_ORIGIN + "/seeyon/"
AFFAIR = "-9111111111111111111"
FINISH = BASE + "collaboration/collaboration.do?method=finishWorkItem&affairId=" + AFFAIR
PROFILES = ["standard_collaboration", "efficiency_data", "weekly_report",
            "quarterly_performance", "intellectual_property_reward"]
DOMAINS = ("colSummaryData", "trackDiv_detail", "superviseDiv", "workflow_definition",
           "attFileDomain", "assDocDomain", "attActionLogDomain", "mainbodyDataDiv_0", "secretLevelData")


class Collaboration(FullOaTransport):
    def __init__(self, path, profile):
        super().__init__(path)
        self.case = self.data["affairs"][AFFAIR] = oa_case(profile, AFFAIR)
        identity = self.case["signals"]["identity"]
        identity.update(summary_id="9111111111111111112", process_id="9111111111111111113")
        if identity["form_app_id"]:
            identity["form_record_id"] = "9111111111111111114"
        self.done = dict(affairId=AFFAIR, subject=self.case["source"]["title"],
                         summaryId=identity["summary_id"], processId=identity["process_id"],
                         templeteId=identity["template_id"] or None, formAppId=identity["form_app_id"] or None,
                         formRecordid=identity["form_record_id"] or None)
        self.fault = None
        self.calls, self.signals, self.at_finish = [], [], []

    def submit(self, signal, form):
        # Synthetic controls. The native serializer fills empty domains with
        # arrays and includes the dynamically appended comment separately.
        self.signals.append(signal)
        url = BASE + "collaboration/collaboration.do?" + urlencode(
            {"method": "finishWorkItem", "affairId": signal["affair_id"]})
        request = SimpleNamespace(method="POST", url=url)
        form.page.handlers["request"](request)
        values = {"comment_deal": {"content": signal["opinion"], "extAtt4": signal["attitude_code"]}}
        for i, key in enumerate(DOMAINS):
            values[key] = [] if key in ("trackDiv_detail", "mainbodyDataDiv_0") else {f"field{i}": f"合成{i}"}
        body = urlencode({"CSRFTOKEN": "fixture", "_json_params": json.dumps(values, ensure_ascii=False)})
        result = form.owner.request("POST", url, body=body,
                                    headers={"Content-Type": "application/x-www-form-urlencoded"})
        form.page.handlers["response"](SimpleNamespace(url=url, request=request, status=result["status"]))
        return {"scheduled": True, "submit_entry": "submitClickFunc"}

    def respond(self, req, *, timeout):
        url = urlsplit(req.full_url)
        assert req.full_url.startswith(BASE) and timeout > 0
        query = parse_qs(url.query)
        method = req.get_method()
        if method == "GET" and url.path == "/seeyon/rest/template/myTemplate":
            data = {"code": 0, "data": {"templates": []}}
        elif method == "GET" and query.get("method") == ["main"]:
            data = portal_html()
        elif method == "GET" and query.get("method") == ["vPortalData"]:
            data = script(name="a")
        elif method == "GET" and query.get("managerMethod") == ["doProjection"]:
            self.calls.append("pending")
            data = projection(0 if self.case["processed"] else 1)
            if data["Data"]["rows"]:
                cell, sender, *_ = data["Data"]["rows"][0]["cells"]
                cell.update(id=AFFAIR, cellContent=self.done["subject"], bodyType="20" if self.done["formAppId"] else "10",
                            linkURL=cell["linkURL"].replace("affairId=1", "affairId=" + AFFAIR))
                if self.fault == "stale" and self.calls == ["pending", "pending"]:
                    sender["cellContent"] = "变更后的合成发起人"
        elif method == "POST" and req.full_url == FINISH:
            fields = parse_qs(req.data.decode(), strict_parsing=True)
            assert set(fields) == {"_json_params", "CSRFTOKEN"} and fields["CSRFTOKEN"] == ["fixture"]
            document, = fields["_json_params"]
            values = json.loads(document)
            assert tuple(values) == ("comment_deal", *DOMAINS)
            assert values["comment_deal"] == ({"content": "已阅", "extAtt4": ""} if self.done["formAppId"]
                                               else {"content": "同意", "extAtt4": "agree"})
            assert values["trackDiv_detail"] == values["mainbodyDataDiv_0"] == []
            assert values["secretLevelData"]["field8"] == "合成8"
            self.calls.append("finish")
            self.at_finish.append(self.authorization_state())
            self.case["processed"] = True
            if self.fault == "lost":
                raise ConnectionResetError("synthetic reply lost after dispatch")
            data = {}
        else:
            assert method == "POST" and url.path == "/seeyon/ajax.do" and query["managerName"] == ["colManager"]
            fields = parse_qs(req.data.decode())
            assert fields["managerMethod"] == ["getDoneList"]
            assert json.loads(fields["arguments"][0]) == [{"page": 1, "size": 50}, DONE]
            self.calls.append("done")
            data = payload([dict(self.done, processId="99") if self.fault == "conflict" else self.done])
        response = BytesIO((data if isinstance(data, str) else json.dumps(data)).encode())
        response.status, response.headers, response.geturl = 200, {}, lambda: req.full_url
        return response


def assume_ready_form(monkeypatch, downstream):
    def detail(adapter, owner, source):
        assert owner.request_only and source["affair_id"] == AFFAIR
        form = owner.fixture_form = FullOaWorker(downstream)
        form.owner = owner
        snapshot = form.rendered_snapshot(source["href"])
        return adapter._parse_workflow_detail_snapshot(owner, snapshot, source["href"])

    def reader(owner):
        # The page executor expects a distinct reader handle. Its only IO is
        # through the same bound owner's request client and a fresh read scope.
        return nullcontext(SimpleNamespace(request_only=True, request=owner.request,
                                           expected_principal_ref=owner.expected_principal_ref, page=object()))

    monkeypatch.setattr(SeeyonCentralAdapter, "_render_workflow_source_detail", detail)
    monkeypatch.setattr(CentralBrowserWorker, "page", property(lambda owner: owner.fixture_form.page))
    monkeypatch.setattr(CentralBrowserWorker, "current_snapshot",
                        lambda owner, **kw: owner.fixture_form.current_snapshot(**kw))
    monkeypatch.setattr("agentbridge.adapters.seeyon_pending_execution.readback_context", reader)


def authorize_case(tmp_path, monkeypatch, downstream, profile, opinion, network):
    key = tmp_path / "session.key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(key))
    service = authorized_service(home=tmp_path, base_url=BASE)
    activate(service)
    definition = next(d for d in PENDING_ACTION_CAPABILITY_DEFINITIONS if d["profile"] == profile)
    prepare, commit = definition["prepare_capability"], definition["commit_capability"]

    def call(capability, **arguments):
        return service.invoke(user_subject="user-a", capability_name=capability, arguments=arguments)

    init = call(prepare, affair_id=AFFAIR)
    submission = init["nextAction"]["inputSubmissionId"]
    csrf = service.field_submissions.issue_csrf(submission)
    service.field_submissions.submit(submission, csrf_token=csrf, csrf_cookie=csrf, values={"opinion": opinion})
    plan = call(prepare, affair_id=AFFAIR, input_submission_id=submission)
    auth = plan["nextAction"]["authorizationId"]
    downstream.authorization_state = lambda: service.write_authorizations.get(auth)["state"]
    before = network.call_count
    assert call(commit, authorization_id=auth)["error"]["code"] == "WRITE_AUTHORIZATION_REQUIRED"
    assert network.call_count == before and not downstream.signals
    csrf = service.write_authorizations.issue_csrf(auth)
    service.write_authorizations.decide(auth, decision="approve", csrf_token=csrf, csrf_cookie=csrf)
    downstream.calls.clear()
    return lambda: call(commit, authorization_id=auth)


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("fault", ["none", "conflict", "lost", "stale"])
def test_authorized_finish_and_independent_http_verification(tmp_path, monkeypatch, profile, fault):
    forbidden = Mock(side_effect=AssertionError("unexpected browser or socket"))
    monkeypatch.setattr("socket.socket.connect", forbidden)
    monkeypatch.setattr("agentbridge.browser.central._start_playwright", forbidden)
    downstream = Collaboration(tmp_path / "fixture.json", profile)
    network = Mock(side_effect=downstream.respond)
    monkeypatch.setattr("agentbridge.browser.http.OpenerDirector.open", network)
    assume_ready_form(monkeypatch, downstream)
    approval = profile in {"standard_collaboration", "efficiency_data"}
    opinion = "同意" if approval else "已阅"

    run = authorize_case(tmp_path, monkeypatch, downstream, profile, opinion, network)
    downstream.fault = fault
    result = run()
    forbidden.assert_not_called()
    if fault == "stale":
        assert result["status"] == "failed" and downstream.authorization_state() == "approved"
        assert downstream.calls == ["pending", "pending"] and not downstream.signals
        return
    assert downstream.at_finish == ["consumed"]
    signal, = downstream.signals
    assert signal["affair_id"] == AFFAIR and signal["opinion"] == opinion
    assert signal["action_kind"] == ("approval" if approval else "acknowledgement")
    assert signal["attitude_code"] == ("agree" if approval else "")
    assert downstream.calls == ["pending", "pending", "finish"] + ([] if fault == "lost" else ["pending", "done"])
    if fault == "none":
        assert result["status"] == "succeeded"
        verification = result["result"]["verification"]
        assert verification["confirmed"] and verification["pending_absence_confirmed"]
        assert verification["done_identity_confirmed"]
        response, = result["result"]["submission_evidence"]["response_evidence"]
        assert response["operation"] == "finishWorkItem" and response["status"] == 200
    else:
        assert result["status"] == "unknown" and result["error"]["code"] == "RESULT_UNKNOWN"
    count = network.call_count
    assert run()["error"]["code"] == "WRITE_AUTHORIZATION_UNAVAILABLE"
    assert network.call_count == count and len(downstream.signals) == 1
    forbidden.assert_not_called()
