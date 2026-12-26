"""Authenticated synthetic TG routes. No network, credentials or real writes."""

import pytest

from agentbridge.core import conversation_heads as heads
from agentbridge.core import conversations as conv
from agentbridge.core import telegram_notification_delivery as delivery
from tests.test_conversation_cards import (
    OWNER, QUERY, approve, chats, displayed, execution, lab, paired, shared_oa, view,
)
from tests.test_telegram_oa_reentry import morning
from tests.support.full_business_acceptance import FULL_REVIEW_PROFILES


@pytest.fixture
def other(lab, morning):
    service = lab.service
    with service.tasks._connect() as db:
        routes = conv.endpoints(db, OWNER)
        second = next(r for r in routes.values() if r.get("routeRef") == "two")
        db.execute("INSERT INTO conversation_members VALUES(?,?,?)", (lab.cid, second["id"], second["generation"]))
        db.execute("""UPDATE client_endpoints SET capabilities_json='["timeline_message","trusted_interaction"]'
                   WHERE endpoint_id=?""", (second["id"],))
        heads.initialize(db)
        heads.activate(db, OWNER, routes)
        assert heads.cursor(db, OWNER, "web")["active"] == lab.cid
    args = (service, OWNER, "openclaw", "openclaw-gateway", second["key"], second["credential"])
    delivery.activate(*args)
    with service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM telegram_notification_consumers").fetchone()[0] == 2

    def take():
        (item,) = delivery.claim(*args, 10, 30)
        params = dict(subject=OWNER, host=args[2], instance=args[3], endpoint_key=args[4], token_id=args[5],
                      pairing_ref=item["pairingRef"], delivery_id=item["deliveryId"], attempt_count=item["attemptCount"])
        result = delivery.handle(service, **params, action="issue")
        assert delivery.handle(service, **params, action="begin")["allowed"]
        return result

    return take


@pytest.mark.parametrize("prompt", ["继续办理", "处理第1项待办"])
def test_two_cards_one_commit(lab, morning, paired, other, chats, prompt):
    source, _ = morning
    reply = chats("处理第1项待办", "two")
    assert reply.task and reply.task != source, reply.text
    first = other()["interaction"]["presentation"]["endpointId"]
    assert not paired[0]()
    linked = chats(prompt)
    assert linked.task == reply.task, linked.text
    (copy,) = paired[0]()
    second = paired[1](copy, "issue")["interaction"]["presentation"]["endpointId"]
    assert paired[1](copy, "begin")["allowed"]
    assert second != first
    approve(lab, reply.task, second)
    execution.cycle(lab.service)
    execution.cycle(lab.service)
    assert len(lab.oa.writes) == 1
    assert "办理成功" in other()["publicText"]
    (receipt,) = paired[0]()
    assert "办理成功" in paired[1](receipt, "issue")["publicText"]
    assert view(lab)["messages"][-1]["task"]["card"]["action"] is None


def test_after_commit_an_ordinal_uses_the_new_query_but_a_quote_keeps_the_old_receipt(lab, morning, other, chats):
    source, _ = morning
    first = chats("处理第1项待办", "two")
    endpoint = other()["interaction"]["presentation"]["endpointId"]
    approve(lab, first.task, endpoint)
    execution.cycle(lab.service)
    assert len(lab.oa.writes) == 1
    new = chats(QUERY, "two")
    assert new.task and new.task != source
    # The first item was committed. Its successor is the unsupported stamp request.
    assert "合成用印申请单" in next(line for line in new.text.splitlines() if line.startswith("第 1 项"))
    current = chats("处理第1项待办", "two")
    assert not current.task and "第 1 项暂不支持办理" in current.text, current.text
    assert len(lab.oa.writes) == 1
    old = chats("处理第1项待办", reply=90)
    assert old.task == first.task and "办理成功" in old.text, old.text
    next_item = chats("处理第3项待办", reply=90)
    assert next_item.task and next_item.task not in (first.task, source)
    command = lab.service.tasks.get_task(next_item.task, user_subject=OWNER)["summary"]["command"]
    assert command["sourceTaskId"] == source
    assert command["affairIds"] == ["today-3"]
    assert len(lab.oa.writes) == 1


