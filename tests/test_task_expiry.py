"""Only observe the original, unsubmitted interaction after its conversation is gone."""

from datetime import timedelta
from unittest.mock import patch

import pytest

from agentbridge.core import conversation_decisions, conversation_execution, skill_continuity
from agentbridge.core.store_transactions import store_transaction
from tests import test_conversation_cards as cards
from tests import test_conversation_lifecycle as lifecycle
from tests import test_conversation_pending as oa
from tests import test_conversation_tasks as logs

lab = oa.lab
case = logs.case
shared = logs.shared
shared_oa = cards.shared_oa


def detach(service, tid):
    with store_transaction(service.tasks) as db:
        cid = db.execute("SELECT conversation FROM conversation_business_tasks WHERE task_id=?", (tid,)).fetchone()[0]
        assert cid
        conversation_decisions.erase(db, cid)
        db.execute("UPDATE conversations SET epoch=epoch+1 WHERE id=?", (cid,))


def observe(service, tid):
    with service.tasks._connect() as db:
        return tuple(db.execute(
            """SELECT t.status, l.last_state, t.version, t.finished_at IS NOT NULL, b.conversation IS NULL,
               (SELECT count(*) FROM task_events e WHERE e.task_id=t.task_id AND e.event_type='task.interaction.expired'
                 AND e.causation_ref=t.current_interaction_id),
               (SELECT count(*) FROM conversation_task_turns r WHERE r.task_id=t.task_id)
               FROM agent_tasks t JOIN conversation_business_tasks b USING(task_id)
               JOIN task_interactions l ON l.task_id=t.task_id AND l.interaction_id=t.current_interaction_id
               WHERE t.task_id=?""", (tid,),
        ).fetchone())


def side_effects(service):
    with service.tasks._connect() as db:
        return tuple(db.execute("SELECT count(*) FROM " + table).fetchone()[0] for table in (
            "operations", "business_draft_decisions", "write_authorizations", "conversation_resumptions",
            "notification_outbox", "telegram_notification_deliveries", "user_timeline", "interactions",
        ))


def impact(service, tid):
    with service.tasks._connect() as db:
        db.execute("PRAGMA query_only=ON")
        try:
            binding = db.execute(
                """SELECT skill_id, version, profile FROM skill_bindings JOIN skill_task_bindings
                   USING(binding_id,user_subject) WHERE task_id=?""", (tid,),
            ).fetchone()
            return skill_continuity._task_impact(db, *binding)
        finally:
            db.execute("PRAGMA query_only=OFF")


@pytest.mark.parametrize("text", [oa.ONE, oa.TWO])
@pytest.mark.parametrize("already_expired", [False, True])
def test_detached_oa_expiry_once_without_dispatch_or_fanout(lab, text, already_expired):
    service = lab.service
    fields = service.field_submissions
    with patch.object(fields, "clock", return_value=fields.clock() - timedelta(hours=1)):
        tid = lifecycle.prepare_oa(lab, text)
        task, _, sid = lifecycle.current(service, tid)
    detach(service, tid)
    if already_expired:
        assert fields.get(sid)["state"] == "expired"
    before = side_effects(service)
    baseline = observe(service, tid)
    assert baseline[:2] == ("waiting_user", "pending") and baseline[4:] == (1, 0, 0)
    conversation_execution.cycle(service, expire=False)
    assert observe(service, tid) == baseline
    with patch.object(service, "resume_interaction", side_effect=AssertionError("unexpected resume")):
        conversation_execution.cycle(service)
        after = observe(service, tid)
        assert after[:2] == ("expired", "expired")
        assert after[3:] == (1, 1, 1, 0)
        if text == oa.ONE:
            assert after[2] == baseline[2] + 1
        else:
            batch = service.tasks.get_batch_for_task(parent_task_id=tid, user_subject=task["subject"])
            assert batch["state"] == "expired" and batch["failed_count"] == 1
            assert batch["items"][0]["state"] == "expired"
            assert all(item["state"] == "queued" for item in batch["items"][1:])
        service.tasks.run_startup_maintenance()
        conversation_execution.cycle(service)
        assert observe(service, tid) == after
    assert fields.get(sid)["state"] == "expired"
    assert side_effects(service) == before
    assert not lab.oa.writes


