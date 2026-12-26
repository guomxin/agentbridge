"""Synthetic checks of the passive HTML comparison. No browser or network."""
import json
from unittest.mock import Mock
from urllib.parse import urlencode

import pytest

from tests.support.oa_html_approval import (
    AFFAIR, PROCESS, PROFILES, SUMMARY, controls, decision, envelope, finish_data, workflow_arguments,
)
from tests.test_seeyon_pending_transport_evidence import AJAX, attached, rpc


def html_attempt(**overrides):
    page, tracker = attached()
    page.url = page.url.replace("affairId=11", "affairId=" + AFFAIR)
    target = dict(profile=PROFILES[0], affair_id=AFFAIR, summary_id=SUMMARY, process_id=PROCESS,
                  body_type="10", node_policy="approve", node_policy_name="审批")
    tracker.watch_finish(AFFAIR, approval_target={**target, **overrides})
    return page, tracker


def html_events():
    data = controls("private-title")
    args = workflow_arguments(data)
    lock = rpc(form=urlencode(dict(managerMethod="checkAffairValidAndIsLock",
                                   arguments=json.dumps([AFFAIR, None, "approve"]))))
    flow = rpc(AJAX.replace("colManager", "WFAjax"), urlencode(dict(
        managerMethod="transBeforeInvokeWorkFlow", arguments=json.dumps(args))))
    body = envelope(finish_data(data, decision(), "private-opinion", "collaboration.dealAttitude.agree"))
    finish = rpc("/collaboration/collaboration.do?method=finishWorkItem&affairId=" + AFFAIR, body)
    return lock, flow, finish


def ajax(operation, args):
    manager = "WFAjax" if operation == "executeBeforeEvent" else "colManager"
    form = urlencode(dict(managerMethod=operation, arguments=json.dumps(args)))
    return rpc(AJAX.replace("colManager", manager), form)


def before(event="BeforeFinishWorkitem", **changes):
    obj = dict(event=event, appName="collaboration", bussinessId=SUMMARY, affairId=AFFAIR,
               processId=PROCESS, currentActivityId="108", other="private")
    return ajax("executeBeforeEvent", [event, {**obj, **changes}])


@pytest.mark.parametrize("profile", PROFILES)
def test_html_comparison_emits_only_booleans_and_never_decides_success(profile):
    page, tracker = html_attempt(profile=profile)
    lock, flow, finish = html_events()
    renew = ajax("activeLockTime", [dict(affairId=AFFAIR, summaryId=SUMMARY, processId=PROCESS,
                                         loginPlatform="pc", other="private")])
    leave = ajax("onDealPageLeave", [dict(ViewRecord=dict(affairId=AFFAIR, accountId="private"))])
    for event in (lock, renew, flow, before(), finish, leave):
        page.emit("response", event)
        event.text.assert_not_called()
    snapshot = tracker.snapshot()
    assert [r["html_checks"] for r in snapshot["response_evidence"]] == [
        {"empty_form_flag": True, "approve_policy": True},
        {"simple_html_lock": True},
        {"node_identified": True, "no_popup_requested": True},
        {"before_process_finished": False, "same_activity": True},
        {"expected_domains": True, "empty_auxiliary_domains": True, "agree_pair": True,
         "node_condition_present": True, "same_workflow_node": True, "workflow_last": False, "current_node_last": True},
        {"unlock_requested": False},
    ]
    assert not any(x in str(snapshot) for x in ("private", "fixture", AFFAIR, PROCESS, SUMMARY, "CSRFTOKEN"))
    assert tracker.definitive_rejection is None and page.evaluate_count == 0
    tracker.detach()


@pytest.mark.parametrize("change", [
    {"profile": "weekly_report"}, {"body_type": "20"}, {"node_policy": "inform"}, {"form_app_id": "21"},
    {"template_id": "11"}, {"affair_id": "22"}, {"summary_id": ""}, {"process_id": "bad"},
])
def test_unrelated_targets_never_inspect_finish_body(change):
    page, tracker = html_attempt(**change)
    lock, flow, finish = html_events()
    finish.request.post_data = Mock(side_effect=AssertionError("private-body"))
    for event in (lock, flow, before(), finish):
        page.emit("response", event)
    finish.request.post_data.assert_not_called()
    assert all("html_checks" not in r for r in tracker.snapshot()["response_evidence"])