def test_cross_route_recheck_blocks_missing_node(lab, other, chats):
    del lab.oa.data["affairs"]["today-1"]
    lab.oa.persist()
    result = chats("处理第1项待办", "two")
    assert not result.task and "变化" in result.text, result.text
    assert not lab.oa.writes
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM business_target_claims").fetchone()


@pytest.mark.parametrize("bad", ["处理第2项待办", "处理第1、2、3项待办"])
def test_mixed_selections_never_narrow_the_scope(lab, other, chats, bad):
    response = chats(bad, "two")
    assert not response.task and "第 2 项暂不支持" in response.text
    assert not lab.oa.writes


@pytest.mark.parametrize("prompt", ["处理第3项待办", "处理第3、4项待办"])
def test_batch_intersection_is_atomic(lab, other, chats, prompt):
    owner = chats("处理第1、3项待办", "two").task
    assert owner
    conflict = chats(prompt, reply=90)
    assert not conflict.task, conflict.text
    with lab.service.tasks._connect() as db:
        assert [r[0] for r in db.execute("SELECT owner FROM business_target_claims")] == [owner, owner]
        assert db.execute("SELECT count(*) FROM conversation_pending WHERE profile!='query'").fetchone()[0] == 1
    assert not lab.oa.writes


@pytest.mark.parametrize("revoke", ["pair", "grant", "login", "archive"])
def test_revoke_at_commit_boundary_stops_the_write(lab, other, chats, monkeypatch, revoke):
    tid = chats("处理第1项待办", "two").task
    endpoint = other()["interaction"]["presentation"]["endpointId"]
    approve(lab, tid, endpoint)
    auth = lab.service.write_authorizations
    consume = auth.consume
    calls = []

    def raced(*args, **kwargs):
        calls.append(True)
        if revoke == "login":
            from tests.test_telegram_oa_reentry import login_again
            login_again(lab)
        else:
            with lab.service.tasks._connect() as db:
                if revoke == "pair":
                    db.execute("UPDATE conversation_members SET generation='revoked' WHERE endpoint=?", (endpoint,))
                elif revoke == "archive":
                    db.execute("UPDATE conversation_directory SET archived=1 WHERE conversation=?", (lab.cid,))
                else:
                    db.execute("UPDATE user_business_grants SET revision=revision+1 WHERE user_subject=?", (OWNER,))
        return consume(*args, **kwargs)

    monkeypatch.setattr(auth, "consume", raced)
    execution.cycle(lab.service)
    execution.cycle(lab.service)
    assert calls == [True]
    assert not lab.oa.writes
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM business_target_claims WHERE consumed IS NOT NULL").fetchone()


def test_lost_dispatch_cannot_be_replayed(lab, other, chats, monkeypatch):
    first = chats("处理第1项待办", "two")
    endpoint = other()["interaction"]["presentation"]["endpointId"]
    approve(lab, first.task, endpoint)
    called = []

    def lost(**kwargs):
        called.append(True)
        raise TimeoutError

    monkeypatch.setattr(lab.service, "resume_interaction", lost)
    execution.cycle(lab.service)
    execution.cycle(lab.service)
    replay = chats("处理第1项待办", reply=90)
    assert replay.task == first.task and "核实" in replay.text
    assert called == [True] and not lab.oa.writes
    with lab.service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM business_target_claims").fetchone()[0] == 1