def test_worklog_plan_expires_without_dispatch(shared):
    service = shared.service
    fields = service.field_submissions
    with patch.object(fields, "clock", return_value=fields.clock() - timedelta(hours=1)):
        tid = shared.ask(logs.FILL)["task"]["taskId"]
    detach(service, tid)
    before = side_effects(service)
    conversation_execution.cycle(service)
    conversation_execution.cycle(service)
    plan = service.task_plans.get_for_task(parent_task_id=tid, user_subject=logs.OWNER)
    assert plan["state"] == "failed" and plan["terminal_reason"] == "INTERACTION_EXPIRED"
    assert observe(service, tid)[0:2] == ("expired", "expired")
    assert side_effects(service) == before
    assert shared.write.created_payload is None


def test_read_only_impact_before_and_after_observation(lab):
    tid = lifecycle.prepare_oa(lab, oa.ONE)
    service = lab.service
    detach(service, tid)
    active = impact(service, tid)
    assert active["active"] == active["waiting"] == 1 and active["expired"] == 0
    conversation_execution.cycle(service)
    initial = observe(service, tid)
    lifecycle.expire(service, tid, observe=False)
    expired = impact(service, tid)
    assert expired["active"] == expired["waiting"] == expired["unknown"] == 0
    assert expired["expired"] == expired["unsubmitted"] == 1
    assert observe(service, tid) == initial
    conversation_execution.cycle(service)
    assert impact(service, tid) == expired
    assert observe(service, tid)[0] == "expired"
    lifecycle.assert_no_write(service)


@pytest.mark.parametrize("state", ["started", "uncertain", "queued", "observed", "blocked"])
def test_detached_resume_evidence_never_reclassified(lab, state):
    service = lab.service
    tid = lifecycle.prepare_oa(lab, oa.ONE)
    detach(service, tid)
    lifecycle.expire(service, tid, observe=False)
    with store_transaction(service.tasks) as db:
        db.execute("INSERT INTO conversation_resumptions SELECT task_id,current_interaction_id,? "
                   "FROM agent_tasks WHERE task_id=?", (state, tid))
    original = observe(service, tid)
    counts = impact(service, tid)
    assert counts["unknown"] == int(state == "uncertain")
    assert counts["expired"] == counts["unsubmitted"] == 0
    with patch.object(conversation_execution, "execute") as dispatch:
        conversation_execution.cycle(service)
        # Dispatching a new live approval is a separate path. No new job may be queued here.
        assert dispatch.call_count == int(state == "queued")
    assert observe(service, tid) == original
    assert not lab.oa.writes


def test_expired_submitted_fields_never_marked_unsubmitted(shared):
    service = shared.service
    tid = shared.ask(logs.FILL)["task"]["taskId"]
    logs.submit_input(shared, tid)
    detach(service, tid)
    lifecycle.expire(service, tid, observe=False)
    before = observe(service, tid), side_effects(service)
    conversation_execution.cycle(service)
    assert (observe(service, tid), side_effects(service)) == before
    assert not impact(service, tid)["unsubmitted"]
    assert shared.write.created_payload is None


def test_duplicate_observers_issue_one_event(lab):
    from concurrent.futures import ThreadPoolExecutor
    from agentbridge.core import task_expiry

    service = lab.service
    tid = lifecycle.prepare_oa(lab, oa.ONE)
    lifecycle.expire(service, tid, observe=False)
    detach(service, tid)
    with service.tasks._connect() as db:
        candidate, = task_expiry.detached_candidates(db)
    before = observe(service, tid), side_effects(service)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: task_expiry.observe_detached(service, candidate), range(2)))
    result = observe(service, tid)
    assert result[2] == before[0][2] + 1 and result[5] == 1
    assert side_effects(service) == before[1]


