"""A completed chat can remove its live action while the original task still has a form."""

from contextlib import closing
import os
import sqlite3
from unittest.mock import patch

import pytest

from tests import test_plan_write_boundaries as plans
from tests.support.skill_three_host_model_probe import completed_workspace_card, workspace_turn


@pytest.fixture
def form(monkeypatch, tmp_path):
    key = tmp_path / "session.key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(key))
    fixture = plans.PlanWriteBoundaryTests("test_workspace_recovers_only_one_original_work_log")
    fixture.setUp()
    try:
        fixture.service.trusted_card_base_url = "https://workspace-fixture.invalid"
        account, app, endpoint, _ = fixture.workspace_log()
        fixture.account = account
        fixture.service.field_submissions.create_presentation(
            fixture.waiting["nextAction"]["inputSubmissionId"],
            user_subject=account["user_subject"], endpoint_id=endpoint["endpoint_id"],
        )
        dispatch = dict(dispatch_id="d", account_id=account["account_id"], user_subject=account["user_subject"],
                        agent_host="openclaw", instance_id="fixture", state="completed", accepted_run_id="original",
                        idempotency_key="key", origin_endpoint_id=endpoint["endpoint_id"],
                        conversation_ref=endpoint["conversation_ref"])
        with (patch.object(app.store, "get_host_dispatch", return_value=dispatch),
              patch.object(app.store, "dispatch_binding"), patch.object(app, "private_card_url", side_effect=KeyError)):
            yield fixture, app, account, dispatch
        with closing(sqlite3.connect(fixture.service.db_path)) as db:
            assert not db.execute("SELECT 1 FROM field_submission_presentations WHERE opened_at IS NOT NULL").fetchone()
            assert not db.execute("SELECT 1 FROM field_submissions WHERE submitted_at IS NOT NULL").fetchone()
            assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
    finally:
        fixture.doCleanups()


@pytest.mark.parametrize("live_event", [True, False])
def test_same_original_after_dispatch_completion(form, live_event):
    fixture, app, _, dispatch = form

    def stream(account, **payload):
        dispatch["idempotency_key"] = payload["idempotency_key"]
        if live_event:
            yield dict(kind="private_interaction", status="waiting_private", cardRevision=1,
                       runId="original", dispatchId="d")
        yield dict(type="chat", state="final", runId="original", dispatchId="d")

    with (patch.object(app, "send_chat_stream", stream),
          patch.object(app.hosts, "choices", return_value=dict(default_instance_id="fixture", revision=1))):
        _, delivered, meta = workspace_turn(fixture, app, {"id": "fill", "prompt": fixture.repeat_request}, "fixture")
    assert delivered and meta["cardSource"] == "workspace-task"
    assert len(meta.pop("_card_urls")) == 1
    assert "https://" not in str(meta)


def existing(form):
    fixture, app, account, _ = form
    return completed_workspace_card(fixture, app, account, "fixture", "key",
                                    {"dispatchId": "d", "runId": "original"})


@pytest.mark.parametrize("name", [
    "dispatch_id", "accepted_run_id", "idempotency_key", "account_id", "instance_id",
    "user_subject", "agent_host", "origin_endpoint_id", "conversation_ref", "state",
])
def test_no_substitute_for_unrelated_dispatch(form, name):
    form[3][name] = "other"
    with patch.object(form[1], "task_detail", side_effect=AssertionError):
        assert existing(form) is None


@pytest.mark.parametrize("change", [
    "UPDATE field_submission_presentations SET state='expired'",
    "UPDATE field_submission_presentations SET expires_at='2000-01-01T00:00:00+00:00'",
    "UPDATE task_plans SET state='failed'",
    "UPDATE agent_tasks SET current_interaction_id=NULL",
    "UPDATE task_interactions SET last_state='expired'",
    "UPDATE field_submissions SET state='expired'",
    "DELETE FROM field_submission_presentations",
])
def test_no_reissue_on_missing_or_stale_original(form, change):
    with closing(sqlite3.connect(form[0].service.db_path)) as db, db:
        db.execute(change)
    with patch.object(form[1], "task_detail", side_effect=AssertionError):
        assert existing(form) is None


def test_public_task_and_exact_original_presentation_are_required(form):
    _, app, _, _ = form
    with patch.object(app, "list_tasks", return_value=[]):
        assert existing(form) is None
    actual = app.task_detail

    def changed(account, task):
        detail = actual(account, task)
        detail["interaction"]["presentation"]["url"] += "/changed"
        return detail

    with patch.object(app, "task_detail", changed):
        assert existing(form) is None