def check_blocked(service, aid, scenario, monkeypatch):
    auth = service.write_authorizations
    if scenario == "legacy_unknown":
        # A pre-upgrade writer finishing after this decision did not have
        # a target claim. Use its immutable attempt, even after a new login.
        import json
        from agentbridge.core import actionable_results, business_target_claims as claims
        from agentbridge.core.write_authorizations import _json_hash

        op, reused = service.operations.create(user_subject=OWNER, capability_name=auth.get(aid)["capability_name"],
                                                capability_version="1", input_summary={})
        assert not reused
        oid = op["operation_id"]
        service.operations.mark_unknown(oid, code="SIMULATED_TIMEOUT", message="simulation")
        with service.tasks._connect() as db:
            original = dict(db.execute("SELECT * FROM write_authorizations WHERE authorization_id=?", (aid,)).fetchone())
            plan = json.loads(original["plan_json"])
            plan["session_binding"]["session_id"] = "old-session"
            payload = json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            original.update(plan_json=payload, plan_hash=_json_hash(payload),
                            authorization_id="legacy", state="consumed", commit_operation_id=oid,
                            consumed_at=original["created_at"], session_id="old-session")
            db.execute("INSERT INTO write_authorizations VALUES(" + ",".join("?" for _ in original) + ")",
                       tuple(original.values()))
            identity = actionable_results._principal(plan["session_binding"])
            key, _ = claims._target(original, plan, identity)
            assert claims._legacy_conflict(db, OWNER, original["system_id"], identity, [key])
            assert not claims._legacy_conflict(db, OWNER, original["system_id"], identity, ["different"])
            assert not claims._legacy_conflict(db, OWNER, original["system_id"], "another-principal", [key])
        execution.cycle(service)
        execution.cycle(service)
        assert not auth.get(aid)["consumed_at"]
        assert auth.get("legacy")["commit_operation_id"] == oid
        assert service.operations.get(oid)["status"] == "unknown"
        return
    attempts = []
    original = auth.consume

    def lose_ack(*args, **kwargs):
        attempts.append(1)
        original(*args, **kwargs)
        raise TimeoutError("Simulated loss after consuming authorization")

    if scenario == "revoke":
        with service.tasks._connect() as db:
            db.execute("UPDATE user_business_grants SET revision=revision+1 WHERE user_subject=?", (OWNER,))
    else:
        monkeypatch.setattr(auth, "consume", lose_ack)
    for _ in range(2):
        execution.cycle(service)
    assert len(attempts) == (1 if scenario == "lost" else 0)
    assert bool(auth.get(aid)["consumed_at"]) == (scenario == "lost")


@pytest.mark.parametrize("scenario", ["success", "revoke", "lost", "legacy_unknown"])
@pytest.mark.parametrize("profile", FULL_REVIEW_PROFILES)
def test_explicit_private_task_import_keeps_the_original_coordinator(lab, other, chats, profile, scenario, monkeypatch):
    from agentbridge.core import conversation_task_import as imports
    from agentbridge.core.business_draft_profiles import BY_ID
    from agentbridge.core.store_transactions import store_transaction

    service = lab.service
    task, _ = service.tasks.ensure_task(user_subject=OWNER, agent_host="openclaw",
        host_task_key="synthetic-private", origin_endpoint_id=lab.account["endpoint_id"],
        active_conversation_ref=lab.account["openclaw_session_key"], title="must never be projected")
    tid = task["task_id"]
    service.host_contract.acquire_coordinator_lease(
        task_id=tid, user_subject=OWNER, host_instance_id="openclaw-gateway", agent_host="openclaw")
    lab.oa.add_affair("synthetic-import", profile=profile)
    contract = next(p for p in BY_ID.values() if p.review_kind == profile and p.view_kind == "approval")
    result = service.invoke(user_subject=OWNER, capability_name=contract.prepare,
        arguments={"affair_id": "synthetic-import"}, task_id=tid, idempotency_key="private-preparation")
    assert result["status"] == "requires_user_action"
    with store_transaction(service.tasks) as db:
        (entry,) = imports.available(db, service, OWNER, lab.cid)
        assert entry["kind"] == "candidate" and entry["taskId"] == tid
        assert "must never be projected" not in entry["title"]
        imports.claim(db, service, OWNER, lab.cid, entry["key"])
        (existing,) = imports.available(db, service, OWNER, lab.cid)
        assert existing["kind"] == "existing" and existing["cid"] == lab.cid
    displayed(lab)
    reply = chats("继续原任务", "two")
    assert reply.task == tid, reply.text
    endpoint = other()["interaction"]["presentation"]["endpointId"]
    aid = approve(lab, tid, endpoint)
    if scenario != "success":
        check_blocked(service, aid, scenario, monkeypatch)
        assert not lab.oa.writes
        return
    execution.execute(service, tid, service.tasks.get_task(tid, user_subject=OWNER)["current_interaction_id"])
    execution.cycle(service)
    assert len(lab.oa.writes) == 1
    assert service.tasks.get_task(tid, user_subject=OWNER)["origin_endpoint_id"] == lab.account["endpoint_id"]