@pytest.mark.parametrize("change", ["replace", "version", "unknown", "succeeded", "operation", "subject", "resource"])
def test_recheck_exact_card_under_lock(lab, change):
    from agentbridge.core import task_expiry

    service = lab.service
    tid = lifecycle.prepare_oa(lab, oa.ONE)
    lifecycle.expire(service, tid, observe=False)
    detach(service, tid)
    with service.tasks._connect() as db:
        candidate, = task_expiry.detached_candidates(db)
    with store_transaction(service.tasks) as db:
        if change == "operation":
            db.execute("UPDATE operations SET status='unknown' WHERE operation_id=?", (candidate["current_operation_id"],))
        elif change == "subject":
            db.execute("UPDATE task_interactions SET user_subject='different-user' WHERE task_id=?", (tid,))
        elif change == "resource":
            db.execute("UPDATE field_submissions SET submitted_at=updated_at WHERE submission_id=?",
                       (candidate["resource_id"],))
        else:
            assignment = {"replace": "current_interaction_id=NULL", "version": "version=version+1",
                          "unknown": "status='outcome_unknown'", "succeeded": "status='succeeded'"}[change]
            db.execute(f"UPDATE agent_tasks SET {assignment} WHERE task_id=?", (tid,))
    effects = side_effects(service)
    before = service.tasks.get_task(tid, user_subject=candidate["subject"])
    task_expiry.observe_detached(service, candidate)
    assert service.tasks.get_task(tid, user_subject=candidate["subject"]) == before
    assert side_effects(service) == effects


def test_admin_counts_and_reason_use_the_same_snapshot(lab):
    from agentbridge.admin.application import AdminControlPlane
    from agentbridge.core.skill_observations import observed_usage

    service = lab.service
    tid = lifecycle.prepare_oa(lab, oa.ONE)
    detach(service, tid)
    lifecycle.expire(service, tid, observe=False)
    admin = AdminControlPlane(service=service, identity_store=None)
    for phase in ("waiting_user", "expired"):
        result = admin.coordination(task_status="expired")
        task, = [t for t in result["tasks"] if t["task_id"] == tid]
        assert task["effective_status"] == "expired" and task["input_expired"]
        assert task["status"] == phase
        assert result["summary"]["waiting_tasks"] == 0
        assert result["summary"]["unsubmitted_tasks"] == result["summary"]["expired_tasks"] == 1
        assert not admin.coordination(task_status="waiting_user")["tasks"]
        with service.tasks._connect() as db:
            usage = observed_usage(db, None)
            assert sum(row["expired"] for row in usage["groups"]) == 1
            assert sum(row["waiting"] for row in usage["groups"]) == 0
        conversation_execution.cycle(service)


def test_admin_filters_by_visible_status_before_limiting_history(lab):
    from agentbridge.admin.application import AdminControlPlane

    service = lab.service
    old = lifecycle.prepare_oa(lab, oa.ONE)
    recent = lab.ask("办理最近清单第2项待办")["taskId"]
    detach(service, old)
    lifecycle.expire(service, old, observe=False)
    admin = AdminControlPlane(service=service, identity_store=None)
    assert admin.coordination(limit=1)["tasks"][0]["task_id"] == recent
    for status, tid in (("expired", old), ("waiting_user", recent)):
        item, = admin.coordination(task_status=status, limit=1)["tasks"]
        assert (item["task_id"], item["effective_status"]) == (tid, status)
    item, = admin.coordination(task_status="input_expired")["tasks"]
    assert item["task_id"] == old and item["input_expired"]


