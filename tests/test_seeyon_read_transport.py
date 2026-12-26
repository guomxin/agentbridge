"""Verify the controlled OA read transport, including its service entry points."""
import json
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from agentbridge.adapters.seeyon_central import (
    OA_REQUEST_FIRST_COMMITS, OA_REQUEST_FIRST_PREPARATIONS, OA_REQUEST_ONLY_READS,
    SeeyonLoginRequired, SeeyonReadContractMismatch, SeeyonSessionCheckUnavailable,
)
from agentbridge.adapters.seeyon_read_transport import (
    OaPageRequired, fallback_to_page, read_html, read_manager_page,
)
from agentbridge.browser.read_budget import ReadBudgetExceeded, read_deadline_scope
from agentbridge.browser.central import CentralBrowserWorker
from agentbridge.core.write_catalog import _TRUSTED_WRITE_COMMITS, _TRUSTED_WRITE_DEFINITIONS
from tests.authorization_fixtures import authorized_service
from tests.test_central_browser import FakeResponse
from tests import test_central_service
from tests.test_oa_request_only import activate, controller_with_response, state  # noqa: F401
from tests.test_seeyon_meeting_reply import sample
from tests.test_seeyon_portal_http import portal_html, projection, script

BASE = "http://127.0.0.1/seeyon/"


def test_fixed_preparations_never_enable_commit_replay():
    assert not (OA_REQUEST_ONLY_READS | OA_REQUEST_FIRST_PREPARATIONS) & _TRUSTED_WRITE_COMMITS.keys()
    assert OA_REQUEST_FIRST_PREPARATIONS <= _TRUSTED_WRITE_DEFINITIONS.keys()
    assert {name for name, definition in _TRUSTED_WRITE_DEFINITIONS.items()
            if name.startswith("oa.") and definition.get("preflight_function") in {
                "preflight_pending_action", "preflight_missed_punch_approval", "preflight_meeting_reply",
            }} <= OA_REQUEST_FIRST_PREPARATIONS
    assert "oa.workflow.revoke.prepare" in OA_REQUEST_FIRST_PREPARATIONS
    assert OA_REQUEST_FIRST_COMMITS == {k for k in _TRUSTED_WRITE_COMMITS if k.startswith("oa.")}
    assert len(OA_REQUEST_FIRST_COMMITS) == 29
    assert len(OA_REQUEST_FIRST_PREPARATIONS) == 31


@pytest.mark.parametrize("capability", ["oa.meeting.create.prepare", "oa.meeting_room.application.prepare"])
@pytest.mark.parametrize("arguments", [
    {}, {"start_time": "2026-12-26 11:00", "end_time": "2026-12-26 10:00"},
])
def test_invalid_meeting_times_do_not_allocate_a_worker(tmp_path, capability, arguments):
    service = authorized_service(home=tmp_path, base_url=BASE)
    activate(service)
    with patch("agentbridge.browser.central._start_playwright") as start:
        result = service.invoke(user_subject="user-a", capability_name=capability, arguments=arguments)
    assert result.get("error")
    start.assert_not_called()


@pytest.mark.parametrize("status,expected", [
    (403, SeeyonReadContractMismatch), (429, SeeyonSessionCheckUnavailable),
    (503, SeeyonSessionCheckUnavailable), (401, SeeyonLoginRequired),
    (302, OaPageRequired), (404, OaPageRequired),
])
def test_read_failures_are_classified_before_the_body_is_used(status, expected):
    worker = Mock()
    worker.request.return_value = dict(status=status, url=BASE, text='<input type="password">')
    with pytest.raises(expected):
        read_html(worker, BASE)
    worker.request.assert_called_once()
    worker.ensure_browser.assert_not_called()


def test_fixed_manager_pairs_deadlines_and_routes_are_enforced_before_parsing():
    worker = Mock()
    def query(method):
        return read_manager_page(worker, base_url=BASE, manager="colManager", method=method, arguments=[])
    with pytest.raises(ValueError):
        query("getMoreList4SectionContion")
    with pytest.raises(ReadBudgetExceeded), read_deadline_scope(0):
        query("getDoneList")
    worker.request.assert_not_called()
    worker.request.return_value = dict(status=200, url=BASE + "other.do", json={"data": []})
    with pytest.raises(SeeyonReadContractMismatch):
        query("getSentList")