def test_full_controlled_write_catalog_is_closed():
    from agentbridge.core import conversation_task_import as imports
    from agentbridge.core.business_draft_profiles import BY_PREPARE
    from agentbridge.core.write_catalog import _TRUSTED_WRITE_DEFINITIONS as registered
    assert len(registered) == 36 and set(registered) == BY_PREPARE.keys() | imports._EXTRA.keys()
    assert len({v["commit_capability"] for v in registered.values()}) == 34
    assert all(imports.label(name) for name in registered)


def test_saved_fields_are_reopened_without_importing_stale_edits(lab, other, paired, chats):
    from agentbridge.core.business_drafts import BusinessDraftError, BusinessDraftService
    from tests.test_conversation_lifecycle import current

    source = chats("处理第1项待办", "two")
    original = other()["interaction"]["presentation"]
    _, _, sid = current(lab.service, source.task)
    edits = BusinessDraftService(lab.service)

    def open_on(presentation):
        pid = presentation["presentationId"]
        opened = edits.open(sid, presentation_id=pid)
        token = opened["csrfToken"]
        return opened["state"], dict(source_submission_id=sid, presentation_id=pid, csrf_token=token, csrf_cookie=token)

    page, first = open_on(original)
    saved = edits.save(**first, expected_revision=page["revision"], values={"opinion": "已核对"})
    checked = edits.preview(**first, expected_revision=saved["revision"])
    linked = chats("继续办理")
    assert linked.task == source.task, linked.text
    (copy,) = paired[0]()
    latest, second = open_on(paired[1](copy, "issue")["interaction"]["presentation"])
    assert latest["revision"] == saved["revision"]
    with pytest.raises(BusinessDraftError):
        edits.save(**second, expected_revision=page["revision"], values={"opinion": "另一版本"})
    newer = edits.save(**second, expected_revision=latest["revision"], values={"opinion": "另一版本"})
    with pytest.raises(BusinessDraftError):
        edits.approve(**first, expected_revision=checked["revision"], preview_id=checked["preview"]["previewId"],
                      request_key="old-decision-review")
    assert not lab.oa.writes
    approved = edits.preview(**second, expected_revision=newer["revision"])
    edits.approve(**second, expected_revision=approved["revision"], preview_id=approved["preview"]["previewId"],
                  request_key="new-decision-review")
    execution.cycle(lab.service)
    assert len(lab.oa.writes) == 1


def test_old_batch_card_cannot_present_next_step(lab, other, paired, chats):
    from agentbridge.core.trusted_flows import TrustedFlowReader
    from agentbridge.core.conversation_task_scope import presentation_allowed
    from tests.test_conversation_lifecycle import current

    item = chats("处理第1、3项待办", "two")
    other()
    assert chats("继续办理").task == item.task
    (again,) = paired[0]()
    presentation = paired[1](again, "issue")["interaction"]["presentation"]
    assert paired[1](again, "begin")["allowed"]
    eid = presentation["endpointId"]
    aid = approve(lab, item.task, eid)
    pid = lab.service.write_authorizations.create_presentation(aid, user_subject=OWNER, endpoint_id=eid)["presentation_id"]
    execution.cycle(lab.service)
    assert len(lab.oa.writes) == 1
    _, _, sid = current(lab.service, item.task)
    flow = TrustedFlowReader(lab.service)
    first = flow.status(flow.context("authorize", aid, pid))
    assert "continueUrl" not in first and first["batch"]["completedCount"] == 1
    with lab.service.tasks._connect() as db:
        assert not presentation_allowed(db, OWNER, eid, "business_input", sid)
    current_card = chats("继续办理")
    assert current_card.task == item.task and "原清单第 3 项" in current_card.text, current_card.text
    (next_card,) = paired[0]()
    assert paired[1](next_card, "issue")["interaction"]["presentation"]["endpointId"] == eid
    assert len(lab.oa.writes) == 1


def test_explicit_continuation_still_works_with_proactive_push_paused(lab, other, chats):
    tid = chats("处理第1项待办").task
    with lab.service.tasks._connect() as db:
        eid = next(k for k, r in conv.endpoints(db, OWNER).items() if r.get("routeRef") == "two")
        heads.pause(db, OWNER, eid, True)
    response = chats("继续办理", "two")
    assert response.task == tid
    assert other()["interaction"]["presentation"]["endpointId"] == eid
    assert not lab.oa.writes


