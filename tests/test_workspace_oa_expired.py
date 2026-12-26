"""Owned task history with the synthetic OA, real field/authorization ledgers."""

from datetime import datetime, timedelta
import json
from unittest.mock import patch

import pytest

from agentbridge.core import actionable_results as actions, conversation_execution
from agentbridge.core.tasks import TaskNotFound
from agentbridge.workspace import oa_expired
from tests import test_conversation_cards as cards, test_conversation_lifecycle as life
from tests import test_conversation_pending as oa, test_task_expiry as expiry

lab = oa.lab


def detached(lab, text=oa.ONE):
    tid = life.prepare_oa(lab, text)
    life.expire(lab.service, tid, observe=False)
    expiry.detach(lab.service, tid)
    conversation_execution.cycle(lab.service)
    return tid


def later(lab, text=oa.ONE, *, unknown=False):
    lab.ask(oa.QUERY, epoch=2)
    tid = lab.ask(text, epoch=2)["taskId"]
    aid = cards.approve(lab, tid)
    if unknown:
        lab.oa.arm("approval_reply_lost")
    conversation_execution.cycle(lab.service)
    assert len(lab.oa.writes) == 1
    return tid, lab.service.write_authorizations.get(aid)["commit_operation_id"]


def detail(lab, tid):
    projection = lab.app.task_detail(lab.account, tid)
    assert projection["task"]["status"] == "expired"
    assert projection["interaction"]["state"] == "expired"
    assert not projection["interaction"]["presentation"]
    assert "oaPendingRecovery" not in projection
    return projection["oaExpiredInput"]


@pytest.mark.parametrize("old,new", [(oa.ONE, oa.ONE), (oa.TWO, oa.ONE), (oa.ONE, oa.TWO)])
def test_verified_other_attempt_never_changes_old_card_or_entire_batch(lab, old, new):
    service = lab.service
    tid = detached(lab, old)
    winner, operation = later(lab, new)
    assert winner != tid
    verified = service.operations.get(operation)["result"]["execution"]["readback"]["last_observed_at"]
    before = expiry.observe(service, tid), expiry.side_effects(service)
    with patch.object(service, "invoke", side_effect=AssertionError("unexpected downstream read")), \
         patch.object(service, "resume_interaction", side_effect=AssertionError("unexpected resume")):
        for _ in range(2):
            assert detail(lab, tid) == {
                "card": "expired_unsubmitted", "scope": "first_item" if old == oa.TWO else "single",
                "evidence": {"status": "verified_in_other_task",
                             "method": "complete_pending_absence_and_done_identity", "observedAt": verified},
            }
        # No private evidence in background projections, foreign accounts or a revived conversation.
        with pytest.raises(TaskNotFound):
            lab.app.task_detail({**lab.account, "user_subject": "different-owner"}, tid)
        assert "oaExpiredInput" not in lab.app._task_projection(lab.account, tid, include_history=False)
        assert before == (expiry.observe(service, tid), expiry.side_effects(service))
        assert before[0][4:] == (1, 1, 0)
        assert len(lab.oa.writes) == 1
        if old == oa.TWO:
            original = service.tasks.get_batch_for_task(parent_task_id=tid, user_subject=oa.OWNER)
            assert [item["state"] for item in original["items"]] == ["expired", "queued"]
        if new == oa.TWO:
            assert cards.batch(lab, winner) == ("waiting_user", 2, 1, 0)


def test_query_is_a_timed_snapshot_only_and_disappearance_proves_nothing(lab):
    tid = detached(lab)
    assert detail(lab, tid) == {"card": "expired_unsubmitted", "scope": "single"}
    lab.ask(oa.QUERY, epoch=2)
    snapshot = detail(lab, tid)["evidence"]
    assert snapshot["method"] == "oa.workflow.pending.list" and snapshot["status"] == "listed"
    observed = datetime.fromisoformat(snapshot["observedAt"])
    expires = datetime.fromisoformat(snapshot["expiresAt"])
    assert expires - observed == timedelta(seconds=actions.SOURCE_TTL_SECONDS)
    with patch.object(actions, "_now", return_value=expires):
        assert detail(lab, tid)["evidence"] == {**snapshot, "status": "historical_list"}
    lab.oa.data["affairs"].pop("latency-query-target")
    lab.ask(oa.QUERY, epoch=2)
    assert "evidence" not in detail(lab, tid)
    life.assert_no_write(lab.service)