def test_created_only_is_an_expiry_subset_excluded_from_timing_not_a_status_write(lab):
    from agentbridge.admin.application import AdminControlPlane
    from agentbridge.core.skill_observations import observed_usage

    service = lab.service
    tid = lifecycle.prepare_oa(lab, oa.ONE)
    with service.tasks._connect() as db:
        for name in ("empty", "followed", "unknown"):
            db.execute("""INSERT INTO agent_tasks
                SELECT ?,user_subject,agent_host,?,origin_endpoint_id,'测试',?,'{}',
                    NULL,NULL,active_conversation_ref,1,'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z',?
                FROM agent_tasks WHERE task_id=?""",
                       (name, name, "outcome_unknown" if name == "unknown" else "expired",
                        "2026-01-01T00:00:00Z" if name == "empty" else "2026-01-01T00:01:00Z", tid))
            db.execute("INSERT INTO skill_task_bindings SELECT ?,binding_id,user_subject "
                       "FROM skill_task_bindings WHERE task_id=?", (name, tid))
            db.execute("""INSERT INTO task_events SELECT ?,task_id,user_subject,?,'{}',NULL,created_at
                          FROM agent_tasks WHERE task_id=?""", (name, "other" if name == "followed" else "task.created", name))
    before = side_effects(service)
    admin = AdminControlPlane(service=service, identity_store=None)
    result = admin.coordination(task_status="expired", limit=1)
    assert result["task_page"]["expiry"] == {"input_expired": 0, "created_only": 1, "other_expired": 1}
    assert result["task_page"]["matched"] == 2
    for status, expected in (("created_only", "empty"), ("other_expired", "followed"), ("outcome_unknown", "unknown")):
        item, = admin.coordination(task_status=status, task_offset=300)["tasks"]
        assert item["task_id"] == expected and item["created_only"] == (expected == "empty")
        assert item["status"] == item["effective_status"]
        if expected == "unknown":
            assert item["review_category"] == "缺少核验依据"
            assert "canProbe" not in item
    with service.tasks._connect() as db:
        usage = observed_usage(db, None)
        assert usage["first_load"] <= usage["last_load"] and usage["tasks"] == 4
        group, = [g for g in usage["groups"] if g["created_only"]]
        assert group["timed_tasks"] == 2 and group["mean_elapsed_ms"] == 60000
        assert group["expired"] == 2 and group["other_expired"] == 1
        assert db.execute("SELECT status FROM agent_tasks WHERE task_id='empty'").fetchone()[0] == "expired"
    assert side_effects(service) == before


@pytest.mark.parametrize("claimed", [False, True])
def test_scoped_detached_login_never_expires_a_claim_in_progress(lab, shared_oa, claimed):
    service = lab.service
    session = service.sessions.find(user_subject=oa.OWNER, system_id="oa")
    service.sessions.mark_expired(session["session_id"])
    challenges = service.challenges
    with patch.object(challenges, "clock", return_value=challenges.clock() - timedelta(hours=1)):
        _, tid = shared_oa("登录 OA")
        task = service.tasks.get_task(tid, user_subject=oa.OWNER)
        rec = service.interactions.get(task["current_interaction_id"], user_subject=oa.OWNER)
        ident = rec["resume_spec"]["challengeId"]
        if claimed:
            csrf = challenges.issue_csrf(ident)
            challenges.claim(ident, csrf_token=csrf, csrf_cookie=csrf)
    detach(service, tid)
    seen = side_effects(service)
    conversation_execution.cycle(service)
    assert observe(service, tid)[0] == ("waiting_user" if claimed else "expired")
    with service.tasks._connect() as db:
        state = db.execute("SELECT state FROM auth_challenges WHERE challenge_id=?", (ident,)).fetchone()[0]
        assert state == ("processing" if claimed else "expired")
    assert side_effects(service) == seen