@pytest.mark.parametrize("selections", [((1,), (1,)), ((1,), (1, 3)), ((1, 3), (3, 4))])
def test_atomic_claims_under_two_concurrent_endpoint_requests(lab, other, morning, selections):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from uuid import uuid4

    from agentbridge.core import actionable_results as actions
    from agentbridge.core import conversation_pending as pending
    from agentbridge.core.store_transactions import store_transaction

    meeting = Barrier(2)
    service = lab.service
    with service.tasks._connect() as db:
        routes = conv.endpoints(db, OWNER)
        endpoints = [k for k, r in routes.items() if r["channel"] == "telegram"]
        frozen = db.execute("SELECT * FROM conversation_pending WHERE task=?", (morning[0],)).fetchone()
        items = pending._rows(db, frozen, fresh=True)
        before = db.execute("SELECT count(*) FROM agent_tasks").fetchone()[0]

    def prepare(eid, ordinals):
        route = routes[eid]
        row = dict(subject=OWNER, endpoint=eid, host=route["hostType"], instance=route["instanceId"], channel="telegram")
        keys = [actions._target_key(frozen["operation"], items[i-1]) for i in ordinals]
        body = dict(operationId=frozen["operation"], requestKey=uuid4().hex, targetKeys=keys)
        meeting.wait(timeout=5)
        try:
            with store_transaction(service.tasks) as db:
                workspace = pending._workspace(db, OWNER, lab.host, row)
                return actions._queue_preparation(service, OWNER, morning[0], body, workspace, db)
        except actions.ActionableResultError as exc:
            assert exc.code == "ACTION_TARGET_ALREADY_PREPARED"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(prepare, endpoints, selections))
    index, = [i for i, result in enumerate(results) if result and result["status"] == "queued"]
    with service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == before + 1
        claims = [r[0] for r in db.execute("SELECT owner FROM business_target_claims")]
        assert claims == [results[index]["taskId"]] * len(selections[index])
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
    assert not lab.oa.writes


def test_unpresented_legacy_urls_are_rejected_for_unified_managed_tasks(lab, other, chats):
    from agentbridge.core.business_drafts import BusinessDraftError, BusinessDraftService
    from agentbridge.core.field_submissions import FieldSubmissionAccessDenied, FieldSubmissionNotFound
    from agentbridge.core.trusted_flows import TrustedFlowDenied, TrustedFlowReader
    from agentbridge.core.write_authorizations import WriteAuthorizationAccessDenied, WriteAuthorizationNotFound
    from tests.test_conversation_lifecycle import current

    reply = chats("处理第1项待办", "two")
    other()
    _, _, sid = current(lab.service, reply.task)
    drafts = BusinessDraftService(lab.service)
    flow = TrustedFlowReader(lab.service)
    with pytest.raises(BusinessDraftError):
        drafts.open(sid)
    with pytest.raises(TrustedFlowDenied):
        flow.context("input", sid, None)
    with pytest.raises(FieldSubmissionNotFound):
        lab.service.field_submissions.require_card_access(sid, None)
    with pytest.raises(FieldSubmissionNotFound):
        lab.service.field_submissions.issue_csrf(sid)
    with pytest.raises(FieldSubmissionAccessDenied):
        lab.service.field_submissions.submit(sid, csrf_token="x", csrf_cookie="x", values={})
    aid = approve(lab, reply.task)
    with pytest.raises(TrustedFlowDenied):
        flow.context("authorize", aid, None)
    with pytest.raises(WriteAuthorizationNotFound):
        lab.service.write_authorizations.require_card_access(aid, None)
    with pytest.raises(WriteAuthorizationAccessDenied):
        lab.service.write_authorizations.decide(aid, decision="approve", csrf_token="x", csrf_cookie="x")