def test_five_detached_cards_four_later_verifications_and_one_list_observation(lab):
    lab.oa.data["affairs"].clear()
    for i in range(5):
        lab.oa.add_affair(f"synthetic-{i}", profile="leave")
    lab.ask(oa.QUERY)
    old = [lab.ask(f"办理第 {n} 项待办")["taskId"] for n in range(1, 6)]
    for tid in old:
        life.expire(lab.service, tid, observe=False)
    expiry.detach(lab.service, old[0])
    conversation_execution.cycle(lab.service)
    lab.ask(oa.QUERY, epoch=2)
    batch = lab.ask("办理第 1、2、3、4 项待办", epoch=2)["taskId"]
    for _ in range(4):
        cards.approve(lab, batch)
        conversation_execution.cycle(lab.service)
    lab.ask(oa.QUERY, epoch=2)
    before = expiry.side_effects(lab.service)
    with patch.object(lab.service, "resume_interaction", side_effect=AssertionError("unexpected retry")):
        assert [detail(lab, tid)["evidence"]["status"] for tid in old] == [
            "verified_in_other_task", "verified_in_other_task", "verified_in_other_task",
            "verified_in_other_task", "listed",
        ]
    assert expiry.side_effects(lab.service) == before and len(lab.oa.writes) == 4


@pytest.mark.parametrize("change", ["authority", "hash", "user", "list_partial", "row_changed", "timestamp"])
def test_do_not_substitute_an_untrusted_or_incomplete_list(lab, change):
    tid = detached(lab)
    query = lab.ask(oa.QUERY, epoch=2)["taskId"]
    with lab.service.tasks._connect() as db:
        if change in {"authority", "hash", "user"}:
            column = {"authority": "authority", "hash": "source_hash", "user": "subject"}[change]
            db.execute(f"UPDATE conversation_pending SET {column}='other' WHERE task=?", (query,))
        else:
            op = db.execute("SELECT operation FROM conversation_pending WHERE task=?", (query,)).fetchone()[0]
            pending = lab.service.operations.get(op)["result"]
            if change == "list_partial":
                pending["coverage"]["status"] = "partial"
            elif change == "timestamp":
                pending["coverage"]["observedAt"] = "2020-01-01T00:00:00Z"
            else:
                pending["items"][0]["sender"] = "不同申请人"
            db.execute("UPDATE operations SET result_json=? WHERE operation_id=?", (json.dumps(pending), op))
            db.execute("UPDATE conversation_pending SET source_hash=? WHERE task=?", (actions._hash(pending), query))
    assert "evidence" not in detail(lab, tid)
    life.assert_no_write(lab.service)


@pytest.mark.parametrize("change", ["principal", "unverified", "foreign_operation", "without_readback", "process_id",
                                   "summary_id", "form_record_id", "node_policy", "missing_identity", "permission"])
def test_independent_success_requires_same_subject_frozen_identity_and_readback(lab, monkeypatch, change):
    tid = detached(lab)
    _, op = later(lab)
    service = lab.service
    with service.tasks._connect() as db:
        if change == "principal":
            db.execute("UPDATE sessions SET expected_principal_ref='other', downstream_principal_ref='other' "
                       "WHERE system_id='oa' AND user_subject=?", (oa.OWNER,))
        elif change == "foreign_operation":
            db.execute("UPDATE operations SET user_subject='other' WHERE operation_id=?", (op,))
        elif change in {"unverified", "without_readback"}:
            result = service.operations.get(op)["result"]
            if change == "unverified":
                result["verification"]["done_identity_confirmed"] = False
            else:
                del result["execution"]["readback"]["last_observed_at"]
            db.execute("UPDATE operations SET result_json=? WHERE operation_id=?", (json.dumps(result), op))
        elif change == "permission":
            require = service.user_grants.require_capability

            def current(subject, capability, *args):
                if capability == "oa.workflow.pending.list":
                    raise PermissionError
                return require(subject, capability, *args)

            monkeypatch.setattr(service.user_grants, "require_capability", current)
        else:
            # Emulate a different original target after decoding the immutable card.
            decode = oa_expired._submission_from_row

            def original(*args, **kwargs):
                field = decode(*args, **kwargs)
                schema = field["form_schema"]
                if change == "missing_identity":
                    del schema["_agentbridge_content_identity"]
                else:
                    schema["_agentbridge_content_identity"]["identity"][change] += "-different"
                return field

            monkeypatch.setattr(oa_expired, "_submission_from_row", original)
    assert "evidence" not in detail(lab, tid)
    assert len(lab.oa.writes) == 1


def test_unknown_does_not_fall_back_to_pending_or_replay(lab):
    tid = detached(lab)
    later_tid, op = later(lab, unknown=True)
    service = lab.service
    assert service.operations.get(op)["status"] == "unknown"
    before = expiry.side_effects(service)
    with patch.object(service, "resume_interaction", side_effect=AssertionError("unexpected retry")):
        for _ in range(2):
            assert "evidence" not in detail(lab, tid)
            current = lab.app.task_detail(lab.account, later_tid)
            assert current["task"]["status"] == "outcome_unknown" and "oaExpiredInput" not in current
    assert expiry.side_effects(service) == before and len(lab.oa.writes) == 1


def test_partially_submitted_original_batch_is_not_unsubmitted(lab):
    tid = life.prepare_oa(lab, oa.TWO)
    cards.approve(lab, tid)
    conversation_execution.cycle(lab.service)
    life.expire(lab.service, tid)
    assert "oaExpiredInput" not in lab.app.task_detail(lab.account, tid)
    assert len(lab.oa.writes) == 1