def test_delayed_prepare_and_old_pending_cannot_reopen_expired_wait(lab):
    service = lab.service
    tid = lifecycle.prepare_oa(lab, oa.ONE)
    task = service.tasks.get_task(tid, user_subject=oa.OWNER)
    operation = service.operations.get(task["current_operation_id"])
    rec, _, pending = service._load_interaction(user_subject=oa.OWNER, interaction_id=task["current_interaction_id"])
    lifecycle.expire(service, tid, observe=False)
    detach(service, tid)
    conversation_execution.cycle(service)
    initial = observe(service, tid)
    assert initial[:2] == ("expired", "expired")
    service.tasks.link_operation(task_id=tid, user_subject=oa.OWNER, operation=operation)
    service.tasks.link_interaction(task_id=tid, user_subject=oa.OWNER, interaction_record=rec, interaction=pending)
    assert observe(service, tid) == initial
    assert not lab.oa.writes


def test_recovery_alone_records_the_expired_log_card(shared):
    service = shared.service
    tid = shared.ask(logs.FILL)["task"]["taskId"]
    lifecycle.expire(service, tid, observe=False)
    service.task_plan_runtime.recover()
    plan = service.task_plans.get_for_task(parent_task_id=tid, user_subject=logs.OWNER)
    assert plan["terminal_reason"] == "INTERACTION_EXPIRED"
    assert observe(service, tid)[1] == "expired"
    assert impact(service, tid)["unsubmitted"] == 1
    assert not shared.write.created_payload
    lifecycle.assert_no_write(service)


def test_expiry_rolls_back_with_its_batch_and_event(lab):
    service = lab.service
    fields = service.field_submissions
    with patch.object(fields, "clock", return_value=fields.clock() - timedelta(hours=1)):
        tid = lifecycle.prepare_oa(lab, oa.TWO)
        _, _, sid = lifecycle.current(service, tid)
    detach(service, tid)
    original = observe(service, tid), side_effects(service)
    with patch.object(service.tasks, "fail_current_batch_item", side_effect=RuntimeError("injected failure")):
        conversation_execution.cycle(service)
    assert (observe(service, tid), side_effects(service)) == original
    with service.tasks._connect() as db:
        assert db.execute("SELECT state FROM field_submissions WHERE submission_id=?", (sid,)).fetchone()[0] == "pending"
    conversation_execution.cycle(service)
    assert observe(service, tid)[:2] == ("expired", "expired")
    assert observe(service, tid)[5] == 1
    lifecycle.assert_no_write(service)


def test_active_conversation_card_label_and_restore_are_consistent(lab, shared_oa):
    service = lab.service
    shared_oa(oa.QUERY)
    _, tid = shared_oa("办理第1项")
    lifecycle.expire(service, tid, observe=False)
    for _ in range(2):
        item = cards.view(lab)["messages"][-1]["task"]
        assert item["status"] == "expired" and item["canRestore"]
        assert "核对卡已过期，未提交" in item["card"]["label"]
        assert not item["card"]["action"]
        task, _, _ = lifecycle.current(service, tid)
        service.get_interaction(user_subject=task["subject"], interaction_id=task["current_interaction_id"])
    lifecycle.assert_no_write(service)


def test_detached_approved_card_never_dispatches_or_turns_into_an_unsubmitted_input(lab, shared_oa):
    service = lab.service
    tid, _ = cards.start(lab, shared_oa)
    aid = cards.approve(lab, tid)
    detach(service, tid)
    before = observe(service, tid), side_effects(service)
    with patch.object(service, "resume_interaction", side_effect=AssertionError("must not dispatch")):
        conversation_execution.cycle(service)
        conversation_execution.cycle(service)
    assert (observe(service, tid), side_effects(service)) == before
    auth = service.write_authorizations.get(aid)
    assert auth["state"] == "approved" and not auth["commit_operation_id"] and not auth["consumed_at"]
    assert not impact(service, tid)["unsubmitted"] and not lab.oa.writes
    with service.tasks._connect() as db:
        assert db.execute("SELECT state FROM conversation_resumptions WHERE task_id=?", (tid,)).fetchone()[0] == "blocked"