@pytest.mark.parametrize("failure", [
    {"success": False}, {"error": "inactive"}, {"exception": True}, {"code": 403}, {"code": "401"},
])
def test_rejected_lists_cannot_look_empty(failure):
    worker = Mock()
    worker.request.return_value = dict(status=200, url=BASE + "ajax.do", json={"data": [], **failure})
    with pytest.raises(SeeyonReadContractMismatch):
        read_manager_page(worker, base_url=BASE, manager="colManager", method="getSentList", arguments=[])


def test_rendering_after_an_unusable_response_uses_last_accepted_state():
    worker = Mock(request_checkpoint=state("renewed"))
    fallback_to_page(worker)
    worker.ensure_browser.assert_called_once_with(state=state("renewed"))


def test_partial_list_preserves_state_before_redirect_on_later_page(tmp_path, controller_with_response):
    controller, api = controller_with_response(200)
    good = api.fetch.return_value
    rejected = FakeResponse()
    good.url = rejected.url = BASE + "ajax.do"
    good.text = lambda: json.dumps({"data": [], "total": 0})
    rejected.status = 302
    api.fetch.side_effect = [good, rejected]
    with CentralBrowserWorker(profile_path=tmp_path, allowed_origins={"http://127.0.0.1"},
                              request_only=True, playwright_starter=lambda: controller) as worker:
        worker.restore_session_state(state())
        options = dict(base_url=BASE, manager="colManager", method="getDoneList")
        read_manager_page(worker, **options, arguments=[{"page": 1}])
        api.storage_state.return_value = state("renewed")
        with pytest.raises(OaPageRequired):
            read_manager_page(worker, **options, arguments=[{"page": 2}])
        api.storage_state.return_value = {"cookies": []}
        assert worker.capture_session_state()["cookies"] == state("renewed")["cookies"]
        assert not controller.chromium.launches


def test_live_session_checks_and_reuse_without_chromium_preserve_keepalive_lease(tmp_path, controller_with_response):
    service = authorized_service(home=tmp_path, base_url=BASE)
    sid = activate(service)
    controller, api = controller_with_response(200)
    api.fetch.return_value.url = service.adapter.template_center_url
    with patch("agentbridge.browser.central._start_playwright", return_value=controller):
        assert service.session_status(user_subject="user-a")["status"] == "active"
        login = service.start_login(user_subject="user-a", expected_principal_ref="a",
                                    card_base_url="http://127.0.0.1:8780")
        assert login["reused"] and not login["nextAction"]
        before = service.sessions.get(sid)["last_user_activity_at"]
        assert service.inspect_session(user_subject="user-a", system_id="oa")["status"] == "active"
        assert service.run_session_keepalive_cycle(activity_lease_seconds=3600)["keptAlive"] == 1
    assert service.sessions.get(sid)["last_user_activity_at"] == before
    assert api.fetch.call_count == api.dispose.call_count == 4
    assert not controller.chromium.launches


@pytest.mark.parametrize("capability,arguments,expect_card", [
    ("oa.workflow.pending.batch.prepare", {"workflow_types": ["meeting_reply"]}, True),
    ("oa.meeting.reply.prepare", {"affair_id": "1"}, True),
    ("oa.missed_punch.approval.prepare", {"affair_id": "1"}, False),
    ("oa.leave.approval.prepare", {"affair_id": "2"}, False),
])
def test_pending_preflight_avoids_pages_until_a_matching_form_is_needed(
        tmp_path, controller_with_response, capability, arguments, expect_card):
    service = authorized_service(home=tmp_path, base_url=BASE)
    activate(service)
    task_id = test_central_service.CentralCapabilityServiceTests._ensure_host_task(service)
    controller, api = controller_with_response(200)
    meeting = projection()
    cells = meeting["Data"]["rows"][0]["cells"]
    cells[0].update(linkURL="/meeting.do?method=view&meetingId=22", cellContent=sample()["meetingVo"]["title"])
    cells[3]["cellContent"] = "会议"
    reads = []

    def respond(url, **options):
        response = FakeResponse()
        response.url = url
        query = parse_qs(urlsplit(url).query)
        method = query.get("method", ["templates"])[0]
        if method == "main":
            response.text = portal_html
        elif method == "vPortalData":
            response.text = lambda: script("a")
        elif query.get("managerName") == ["sectionManager"]:
            reads.append("pending")
            response.text = lambda: json.dumps(meeting)
        elif query.get("managerName") == ["meetingAjaxManager"]:
            reads.append(parse_qs(options["data"])["managerMethod"][0])
            response.text = lambda: json.dumps(sample())
        else:
            assert url == service.adapter.template_center_url
        return response

    api.fetch.side_effect = respond
    with patch("agentbridge.browser.central._start_playwright", return_value=controller):
        result = service.invoke(user_subject="user-a", capability_name=capability,
                                arguments=arguments, task_id=task_id)
    assert not controller.chromium.launches
    if expect_card:
        assert result.get("nextAction", {}).get("inputSubmissionId"), result.get("error")
        assert reads == ["pending"] * (2 if "batch" in capability else 1) + ["meetingView"]
    else:
        assert result.get("error") and reads == ["pending"]


