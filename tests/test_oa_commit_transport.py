"""End-to-end governed OA calls against a synthetic, in-memory transport."""
from io import BytesIO
import json
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from agentbridge.adapters.seeyon_cap4 import open_cap4_form
from agentbridge.adapters.seeyon_central import SeeyonCentralAdapter, SeeyonReadContractMismatch
from agentbridge.adapters.seeyon_read_transport import OaIdentityMismatch
from agentbridge.browser.central import CentralBrowserWorker, CentralProfileInUseError
from agentbridge.browser.session_http import BrowserSessionHttp
from tests.authorization_fixtures import authorized_service
from tests.test_oa_request_only import activate, state
from tests.test_seeyon_meeting_room_application import FakeWorker, _application
from tests.test_seeyon_portal_http import BASE as PORTAL_BASE, Reader, portal_html, projection, script

BASE = "http://127.0.0.1/seeyon/"
CANCEL = "oa.meeting_room.application.cancel"


@pytest.mark.parametrize("failure", ["none", "lost", "before_identity", "after_identity"])
def test_governed_cancellation_checks_live_identity_before_write_and_after_loss(tmp_path, failure):
    service = authorized_service(home=tmp_path, base_url=BASE)
    sid = activate(service)
    down = FakeWorker(initial_apps=[_application("cancel-me")],
                      cancel_response="transport-error" if failure in {"lost", "after_identity"} else None)
    probes = []

    def call(capability, **arguments):
        return service.invoke(user_subject="user-a", capability_name=capability, arguments=arguments)

    def respond(req, *, timeout):
        url = urlsplit(req.full_url)
        assert url.hostname == "127.0.0.1" and timeout > 0
        if req.get_method() == "GET":
            method = parse_qs(url.query).get("method")
            if method == ["main"]:
                text = portal_html()
            elif method == ["vPortalData"]:
                probes.append(len(down.mutations))
                changed = failure == "before_identity" or (failure == "after_identity" and down.mutations)
                text = script(name="b" if changed else "a")
            else:
                assert url.path == "/seeyon/rest/template/myTemplate"
                text = json.dumps({"code": 0, "data": {"templates": []}})
        else:
            assert req.get_method() == "POST" and url.path == "/seeyon/ajax.do"
            body = req.data.decode()
            if parse_qs(body)["managerMethod"] == ["cancelRoomApp"]:
                assert service.write_authorizations.get(auth)["state"] == "consumed"
            text = down.request("POST", req.full_url, body=body)["text"]
        response = BytesIO(text.encode())
        response.status = 200
        response.headers = {}
        response.geturl = lambda: req.full_url
        return response

    with (patch("agentbridge.browser.http.OpenerDirector.open", side_effect=respond) as network,
          patch("agentbridge.browser.central._start_playwright", side_effect=AssertionError("unexpected browser")) as start):
        init = call(CANCEL + ".prepare", application_id="cancel-me")
        submission = init["nextAction"]["inputSubmissionId"]
        csrf = service.field_submissions.issue_csrf(submission)
        service.field_submissions.submit(submission, csrf_token=csrf, csrf_cookie=csrf,
                                         values={"cancellation_reason": "计划调整"})
        plan = call(CANCEL + ".prepare", application_id="cancel-me", input_submission_id=submission)
        auth = plan["nextAction"]["authorizationId"]
        calls = network.call_count
        pending = call(CANCEL, authorization_id=auth)
        assert pending["error"]["code"] == "WRITE_AUTHORIZATION_REQUIRED"
        assert network.call_count == calls
        csrf = service.write_authorizations.issue_csrf(auth)
        service.write_authorizations.decide(auth, decision="approve", csrf_token=csrf, csrf_cookie=csrf)
        result = call(CANCEL, authorization_id=auth)
        start.assert_not_called()
        assert probes == ([0, 1] if failure in {"lost", "after_identity"} else [0])
        assert down.mutations == ([] if failure == "before_identity" else ["cancelRoomApp"])
        assert service.write_authorizations.get(auth)["state"] == (
            "approved" if failure == "before_identity" else "consumed")
        if failure in {"before_identity", "after_identity"}:
            assert service.sessions.get(sid)["state"] == "quarantined"
            assert result["status"] == ("failed" if failure == "before_identity" else "unknown")
            assert down.manager_methods[-1] == ("getMyApps" if failure == "before_identity" else "cancelRoomApp")
        else:
            assert service.sessions.get(sid)["state"] == "active"
            assert result["status"] == "succeeded" and result["result"]["verification"]["confirmed"]
            assert down.manager_methods[-1] == "getMyApps"
            count = network.call_count
            duplicate = call(CANCEL, authorization_id=auth)
            assert duplicate["error"]["code"] == "WRITE_AUTHORIZATION_UNAVAILABLE"
            assert network.call_count == count and down.mutations == ["cancelRoomApp"]
            start.assert_not_called()