def test_task_view_recovers_after_stopped_turn_and_grant_revision_change(lab, other, paired, chats):
    from agentbridge.core import conversation_task_views as task_views

    item = chats("处理第1项待办", "two")
    other()
    tid = item.task
    with lab.service.tasks._connect() as db:
        first_iid = db.execute("SELECT current_interaction_id FROM agent_tasks WHERE task_id=?", (tid,)).fetchone()[0]
        eid = next(k for k, r in conv.endpoints(db, OWNER).items() if r.get("routeRef") == "one")
        # Simulate an earlier continuation turn that died as 'stopped' after inserting a view.
        db.execute(
            """INSERT INTO conversation_turns(id,subject,conversation,epoch,endpoint,channel,instance,host,
               request_key,input_hash,prompt,state,cursor_revision,created,deadline)
               VALUES('dead-turn',?,?,1,?,'telegram','nanobot-1','nanobot','dead-k','dead-h','继续办理','stopped',1,1,1)""",
            (OWNER, lab.cid, eid),
        )
        db.execute("INSERT INTO conversation_task_turns VALUES('dead-turn',?)", (tid,))
        db.execute(
            "INSERT INTO conversation_task_views VALUES(?,?,?,'dead-turn','stale-proof','2099-01-01T00:00:00+00:00')",
            (tid, first_iid, eid),
        )
    # A subsequent fresh continuation must overwrite the dead turn and deliver the card.
    resumed = chats("继续办理")
    assert resumed.task == tid
    (delivered,) = paired[0]()
    assert paired[1](delivered, "issue")["interaction"]["presentation"]["endpointId"] == eid
    # A stale proof (e.g. consumer re-activation) invalidates the view; requesting again refreshes it instead of wedging.
    with lab.service.tasks._connect() as db:
        db.execute("UPDATE conversation_task_views SET proof='stale' WHERE task_id=? AND endpoint=?", (tid, eid))
        assert not list(task_views.destinations(db, tid, endpoint=eid, interaction=first_iid))
    refreshed = chats("继续办理")
    assert refreshed.task == tid
    with lab.service.tasks._connect() as db:
        assert len(list(task_views.destinations(db, tid, endpoint=eid, interaction=first_iid))) == 1


def test_dead_reserve_and_new_snapshot_expiry_guards(lab, morning):
    import json
    from agentbridge.core import business_target_claims as claims
    from agentbridge.core.write_authorizations import _json_hash

    service = lab.service
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="smartlight")
    with service.tasks._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        # Dead reservation whose task expired with no approval can be released.
        eid = next(k for k, r in conv.endpoints(db, OWNER).items() if r["channel"] == "web")
        dead, _ = service.tasks.ensure_task(
            user_subject=OWNER, agent_host="openclaw", host_task_key="dead-k",
            origin_endpoint_id=eid, active_conversation_ref="ref", title="expired", connection=db,
        )
        db.execute("UPDATE agent_tasks SET status='expired' WHERE task_id=?", (dead["task_id"],))
        assert claims._dead_reservation(db, OWNER, dead["task_id"])
        db.execute("UPDATE agent_tasks SET status='waiting_user' WHERE task_id=?", (dead["task_id"],))
        assert not claims._dead_reservation(db, OWNER, dead["task_id"])

        # Smartlight succeeded commit blocks stale snapshot even after an intermediate approval expires.
        db.execute(
            """UPDATE sessions SET state='active',expected_principal_ref='Alice',
               downstream_principal_ref='Alice',last_verified_at='2026-12-23T00:00:00+00:00'
               WHERE session_id=?""",
            (session["session_id"],),
        )
        plan_v1 = {
            "user_subject": OWNER,
            "target": {"alarmId": "alarm-1"},
            "preconditions": {"previous_remark": "old"},
            "session_binding": {
                "session_id": session["session_id"],
                "expected_principal_ref": "Alice",
                "downstream_principal_ref": "Alice",
                "last_verified_at": "2026-12-23T00:00:00+00:00",
            },
        }
        plan_json = json.dumps(plan_v1, sort_keys=True, separators=(",", ":"))
        op_sl, _ = service.operations.create(
            user_subject=OWNER, capability_name="smartlight.alarm.remark.update", capability_version="1.0.0",
            input_summary={}, idempotency_key="ik-sl-1", connection=db,
        )
        db.execute(
            "UPDATE operations SET status='succeeded',finished_at='2026-12-23T01:01:00+00:00' WHERE operation_id=?",
            (op_sl["operation_id"],),
        )
        db.execute(
            """INSERT INTO write_authorizations(authorization_id,user_subject,system_id,session_id,
               capability_name,capability_version,prepare_operation_id,plan_json,plan_hash,summary_json,
               card_url,state,commit_operation_id,consumed_at,created_at,updated_at,expires_at)
               VALUES('auth-sl-1',?,'smartlight',?,'smartlight.alarm.remark.update','1.0.0','prep-1',
                      ?,?,'{}','https://card.test/authorize/auth-sl-1','consumed',?,
                      '2026-12-23T01:00:30+00:00','2026-12-23T01:00:00+00:00','2026-12-23T01:01:00+00:00',
                      '2099-01-01T00:00:00+00:00')""",
            (OWNER, session["session_id"], plan_json, _json_hash(plan_json), op_sl["operation_id"]),
        )
        row_stub = {"user_subject": OWNER, "system_id": "smartlight", "capability_name": "smartlight.alarm.remark.update"}
        key, v1 = claims._target(row_stub, plan_v1, "Alice")
        assert claims._latest_succeeded_conflict(db, OWNER, "smartlight", "Alice", key, v1, plan_v1)
        plan_v2 = {**plan_v1, "preconditions": {"previous_remark": "updated"}}
        _, v2 = claims._target(row_stub, plan_v2, "Alice")
        assert not claims._latest_succeeded_conflict(db, OWNER, "smartlight", "Alice", key, v2, plan_v2)