@pytest.mark.parametrize("change", ["other_summary", "other_affair", "duplicate", "oversized", "bad_json",
                                     "bad_header", "exception", "foreign", "duplicate_json", "redirect"])
def test_unusable_html_form_does_not_leak_or_suppress_transport_event(change):
    page, tracker = html_attempt()
    _, _, finish = html_events()
    request = finish.request
    body = request.post_data
    request.post_data = {
        "other_summary": body.replace(SUMMARY, "23"),
        "other_affair": body.replace(AFFAIR, "23"),
        "duplicate": body + "&_json_params=",
        "oversized": body + "p" * 65536,
        "bad_json": "CSRFTOKEN=private&_json_params=private",
        "duplicate_json": body.replace("%7B", "%7B%22comment_deal%22%3A0%2C", 1),
        "exception": Mock(side_effect=ValueError("private-body")),
    }.get(change, body)
    if change == "bad_header":
        request.headers["content-type"] = "application/json"
    if change in {"foreign", "redirect"}:
        request.url = request.url.replace("oa.example", "other.example")
        if change == "foreign":
            finish.url = request.url
    page.emit("response", finish)
    snapshot = tracker.snapshot()
    assert len(snapshot["response_evidence"]) == 1
    assert "html_checks" not in snapshot["response_evidence"][0]
    assert snapshot["observation_errors"] == [] and "private" not in str(snapshot)
    assert tracker.request_observed and tracker.definitive_rejection is None


def test_mismatched_node_and_attitude_are_diagnostics_only():
    page, tracker = html_attempt()
    _, flow, finish = html_events()
    page.emit("response", flow)
    finish.request.post_data = finish.request.post_data.replace("108", "909").replace("dealAttitude", "private")
    page.emit("response", finish)
    checks = tracker.snapshot()["response_evidence"][-1]["html_checks"]
    assert not checks["same_workflow_node"] and not checks["agree_pair"]
    assert tracker.definitive_rejection is None
    tracker.wait_for_first_readback(800)
    page.wait_for_timeout.assert_not_called()


@pytest.mark.parametrize("change", [
    "wrong_process", "bad_args", "repeated", "duplicate", "workitem", "failure_before", "failure_after", "http_error",
])
def test_missing_or_ambiguous_workflow_cannot_establish_node_link(change):
    page, tracker = html_attempt()
    lock, flow, finish = html_events()
    lock.request.post_data = lock.request.post_data.replace(AFFAIR, "23")
    page.emit("response", lock)
    if change == "repeated":
        page.emit("response", flow)
    if change == "failure_before":
        page.emit("requestfailed", flow.request)
    if change == "http_error":
        flow.status = 503
    body = flow.request.post_data
    flow.request.post_data = {
        "wrong_process": body.replace(PROCESS, "23"), "bad_args": body + "private", "duplicate": body + "&arguments=",
        "workitem": body.replace("workitemId%22%3A+%22110", "workitemId%22%3A+%22999"),
    }.get(change, body)
    page.emit("response", flow)
    if change == "failure_after":
        page.emit("requestfailed", flow.request)
    page.emit("response", before())
    page.emit("response", finish)
    snapshot = tracker.snapshot()
    assert "html_checks" not in snapshot["response_evidence"][0]
    assert "same_activity" not in snapshot["response_evidence"][-2].get("html_checks", {})
    assert "same_workflow_node" not in snapshot["response_evidence"][-1]["html_checks"]
    assert "private" not in str(snapshot)


def test_before_event_compares_only_with_a_preceding_identified_activity():
    page, tracker = html_attempt()
    page.emit("response", before())
    page.emit("response", html_events()[1])
    page.emit("response", before("BeforeProcessFinished", currentActivityId="109"))
    first, _, last = tracker.snapshot()["response_evidence"]
    assert first["html_checks"] == {"before_process_finished": False}
    assert last["html_checks"] == {"before_process_finished": True, "same_activity": False}
    assert not tracker.request_observed and tracker.definitive_rejection is None


