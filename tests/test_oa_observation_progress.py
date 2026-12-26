"""Synthetic operation ledger, per-account collection and actual workspace notifications."""
import json
from uuid import uuid4

import pytest

from agentbridge.adapters import seeyon_observation_scope as scope
from agentbridge.adapters.seeyon_pending_actions import _PROFILES
from agentbridge.core import oa_observation_progress as progress
from agentbridge.core.write_authorizations import _json_hash
from tests.test_workspace_notifications import PATH, http_context, request  # noqa: F401

HTML = "oa.standard_collaboration.approve"
DRAFT = "oa.business_trip.save_draft"
REGULAR = ["html_lock", "html_flow", "html_form"]
FINAL = ["html_lock", "html_flow", "html_event", "html_form", "html_end"]


def save(ctx, kind, affair, phases, *, principal="Alice", state="consumed", verified=True, corrupt=False):
    service = ctx.service
    op, _ = service.operations.create(user_subject="user-a", capability_name=kind, capability_version="1",
                                      input_summary={})
    key = op["operation_id"]
    plan = json.dumps({"target": {"affair_id": affair}, "session_binding": {
        "expected_principal_ref": principal, "downstream_principal_ref": principal}})
    with service.tasks._connect() as db:
        db.execute("""INSERT INTO write_authorizations
            (authorization_id,user_subject,system_id,session_id,capability_name,capability_version,
             prepare_operation_id,plan_json,plan_hash,summary_json,card_url,state,commit_operation_id,
             created_at,updated_at,expires_at)
            VALUES (?, 'user-a','oa',?,?,'1',?,?,?,'{}','',?,?, '2026','2026','2027')""",
            (str(uuid4()), ctx.sessions["user-a"]["session_id"], kind, str(uuid4()), plan,
             "bad" if corrupt else _json_hash(plan), state, key))
    result = {"transport": "central_browser_session", "verification": {"confirmed": verified},
              "draft" if kind == DRAFT else "target": {"affair_id": affair, "title": "private-title"}}
    result = progress.attach(result, kind, phases)
    return service.operations.mark_succeeded(key, result)


def item(ctx, name, user="user-a"):
    data = progress.progress(ctx.service.db_path, user_subject=user)
    assert "private" not in str(data) and "Alice" not in str(data) and "user-a" not in str(data)
    assert len(data["items"]) == data["total"] == 25
    return next(row for row in data["items"] if row["capability"] == name)


def test_ledger_and_bell_reach_same_decision_across_executions(http_context):
    ctx = http_context
    assert item(ctx, HTML)["state"] == "waiting"
    for key in ("11", "22", "22", "33"):
        save(ctx, HTML, key, REGULAR)
    assert item(ctx, HTML)["samples"] == 3
    assert item(ctx, HTML)["missing"] == ["需一笔同一活动的流程末节点回调及提交"]
    assert progress.should_observe(ctx.service.write_authorizations, "user-a", HTML)
    assert not request(ctx, "GET", PATH)[2]["items"]
    save(ctx, HTML, "44", FINAL)
    assert item(ctx, HTML)["state"] == "sufficient"
    assert not progress.should_observe(ctx.service.write_authorizations, "user-a", HTML)
    assert progress.should_observe(ctx.service.write_authorizations, "user-b", HTML)
    assert item(ctx, HTML, "user-b")["samples"] == 0
    assert item(ctx, "oa.efficiency_data.approve")["observing"]
    notice, = request(ctx, "GET", PATH)[2]["items"]
    assert notice["kind"] == "observation" and notice["title"] == progress.LABELS[HTML]
    assert not request(ctx, "GET", PATH, subject="user-b")[2]["items"]
    assert not ctx.workers


def test_incomplete_or_unbound_samples_are_not_combined(http_context):
    ctx = http_context
    for kw in (dict(principal="Other"), dict(state="approved"), dict(verified=False), dict(corrupt=True)):
        save(ctx, DRAFT, str(uuid4()), ["draft_save"], **kw)
    assert item(ctx, DRAFT)["samples"] == 0
    for phases in (REGULAR[:2], REGULAR[2:], FINAL[1:], REGULAR + ["html_end"], REGULAR[::-1]):
        save(ctx, HTML, str(uuid4()), phases)
    assert item(ctx, HTML)["samples"] == 0
    for i in range(3):
        save(ctx, DRAFT, str(i), ["draft_save"])
    assert item(ctx, DRAFT)["state"] == "sufficient"
    assert not item(ctx, DRAFT)["observing"]
    with ctx.service.tasks._connect() as db:
        db.execute("UPDATE sessions SET expected_principal_ref='Other2',downstream_principal_ref='Other2' "
                   "WHERE user_subject='user-a' AND system_id='oa'")
    assert item(ctx, DRAFT)["samples"] == 0
    assert not request(ctx, "GET", PATH)[2]["items"]


def test_profiles_and_thresholds():
    assert set(progress.LABELS) == {x["commit_capability"] for x in _PROFILES.values()} | {
        "oa.missed_punch.approve", "oa.workflow.revoke", "oa.leave.submit", "oa.business_trip.submit",
        "oa.leave.save_draft", "oa.business_trip.save_draft", "oa.missed_punch.save_draft"}
    for name in progress.LABELS:
        goal = 2 if name == progress.REVOKE else 3
        row = FINAL if name in progress.HTML else list(progress._required(name))
        items = [(str(i), row) for i in range(goal)]
        assert progress._item(name, items[:-1], True)["observing"]
        assert not progress._item(name, items, True)["observing"]
        assert progress._qualify(name, row[1:])
        assert progress._qualify(name, row + [progress._required(name)[-1]])


def test_scope_isolation_and_cleanup():
    assert not scope.enabled()
    with scope.collecting(True) as events:
        scope.emit("private")
        scope.emit("revoke_check")
        with pytest.raises(RuntimeError), scope.collecting(False) as stopped:
            scope.emit("workflow_revoke")
            raise RuntimeError()
        scope.emit("workflow_revoke")
    assert events == ["revoke_check", "workflow_revoke"] and not stopped and not scope.enabled()
    assert not progress.should_observe(None, "user-a", "oa.unrelated")


def test_pending_only_uses_fresh_requests_and_disables_extra_checks_when_stopped():
    from tests.test_seeyon_html_approval_evidence import html_attempt, html_events, AFFAIR
    page, tracker = html_attempt()
    lock, flow, finish = html_events()
    page.emit("response", lock)
    assert tracker.observed_phases == []
    for part in (lock, flow, finish):
        page.emit("request", part.request)
        page.emit("response", part)
    assert tracker.observed_phases == REGULAR
    tracker.watch_finish(AFFAIR, observe=False)
    for part in html_events():
        page.emit("request", part.request)
        page.emit("response", part)
    assert tracker.observed_phases == []
    assert tracker.request_observed
    assert all("html_checks" not in event for event in tracker.snapshot()["response_evidence"][-3:])
    assert tracker.snapshot()["response_evidence"][-1]["phase"] == "approval_endpoint_response"


@pytest.mark.parametrize("role,phases", [
    ("oa.leave.submit", ["affair_lock_check", "template_check", "cap4_form_save", "workflow_send", "cap4_form_save"]),
    ("oa.leave.approve", ["workflow_preprocessing", "affair_lock_check", "cap4_form_save", "approval_finish"]),
    (HTML, [*REGULAR, "approval_finish"]),
])
def test_out_of_order_and_unmatched_dispatches_are_insufficient(role, phases):
    assert progress._qualify(role, phases)