def test_detached_partial_batch_never_replays_success_or_claims_no_submission(lab, shared_oa):
    service = lab.service
    tid, _ = cards.start(lab, shared_oa)
    cards.approve(lab, tid)
    conversation_execution.cycle(service)
    assert len(lab.oa.writes) == 1
    lifecycle.expire(service, tid, observe=False)
    detach(service, tid)
    before = side_effects(service)
    conversation_execution.cycle(service)
    assert side_effects(service) == before
    batch = service.tasks.get_batch_for_task(parent_task_id=tid, user_subject=oa.OWNER)
    assert batch["succeeded_count"] == 1 and batch["items"][0]["state"] == "succeeded"
    assert not impact(service, tid)["unsubmitted"] and len(lab.oa.writes) == 1


def test_expiry_scan_advances_past_guarded_rows(lab):
    from agentbridge.core import task_expiry

    service = lab.service
    first = lifecycle.prepare_oa(lab, oa.ONE)
    second = lab.ask("办理最近清单第2项待办")["taskId"]
    for tid in (first, second):
        lifecycle.expire(service, tid, observe=False)
    detach(service, first)
    with store_transaction(service.tasks) as db:
        older, = task_expiry.detached_candidates(db, limit=1)
        assert older["task_id"] == first
        db.execute("UPDATE field_submissions SET submitted_at=updated_at WHERE submission_id=?",
                   (older["resource_id"],))
    task_expiry.observe_detached(service, older)
    with service.tasks._connect() as db:
        newer, = task_expiry.detached_candidates(db, after=older["position"], limit=1)
    task_expiry.observe_detached(service, newer)
    assert observe(service, first)[0] == "waiting_user"
    assert observe(service, second)[0] == "expired"
    lifecycle.assert_no_write(service)


def test_task_history_global_counts_older_pages_and_exact_skill_scope(lab):
    from agentbridge.admin.application import AdminControlPlane

    service = lab.service
    tid = lifecycle.prepare_oa(lab, oa.ONE)
    with service.tasks._connect() as db:
        scope = tuple(db.execute("""SELECT skill_id,version,profile FROM skill_task_bindings
            JOIN skill_bindings USING(binding_id,user_subject) WHERE task_id=?""", (tid,)).fetchone())
        db.executemany("""INSERT INTO agent_tasks
            SELECT ?,user_subject,agent_host,?,origin_endpoint_id,'同名测试任务','succeeded','{}',
                NULL,NULL,active_conversation_ref,1,created_at,'2099-01-01',NULL
            FROM agent_tasks WHERE task_id=?""", [(f"test-{i:03}", f"key-{i}", tid) for i in range(305)])
        db.execute("UPDATE agent_tasks SET status='outcome_unknown' WHERE task_id=?", (tid,))
    admin = AdminControlPlane(service=service, identity_store=None)
    first = admin.coordination(limit=300)
    second = admin.coordination(limit=300, task_offset=300)
    assert first["task_page"]["counts"]["outcome_unknown"] == 1
    assert first["task_page"]["matched"] == len(first["tasks"]) + len(second["tasks"])
    assert not {t["task_id"] for t in first["tasks"]} & {t["task_id"] for t in second["tasks"]}
    assert tid in {t["task_id"] for t in second["tasks"]}
    filtered = admin.coordination(task_status="outcome_unknown", task_skill=scope, task_offset=999)
    assert filtered["task_page"]["offset"] == 0
    assert filtered["task_page"]["total"] == filtered["task_page"]["matched"] == 1
    assert [t["task_id"] for t in filtered["tasks"]] == [tid]
    assert not admin.coordination(user_subject="other", task_skill=scope)["tasks"]
    assert not admin.coordination(task_skill=(*scope[:2], "other"))["tasks"]
    with service.tasks._connect() as db:
        db.execute("""UPDATE skill_bindings SET revoked=1 WHERE binding_id IN
            (SELECT binding_id FROM skill_task_bindings WHERE task_id=?)""", (tid,))
    assert not admin.coordination(task_skill=scope)["tasks"]
