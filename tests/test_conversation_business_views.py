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


def test_an_ordinal_never_moves_to_the_replacement_after_a_commit(lab, morning, other, chats):
    source, _ = morning
    first = chats("处理第1项待办", "two")
    endpoint = other()["interaction"]["presentation"]["endpointId"]
    approve(lab, first.task, endpoint)
    execution.cycle(lab.service)
    assert len(lab.oa.writes) == 1
    new = chats(QUERY, "two")
    assert new.task != source
    ambiguous = chats("处理第1项待办", "two")
    assert not ambiguous.task and "选择" in ambiguous.text, ambiguous.text
    old = chats("处理第1项待办", reply=90)
    assert old.task == first.task and "办理成功" in old.text, old.text
    next_item = chats("处理第3项待办", reply=90)
    assert next_item.task and next_item.task not in (first.task, source)
    command = lab.service.tasks.get_task(next_item.task, user_subject=OWNER)["summary"]["command"]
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
    assert len(registered) == 35 and set(registered) == BY_PREPARE.keys() | imports._EXTRA.keys()
    assert len({v["commit_capability"] for v in registered.values()}) == 33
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