def test_oa_pending_recovery_child_is_permitted_under_unified_heads(lab, monkeypatch):
    import json
    from agentbridge.core import business_target_claims as claims, conversation_heads as heads
    from agentbridge.core.oa_pending_recovery import ACK_VERSION, PERMIT_KIND, _hash as rec_hash, _session_hash
    from agentbridge.core.write_authorizations import _json_hash

    service = lab.service
    with service.tasks._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        heads.activate(db, OWNER, conv.endpoints(db, OWNER))
        assert heads.enabled(db, OWNER)
        oa_session = dict(db.execute("SELECT * FROM sessions WHERE user_subject=? AND system_id='oa'", (OWNER,)).fetchone())
        plan = {
            "user_subject": OWNER,
            "target": {"affair_id": "affair-rec-1"},
            "session_binding": {
                "session_id": oa_session["session_id"],
                "expected_principal_ref": oa_session["expected_principal_ref"],
                "downstream_principal_ref": oa_session["downstream_principal_ref"],
                "last_verified_at": oa_session["last_verified_at"],
            },
        }
        plan_json = json.dumps(plan, sort_keys=True, separators=(",", ":"))
        plan_hash = _json_hash(plan_json)
        eid = next(k for k, r in conv.endpoints(db, OWNER).items() if r["channel"] == "web")
        # Seed original unknown task & operation.
        orig, _ = service.tasks.ensure_task(
            user_subject=OWNER, agent_host="openclaw", host_task_key="orig-k",
            origin_endpoint_id=eid, active_conversation_ref="ref", title="orig", connection=db,
        )
        orig_id = orig["task_id"]
        db.execute("UPDATE agent_tasks SET status='outcome_unknown' WHERE task_id=?", (orig_id,))
        orig_op_rec, _ = service.operations.create(
            user_subject=OWNER, capability_name="oa.business_settlement.approve", capability_version="1.0.0",
            input_summary={}, idempotency_key="orig-ik", connection=db,
        )
        orig_op = orig_op_rec["operation_id"]
        db.execute("UPDATE operations SET status='unknown' WHERE operation_id=?", (orig_op,))
        db.execute("INSERT INTO task_operations(task_id,operation_id,user_subject,linked_at) VALUES(?,?,?,'2026-12-23T01:00:00+00:00')", (orig_id, orig_op, OWNER))
        db.execute(
            """INSERT INTO write_authorizations(authorization_id,user_subject,system_id,session_id,
               capability_name,capability_version,prepare_operation_id,plan_json,plan_hash,summary_json,
               card_url,state,commit_operation_id,consumed_at,created_at,updated_at,expires_at)
               VALUES('orig-auth',?,'oa',?,'oa.business_settlement.approve','1.0.0','orig-prep',
                      ?,?,'{}','https://card.test/authorize/orig-auth','consumed',?,
                      '2026-12-23T01:00:00+00:00','2026-12-23T01:00:00+00:00','2026-12-23T01:00:00+00:00',
                      '2099-01-01T00:00:00+00:00')""",
            (OWNER, oa_session["session_id"], plan_json, plan_hash, orig_op),
        )
        key = claims._pending(OWNER, oa_session["expected_principal_ref"], "affair-rec-1")
        db.execute(
            "INSERT INTO business_target_claims VALUES(?,?,'orig-auth',NULL,'gen',?)",
            (key, orig_id, orig_op),
        )
        # Create attested recovery child task with matching permit events.
        child, _ = service.tasks.ensure_task(
            user_subject=OWNER, agent_host="openclaw", host_task_key="child-k",
            origin_endpoint_id=eid, active_conversation_ref="ref", title="recovery", connection=db,
        )
        child_id = child["task_id"]
        permit = {
            "kind": PERMIT_KIND,
            "newTaskId": child_id,
            "originTaskId": orig_id,
            "originOperationId": orig_op,
            "acknowledgement": ACK_VERSION,
            "endpointId": eid,
            "affairId": "affair-rec-1",
            "commitCapability": "oa.business_settlement.approve",
            "sessionHash": _session_hash(oa_session),
        }
        digest = rec_hash(permit)
        db.execute(
            "UPDATE agent_tasks SET status='waiting_user',summary_json=? WHERE task_id=?",
            (json.dumps({"oaPendingRecovery": permit}), child_id),
        )
        db.execute(
            """INSERT INTO task_events(event_id,task_id,user_subject,event_type,payload_json,created_at)
               VALUES('ev-1',?,?,'task.oa_recovery.permit_issued',?,'2026-12-23T01:05:00+00:00')""",
            (child_id, OWNER, json.dumps({"permitHash": digest})),
        )
        db.execute(
            """INSERT INTO task_events(event_id,task_id,user_subject,event_type,payload_json,created_at)
               VALUES('ev-2',?,?,'task.oa_recovery.child_created',?,'2026-12-23T01:05:00+00:00')""",
            (orig_id, OWNER, json.dumps({"taskId": child_id, "permitHash": digest})),
        )
        child_prep_rec, _ = service.operations.create(
            user_subject=OWNER, capability_name="oa.business_settlement.prepare", capability_version="1.0.0",
            input_summary={}, idempotency_key="child-ik", connection=db,
        )
        child_prep = child_prep_rec["operation_id"]
        db.execute("UPDATE operations SET status='requires_user_action' WHERE operation_id=?", (child_prep,))
        db.execute("INSERT INTO task_operations(task_id,operation_id,user_subject,linked_at) VALUES(?,?,?,'2026-12-23T01:05:00+00:00')", (child_id, child_prep, OWNER))
        db.execute(
            """INSERT INTO write_authorizations(authorization_id,user_subject,system_id,session_id,
               capability_name,capability_version,prepare_operation_id,plan_json,plan_hash,summary_json,
               card_url,state,created_at,updated_at,expires_at)
               VALUES('child-auth',?,'oa',?,'oa.business_settlement.approve','1.0.0',?,
                      ?,?,'{}','https://card.test/authorize/child-auth','approved',
                      '2026-12-23T01:05:00+00:00','2026-12-23T01:05:00+00:00','2099-01-01T00:00:00+00:00')""",
            (OWNER, oa_session["session_id"], child_prep, plan_json, plan_hash),
        )
        db.execute(
            """INSERT INTO write_authorizations(authorization_id,user_subject,system_id,session_id,
               capability_name,capability_version,prepare_operation_id,plan_json,plan_hash,summary_json,
               card_url,state,created_at,updated_at,expires_at)
               VALUES('other-auth',?,'oa',?,'oa.business_settlement.approve','1.0.0','other-prep',
                      ?,?,'{}','https://card.test/authorize/other-auth','approved',
                      '2026-12-23T01:06:00+00:00','2026-12-23T01:06:00+00:00','2099-01-01T00:00:00+00:00')""",
            (OWNER, oa_session["session_id"], plan_json, plan_hash),
        )
        other_row = db.execute("SELECT * FROM write_authorizations WHERE authorization_id='other-auth'").fetchone()
        # Unrelated task without attested recovery permit cannot bypass original unknown claim.
        with pytest.raises(PermissionError):
            claims.guard(db, other_row)
        child_row = db.execute("SELECT * FROM write_authorizations WHERE authorization_id='child-auth'").fetchone()
        # Attested recovery child passes guard() and claims the target cleanly.
        claims.guard(db, child_row)
        # Unrelated task still fails after child claims the target.
        with pytest.raises(PermissionError):
            claims.guard(db, other_row)
