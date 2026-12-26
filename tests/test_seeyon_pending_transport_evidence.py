"""Passive observations of controlled pending-page requests, with no live IO."""
from unittest.mock import Mock
from urllib.parse import urlencode

import pytest

from agentbridge.adapters.seeyon_pending_submission import PendingSubmissionTracker
from tests.test_seeyon_pending_submission import FakePage, FakeResponse


AJAX = "/ajax.do?method=ajaxAction&managerName=colManager&rnd=0.123"
FORM = "managerMethod=checkAffairValidAndIsLock&arguments=private-argument"
GENERIC = {"phase": "ajax_response", "endpoint": "/seeyon/ajax.do", "status": 200}


def attached():
    page = FakePage()
    page.url = "https://oa.example.test/seeyon/collaboration/collaboration.do?method=summary&affairId=11"
    page.wait_for_timeout = Mock()
    tracker = PendingSubmissionTracker()
    tracker.attach(page)
    return page, tracker


def rpc(path=AJAX, form=FORM, status=200):
    response = FakeResponse(path, status=status)
    response.request.headers = {"content-type": "application/x-www-form-urlencoded; charset=UTF-8"}
    response.request.post_data = form
    response.text = Mock(side_effect=AssertionError("private-response"))
    return response


@pytest.mark.parametrize("manager,operation,phase", [
    ("colManager", "checkAffairValidAndIsLock", "affair_lock_check"),
    ("colManager", "activeLockTime", "affair_lock_renewal"),
    ("colManager", "onDealPageLeave", "deal_page_leave"),
    ("WFAjax", "transBeforeInvokeWorkFlow", "workflow_preprocessing"),
    ("WFAjax", "executeBeforeEvent", "workflow_before_event"),
    ("WFAjax", "releaseWorkflow", "workflow_release"),
    ("WFAjax", "releaseWorkflowWithFrom", "workflow_release"),
])
def test_only_fixed_transport_metadata_survives(manager, operation, phase):
    page, tracker = attached()
    tracker.watch_finish("11")
    data = urlencode({"managerMethod": operation, "arguments": "private-argument", "extra": "private-body"})
    response = rpc(AJAX.replace("colManager", manager) + "&extra=private-query", data)
    page.emit("request", response.request)
    assert not tracker.request_observed and tracker.snapshot()["response_evidence"] == []
    page.emit("response", response)
    response.status = 503
    page.emit("response", response)
    page.emit("requestfailed", response.request)
    entry = {"phase": phase, "endpoint": "/seeyon/ajax.do", "operation": operation}
    snapshot = tracker.snapshot()
    assert snapshot["response_evidence"] == [
        dict(entry, status=200), dict(entry, status=503),
        dict(entry, status=0, transport_status="request_failed"),
    ]
    assert "private" not in str(snapshot) + tracker.unknown_outcome_detail()
    assert tracker.definitive_rejection is None and not tracker.request_observed
    response.text.assert_not_called()
    tracker.wait_for_first_readback(800)
    page.wait_for_timeout.assert_called_once_with(800)
    assert page.evaluate_count == 0
    tracker.detach()


@pytest.mark.parametrize("path,body", [
    (AJAX.replace("ajaxAction", "other"), FORM),
    (AJAX.replace("colManager", "WFAjax"), FORM),
    (AJAX, "managerMethod=executeBeforeEvent"),
    (AJAX.replace("colManager", "private-manager"), FORM),
    (AJAX.replace("/ajax.do", "/other/ajax.do"), FORM),
    (AJAX + "&method=", FORM),
    (AJAX + "&managerName=colManager", FORM),
    (AJAX + "&managerMethod=checkAffairValidAndIsLock", FORM),
    (AJAX, FORM + "&managerMethod="),
    (AJAX, FORM + "&manager%4Dethod=activeLockTime"),
    (AJAX, FORM + "&method=ajaxAction"),
    (AJAX, FORM + "&managerName=colManager"),
    (AJAX, FORM + "&private-malformed-field"),
    (AJAX, FORM + "x" * 65536),
    (AJAX, "managerMethod=private-operation"),
])
def test_unrecognized_or_ambiguous_ajax_keeps_generic_evidence(path, body):
    page, tracker = attached()
    tracker.watch_finish("11")
    page.emit("response", rpc(path, body))
    assert tracker.snapshot()["response_evidence"] == [GENERIC]
    assert "private" not in str(tracker.snapshot()) and not tracker.request_observed


@pytest.mark.parametrize("change", ["unarmed", "foreign", "request", "response", "port", "scheme", "json"])
def test_requires_original_controlled_origin_and_form(change):
    page, tracker = attached()
    response = rpc()
    if change != "unarmed":
        tracker.watch_finish("11")
    if change in {"foreign", "request"}:
        response.request.url = response.request.url.replace("oa.example.test", "other.example.test")
    if change in {"foreign", "response"}:
        response.url = response.url.replace("oa.example.test", "other.example.test")
    if change == "foreign":
        page.url = response.url  # Later navigation must not redefine the bound origin.
    if change == "port":
        response.request.url = response.url = response.url.replace(".test/", ".test:8443/")
    if change == "scheme":
        response.request.url = response.url = response.url.replace("https:", "http:")
    if change == "json":
        response.request.headers["content-type"] = "application/json"
    page.emit("response", response)
    assert tracker.snapshot()["response_evidence"] == [GENERIC]
    assert not tracker.request_observed


def test_only_exact_finish_wakes_readback_after_diagnostics():
    page, tracker = attached()
    tracker.watch_finish("11")
    page.emit("response", rpc())
    finish = FakeResponse("/collaboration/collaboration.do?method=finishWorkItem&affairId=11")
    page.emit("response", finish)
    assert tracker.request_observed
    tracker.wait_for_first_readback(800)
    page.wait_for_timeout.assert_not_called()
    assert tracker.snapshot()["response_evidence"][-1]["phase"] == "approval_endpoint_response"


def test_no_diagnostic_for_get_or_invalid_status_and_no_raw_decoder_error():
    page, tracker = attached()
    tracker.watch_finish("11")
    response = rpc()
    response.request.method = "GET"
    page.emit("response", response)
    page.emit("response", rpc(status="private-status"))
    broken = rpc()
    broken.request.post_data = Mock(side_effect=ValueError("private-argument"))
    page.emit("response", broken)
    snapshot = tracker.snapshot()
    assert snapshot["response_evidence"] == [] and not tracker.request_observed
    assert "private" not in str(snapshot)