@pytest.mark.parametrize("matches", [True, False])
def test_matching_approval_only_starts_chromium_after_the_live_list(tmp_path, controller_with_response, matches):
    service = authorized_service(home=tmp_path, base_url=BASE)
    activate(service)
    controller, api = controller_with_response(200)
    pending = projection()
    if matches:
        pending["Data"]["rows"][0]["cells"][0]["cellContent"] = "【HR】请假申请单-合成申请人"
    pages = iter([json.dumps({"code": 0, "data": {"templates": []}}),
                  portal_html(), script("a"), json.dumps(pending)])

    def respond(url, **options):
        assert not controller.chromium.launches
        response = FakeResponse()
        response.url = url
        response.text = lambda: next(pages)
        return response

    api.fetch.side_effect = respond
    with (patch("agentbridge.browser.central._start_playwright", return_value=controller),
          patch.object(CentralBrowserWorker, "rendered_snapshot",
                       side_effect=SeeyonReadContractMismatch("missing material")) as render):
        result = service.invoke(user_subject="user-a", capability_name="oa.leave.approval.prepare",
                                arguments={"affair_id": "1"})
    assert api.fetch.call_count == 4
    if matches:
        assert len(controller.chromium.launches) == 1
        assert render.call_args.kwargs["readiness"]["affair_id"] == "1"
    else:
        assert not controller.chromium.launches
        render.assert_not_called()
    assert result.get("error") and not result.get("nextAction")


@pytest.mark.parametrize("capability,principal,expected", [
    ("oa.workflow.pending.list", "a", "active"),
    ("oa.workflow.pending.list", "other", "quarantined"),
    ("oa.workflow.history.query", "a", "active"),
])
def test_service_reads_lists_and_quarantines_conflicting_identity(tmp_path, controller_with_response, capability, principal, expected):
    service = authorized_service(home=tmp_path, base_url=BASE)
    sid = activate(service)
    controller, api = controller_with_response(200)
    calls = []

    def respond(url, **options):
        response = FakeResponse()
        response.url = url
        method = parse_qs(urlsplit(url).query).get("method", ["templates"])[0]
        calls.append(method)
        if method == "main":
            response.text = portal_html
        elif method == "vPortalData":
            response.text = lambda: script(principal)
        elif method == "ajaxAction" and options["method"] == "GET":
            response.text = lambda: json.dumps(projection())
        elif method == "ajaxAction" and options["method"] == "POST":
            rows = [{"affairId": "1", "subject": "已办", "flowFinished": True}]
            response.text = lambda: json.dumps(dict(data=rows, page=1, pages=1, size=50, total=1))
        else:
            assert url == service.adapter.template_center_url
        return response

    api.fetch.side_effect = respond
    args = {} if "pending" in capability else {"collection": "done", "temporal": {"kind": "all"}}
    with patch("agentbridge.browser.central._start_playwright", return_value=controller):
        result = service.invoke(user_subject="user-a", capability_name=capability, arguments=args)
    assert service.sessions.get(sid)["state"] == expected
    if expected == "active":
        assert result["status"] == "succeeded", result.get("error")
        assert [item["affair_id"] for item in result["result"]["items"]] == ["1"]
        # History rechecks its first-page anchor even for a one-row report.
        assert calls.count("ajaxAction") == (1 if "pending" in capability else 2)
    else:
        assert result["status"] != "succeeded"
        assert "ajaxAction" not in calls
    assert not controller.chromium.launches