@pytest.mark.parametrize("change", [
    {"appName": "private"}, {"bussinessId": "23", "businessId": SUMMARY}, {"affairId": "23"},
    {"processId": "23"}, {"currentActivityId": 108}, {"currentActivityId": ""},
    {"event": "BeforeFinishWorkItem"}, {"event": "private"},
])
def test_other_event_or_workflow_only_keeps_transport(change):
    page, tracker = html_attempt()
    page.emit("response", html_events()[1])
    page.emit("response", before(**change))
    snapshot = tracker.snapshot()
    entry = snapshot["response_evidence"][-1]
    assert entry["phase"] == "workflow_before_event" and "html_checks" not in entry
    assert "private" not in str(snapshot)


def test_mismatched_event_names_and_unsuccessful_transport_cannot_establish_callback():
    page, tracker = html_attempt()
    event = before()
    event.request.post_data = event.request.post_data.replace("BeforeFinishWorkitem", "BeforeProcessFinished", 1)
    page.emit("response", event)
    error = before()
    error.status = 503
    page.emit("response", error)
    page.emit("requestfailed", before().request)
    snapshot = tracker.snapshot()
    assert [r["status"] for r in snapshot["response_evidence"]] == [200, 503, 0]
    for entry in snapshot["response_evidence"]:
        assert entry["phase"] == "workflow_before_event" and "html_checks" not in entry
    assert "private" not in str(snapshot)


@pytest.mark.parametrize("last,current,expected", [
    ("true", "false", {"workflow_last": True, "current_node_last": False}),
    (False, "true", {"current_node_last": True}), ("false", "True", {"workflow_last": False}),
    ("1", 0, {}), (None, [], {}),
])
def test_finish_flags_are_independent_and_require_exact_boolean_strings(last, current, expected):
    page, tracker = html_attempt()
    data = finish_data(controls("private"), decision(), "private", "private")
    data["workflow_definition"].update(workflow_last_input=last, workflow_thisNodelast_input=current)
    finish = html_events()[2]
    finish.request.post_data = envelope(data)
    page.emit("response", finish)
    checks = tracker.snapshot()["response_evidence"][0]["html_checks"]
    assert {k: v for k, v in checks.items() if k in ("workflow_last", "current_node_last")} == expected


@pytest.mark.parametrize("change,expected", [
    ({"summaryId": "23"}, None), ({"affairId": "23"}, None), ({"processId": "23"}, None),
    ({"loginPlatform": "mobile"}, None), ({"formMasterId": "private"}, {"simple_html_lock": False}),
])
def test_renewal_requires_bound_pc_request_and_distinguishes_form_lock(change, expected):
    page, tracker = html_attempt()
    param = dict(affairId=AFFAIR, summaryId=SUMMARY, processId=PROCESS, loginPlatform="pc")
    page.emit("response", ajax("activeLockTime", [{**param, **change}]))
    snapshot = tracker.snapshot()
    assert snapshot["response_evidence"][0].get("html_checks") == expected
    assert "private" not in str(snapshot) and not tracker.request_observed


@pytest.mark.parametrize("affair,change", [
    (AFFAIR, {}), ("23", {}), (AFFAIR, {"summaryId": "23"}),
    (AFFAIR, {"processId": "23"}), (AFFAIR, {"bodyType": 10}), (AFFAIR, None),
])
def test_unlock_request_requires_both_view_and_lock_identity(affair, change):
    page, tracker = html_attempt()
    lock = dict(summaryId=SUMMARY, processId=PROCESS, bodyType="10", other="private")
    param = dict(ViewRecord=dict(affairId=affair), DelLock=None if change is None else {**lock, **change})
    page.emit("response", ajax("onDealPageLeave", [param]))
    snapshot = tracker.snapshot()
    expected = {"unlock_requested": True} if affair == AFFAIR and change == {} else None
    assert snapshot["response_evidence"][0].get("html_checks") == expected
    assert "private" not in str(snapshot) and tracker.definitive_rejection is None