def test_rejected_native_request_cannot_resume_without_a_verified_checkpoint(tmp_path):
    args = dict(profile_path=tmp_path, allowed_origins={"http://127.0.0.1"}, request_only=True)
    with CentralBrowserWorker(**args) as w:
        w.restore_session_state(state())
        w.expected_principal_ref = "a"
        assert isinstance(w._api_request, BrowserSessionHttp)
        w.reject_last_response()
        w._api_request.clear_session_state()
        with pytest.raises(RuntimeError):
            w.recover_readback_session()
        with pytest.raises(CentralProfileInUseError):
            CentralBrowserWorker(**args).start()

        def reject():
            assert w.capture_session_state()["cookies"] == state()["cookies"]
            w._api_request.clear_session_state()
            raise OaIdentityMismatch()

        w.readback_identity_probe = reject
        with pytest.raises(OaIdentityMismatch):
            w.recover_readback_session()
        with pytest.raises(RuntimeError, match="cannot reuse"):
            w.request("GET", BASE)
        assert w.capture_session_state() == state()
        w.readback_identity_probe = Mock()
        w.recover_readback_session()
        w.recover_readback_session()
        w.readback_identity_probe.assert_called_once_with()
        assert w.capture_session_state()["cookies"] == state()["cookies"]


def test_cap4_promotes_once_only_when_opening_the_form():
    worker = Mock(request_only=True)
    worker.ensure_browser.side_effect = lambda: setattr(worker, "request_only", False)
    for _ in range(2):
        assert open_cap4_form(worker, {"href": BASE}) is worker.goto.return_value
    worker.ensure_browser.assert_called_once_with()
    assert worker.goto.call_count == 2


@pytest.mark.parametrize("change", ["none", "removed", "identity"])
def test_pending_final_check_uses_fresh_account_and_rows_without_leaving_the_live_form(change):
    adapter = SeeyonCentralAdapter(base_url=PORTAL_BASE)
    worker = Reader(portal_html(), script(), {"code": 0, "data": {"templates": []}},
                    projection(), portal_html(), script(name="Bob" if change == "identity" else "Alice"),
                    projection(0 if change == "removed" else 1))
    worker.current_snapshot = Mock(return_value={"fresh": True})
    worker.fork_page = Mock(side_effect=AssertionError("should not navigate"))
    with adapter.capability_scope(worker), patch.object(adapter, "_parse_workflow_detail_snapshot") as parse:
        adapter.probe_business_draft_session(worker)
        assert adapter.list_workflows(worker, collection="pending")["count"] == 1
        worker.request_only = False  # The form has been rendered in the original profile.
        if change == "none":
            source, _ = adapter.revalidate_workflow_detail(worker, collection="pending", affair_id="1")
            assert source["affair_id"] == "1"
            worker.current_snapshot.assert_called_once()
            parse.assert_called_once_with(worker, {"fresh": True}, source["href"])
        else:
            with pytest.raises(OaIdentityMismatch if change == "identity" else SeeyonReadContractMismatch):
                adapter.revalidate_workflow_detail(worker, collection="pending", affair_id="1")
            worker.current_snapshot.assert_not_called()
        worker.fork_page.assert_not_called()


def test_recovery_uses_the_exclusive_request_worker_and_existing_verifier():
    from agentbridge.core.oa_pending_recovery import _observe
    from tests.test_seeyon_pending_readback_http import ROW, TARGET, TEMPLATES, payload

    worker = Reader(TEMPLATES, portal_html(), script(), projection(0), payload([ROW]))
    worker.fork_page = Mock(side_effect=AssertionError("recovery should not create a page"))
    adapter = SeeyonCentralAdapter(base_url=PORTAL_BASE)
    with patch("agentbridge.core.oa_pending_recovery._local_verified", return_value=False):
        result = _observe(None, {"target": TARGET}, adapter, worker, deadline=None)
    assert result["status"] == "verified_complete"
    worker.fork_page.assert_not_called()
    worker.ensure_browser.assert_not_called()
