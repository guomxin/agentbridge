"""Unified chat visibility, capture retention and authoring boundaries."""
from contextlib import closing
import json
from uuid import uuid4
from unittest.mock import Mock, patch

import pytest

from agentbridge.core import conversation_turns
from agentbridge.core.skill_workbench import SkillWorkbench
from agentbridge.workspace.application import WorkspaceApplication
from agentbridge.workspace.skill_conversation import generate, list_turns
from tests.test_conversation_heads import Client, HOST, OWNER, ROUTE, TG, client, gateway
from tests.support.skill_practical_acceptance import PROPOSAL
from tests.test_workspace import FakeGateway


def end_turn(client, app, view, label, question, answer):
    account, store = client.account, client.store
    dispatch, _ = client.send(view, label, question)
    key, did = dispatch["idempotency_key"], dispatch["dispatch_id"]
    claim = store.claim_next_host_dispatch(account_id=account["account_id"], claim_owner="test")
    store.record_host_dispatch_attempt(did, claim_token=claim["claim_token"])
    accepted = store.mark_host_dispatch_accepted(did, claim_token=claim["claim_token"], run_id=key)

    def call(action, **kw):
        return conversation_turns.host_call(
            store, OWNER, client.token, HOST, action,
            dict(endpointKey=account["endpoint_key"], requestKey=key, runId=key, **kw),
            service=client.service,
        )

    opened = call("open", message=question, hasExtras=False, skillProtocol=1, contextProtocol=1)
    proof = dict(turnId=opened["turnId"], snapshotId=opened["snapshotId"])
    assert call("check", attempt=1, **proof)["allowed"]
    assert call("finish", answer=answer, **proof)["allowed"]
    app._finish_accepted_dispatch(accepted, account, {"state": "final", "text": answer, "runId": key})
    return opened["turnId"]


@pytest.fixture
def completed_turn(client):
    first = client.start()
    account = client.account
    authoring = client.service.skill_authoring
    authoring.preferences(OWNER, value={"auto_draft": True}, expected_revision=0)
    authoring.workbench.scopes(OWNER, scope="workspace:" + account["account_id"], enabled=True)
    question, answer = "怎样整理会议要点？", "先逐项列出已确认的事实，再列待确认的计划。"
    with patch.object(SkillWorkbench, "start"), patch.object(WorkspaceApplication, "_ensure_dispatch_worker"):
        with closing(WorkspaceApplication(service=client.service, gateway=FakeGateway())) as app:
            end_turn(client, app, first, "review-quotes", question, answer)
            assert [entry["text"] for entry in client.read()["messages"]] == [question, answer]
            yield app, question, answer


def test_capture_retention_after_clear(client, completed_turn):
    app, _, answer = completed_turn
    with client.store._connect() as db:
        capture = db.execute("SELECT * FROM skill_auto_capture").fetchone()
    assert capture and capture["assistant_text"] == ""
    with client.store._connect() as db:
        db.execute("UPDATE skill_auto_capture SET assistant_text=?", (answer,))
    workbench = client.service.skill_authoring.workbench
    assert workbench.metrics()["captures"] == [{"source": "shared", "state": "queued", "count": 1, "with_text": 1}]
    assert not workbench.metrics(OWNER)["captures"]
    assert app._capture_skill_method({**capture, "assistant_text": answer}) == "skipped"
    assert not workbench.jobs(OWNER)["items"]
    view = client.read()
    after = client.read("clear", epoch=view["epoch"], conversationId=view["activeId"],
                        requestKey="review-clear", expectedRevision=view["revision"])
    assert not after["messages"]
    with client.store._connect() as db:
        assert db.execute("SELECT count(*) FROM skill_auto_capture WHERE assistant_text=?",
                          (answer,)).fetchone()[0] == 0, "统一会话清空后捕获表仍保留原回答"


def test_extract_completed_visible_text(client, completed_turn):
    _, question, answer = completed_turn
    turns = list_turns(client.store, client.account)["items"]
    assert any(row["question"] == question and row["answer"] == answer for row in turns), "可见的已完成问答未进入可选回合"


def test_opted_in_capture_produces_one_job(client, completed_turn):
    app, _, _ = completed_turn
    with client.store._connect() as db:
        capture = db.execute("SELECT * FROM skill_auto_capture").fetchone()
    if capture:
        app._capture_skill_method(dict(capture))
        app._capture_skill_method(dict(capture))
    jobs = client.service.skill_authoring.workbench.jobs(OWNER)["items"]
    assert sum(bool(job["automatic"]) for job in jobs) == 1, "已开启自动提炼，已完成的普通问答应恰好生成一个任务"


def selection(client):
    page = list_turns(client.store, client.account)
    assert page["items"] and page["source"] == "unified"
    assert page["items"][0]["instance_id"] == "openclaw-default"
    host = client.store.hosts.choices(client.account["account_id"])
    return {
        "turn_ids": [row["turn_id"] for row in page["items"]], "instance_id": page["instance_id"],
        "conversation_id": page["conversation_id"], "epoch": page["epoch"], "request_key": str(uuid4()),
        "expectedRevision": host["revision"], "webPage": client.page,
    }


def clear(client):
    view = client.read()
    client.read("clear", epoch=view["epoch"], conversationId=view["activeId"],
                requestKey=uuid4().hex, expectedRevision=view["revision"])


def test_shared_draft_reads_refs_only_and_rechecks_on_clear(client, completed_turn):
    _, question, answer = completed_turn
    authoring = client.service.skill_authoring
    payload = selection(client)
    job = generate(authoring, client.account, payload)
    assert generate(authoring, client.account, payload)["job_id"] == job["job_id"]
    with client.store._connect() as db:
        raw = db.execute("SELECT payload_json FROM skill_jobs").fetchone()[0]
        assert question not in raw and answer not in raw and "material" not in json.loads(raw)
    clear(client)
    with pytest.raises((PermissionError, ValueError)):
        generate(authoring, client.account, payload)
    spy = Mock()
    authoring.workbench.run_once(spy)
    spy.assert_not_called()
    assert authoring.workbench.jobs(OWNER, job["job_id"])["state"] in {"failed", "cancelled", "canceled"}


@pytest.mark.parametrize("phase", ["normal", "during", "revoke", "optout", "optout-during"])
def test_shared_auto_capture_rechecks_revocation_before_model_and_save(client, completed_turn, phase):
    app, question, answer = completed_turn
    authoring = client.service.skill_authoring
    workbench = authoring.workbench
    account = client.account
    with client.store._connect() as db:
        capture = dict(db.execute("SELECT * FROM skill_auto_capture").fetchone())
    assert app._capture_skill_method(capture) == "processed"
    jobs = workbench.jobs(OWNER)["items"]
    assert len(jobs) == 1 and jobs[0]["automatic"]
    if phase == "optout":
        workbench.scopes(OWNER, scope="workspace:" + account["account_id"], enabled=False)
    if phase == "revoke":
        with client.store._connect() as db:
            db.execute("UPDATE conversation_members SET generation='replaced'")
    calls = []

    def model(owner, route, system, prompt):
        assert owner == OWNER and route["instance_id"] == "openclaw-default"
        assert question in json.loads(prompt)["material"] and answer in json.loads(prompt)["material"]
        calls.append(True)
        if phase == "during":
            clear(client)
        if phase == "optout-during":
            authoring.preferences(OWNER, value={"auto_draft": False}, expected_revision=1)
        return {"model": "synthetic", "text": json.dumps({"kind": "method", "summary": "步骤", "proposal": PROPOSAL})}

    assert workbench.run_once(None, bound_completion=model)
    result = workbench.jobs(OWNER, jobs[0]["job_id"])
    assert len(calls) == int(phase in {"normal", "during", "optout-during"})
    if phase == "normal":
        assert result["state"] == "succeeded", result.get("error")
        draft = authoring.get(OWNER, result["result"]["draft_id"])
        assert draft["provenance"]["conversation"]["turns"][0]["instance_id"] == "openclaw-default"
    else:
        assert not authoring.list(OWNER)["items"]


def test_preference_change_is_observable_on_second_page(gateway):
    a, b = Client(gateway), Client(gateway)
    view = a.start()
    b.start()
    old = b.read("selection", desktop=1)
    a.read("preference", conversationId=view["activeId"], expectedRevision=view["revision"],
           skillChoice={"disabled": True})
    new = b.read("selection", desktop=1)
    assert new["activeId"] == old["activeId"]
    assert new != old, "默认助手变化对另一个页面的轻量刷新不可见"


def test_default_conflict_before_send_preserves_an_accepted_turn(client):
    from agentbridge.workspace.stores import WorkspaceConflictError
    initial = client.start()
    if not initial["activeId"]:
        initial = client.create(initial, "偏好测试")
    cid = initial["activeId"]
    old = next(row["preferenceRevision"] for row in initial["conversations"] if row["id"] == cid)
    accepted, _ = client.send(initial, "accepted-before-change", preferenceRevision=old)
    settings = dict(conversationId=cid, expectedRevision=initial["revision"], preferenceRevision=old)
    client.read("preference", **settings, skillChoice={"disabled": True})
    with pytest.raises(WorkspaceConflictError):
        client.read("preference", **settings, skillChoice=None)
    with pytest.raises(WorkspaceConflictError):
        client.send(initial, "stale-default", preferenceRevision=old)
    repeated, reused = client.send(initial, "accepted-before-change", preferenceRevision=old)
    assert reused and repeated["dispatch_id"] == accepted["dispatch_id"]
    with client.store._connect() as db:
        frozen = db.execute("SELECT preference FROM conversation_turn_bindings b JOIN conversation_turns t "
                            "ON b.turn=t.id WHERE dispatch=?", (accepted["dispatch_id"],)).fetchone()
        assert json.loads(frozen[0]) is None


def test_plain_history_pages_are_ordered_and_reject_derived_restricted_data(client, completed_turn, monkeypatch):
    app, question, answer = completed_turn
    authoring = client.service.skill_authoring
    first = selection(client)["turn_ids"][0]
    second = end_turn(client, app, client.read(), "followup", "第二步怎么核对计划？", "请核对记录人和日期。")
    payload = selection(client)
    assert payload["turn_ids"] == [second, first]
    monkeypatch.setattr("agentbridge.workspace.skill_conversation.PAGE_SIZE", 1)
    page = list_turns(client.store, client.account)
    assert page["items"][0]["turn_id"] == second and page["before"]
    earlier = list_turns(client.store, client.account, page["before"])
    assert [r["turn_id"] for r in earlier["items"]] == [first] and not earlier["before"]
    generate(authoring, client.account, payload)
    with client.store._connect() as db:
        raw = db.execute("SELECT payload_json FROM skill_jobs").fetchone()[0]
        assert [t["turn_id"] for t in json.loads(raw)["conversation"]["turns"]] == [first, second]
        assert question not in raw and answer not in raw
        stored = db.execute("SELECT options FROM conversation_turn_contexts WHERE turn=?", (second,)).fetchone()
        assert list(json.loads(stored[0])["historySources"]) == [first]
        db.execute("""UPDATE agent_host_dispatches SET attachment_refs_json='[{}]' WHERE dispatch_id=(
            SELECT dispatch FROM conversation_turns WHERE id=?)""", (first,))
    assert not list_turns(client.store, client.account)["items"]
    with pytest.raises(PermissionError):
        generate(authoring, client.account, {**payload, "turn_ids": [second], "request_key": uuid4().hex})
    spy = Mock()
    authoring.workbench.run_once(spy)
    spy.assert_not_called()


@pytest.mark.parametrize("damage", ["history", "tamper", "trial"])
def test_incomplete_lineage_is_unavailable_without_blocking_other_turns(client, completed_turn, damage):
    app, _, _ = completed_turn
    first = selection(client)["turn_ids"][0]
    second = end_turn(client, app, client.read(), "followup", "如何给计划排序？", "按时间排序。")
    with client.store._connect() as db:
        if damage == "history":
            db.execute("UPDATE conversation_turn_contexts SET options=json_remove(options,'$.historySources') "
                       "WHERE turn=?", (second,))
        elif damage == "tamper":
            db.execute("UPDATE conversation_turns SET answer='改动的答案' WHERE id=?", (first,))
        else:
            db.execute("""INSERT INTO user_timeline (entry_id, user_subject, dedupe_key, role, entry_type, text,
                       payload_json, created_at, source_endpoint_id)
                       SELECT 'trial',h.user_subject,'message:'||h.message_key,'user','chat_message','试用',
                       '{"skillTrial":{}}',h.created_at,h.origin_endpoint_id FROM agent_host_dispatches h
                       JOIN conversation_turns t ON t.dispatch=h.dispatch_id WHERE t.id=?""", (second,))
    rows = list_turns(client.store, client.account)["items"]
    assert [r["turn_id"] for r in rows] == [first]


def test_telegram_turn_is_visible_only_in_original_authorized_scope(client, completed_turn):
    assert client.receive(1)["mode"] == "shared"

    def call(action, **kw):
        return conversation_turns.host_call(
            client.store, OWNER, client.token, HOST, action,
            dict(endpointKey=TG, requestKey="tg:*:10101:1", routeRef=ROUTE, runId="r", **kw), service=client.service,
        )

    opened = call("open", message="question", hasExtras=False, skillProtocol=1, contextProtocol=1)
    proof = dict(turnId=opened["turnId"], snapshotId=opened["snapshotId"])
    assert call("check", attempt=1, **proof)["allowed"]
    assert call("finish", answer="answer", **proof)["allowed"]
    items = list_turns(client.store, client.account)["items"]
    assert [(row["channel"], row["question"]) for row in items][:1] == [("telegram", "question")]
    with client.store._connect() as db:
        db.execute("UPDATE conversation_turn_bindings SET generation='other' WHERE turn=?", (opened["turnId"],))
    assert [r["channel"] for r in list_turns(client.store, client.account)["items"]] == ["web"]


def test_mixed_turn_id_formats_keep_exact_selection_and_original_order(client, completed_turn):
    from uuid import UUID

    app, _, _ = completed_turn
    compact, = selection(client)["turn_ids"]
    assert len(compact) == 32
    legacy = str(uuid4())
    with patch.object(conversation_turns, "uuid4", return_value=Mock(hex=legacy)):
        assert end_turn(client, app, client.read(), "second", "怎样排顺序？", "按日期。") == legacy
    authoring = client.service.skill_authoring
    payload = selection(client)
    assert payload["turn_ids"] == [legacy, compact]
    for alias in (str(UUID(compact)), UUID(legacy).hex):
        with pytest.raises(PermissionError):
            generate(authoring, client.account, dict(payload, turn_ids=[alias]))
    with pytest.raises(ValueError):
        generate(authoring, client.account, dict(payload, turn_ids=[compact[:-1]]))
    assert not authoring.workbench.jobs(OWNER)["items"]
    generate(authoring, client.account, payload)
    with client.store._connect() as db:
        job, = db.execute("SELECT payload_json FROM skill_jobs").fetchone()
    ids = [item["turn_id"] for item in json.loads(job)["conversation"]["turns"]]
    assert ids == [compact, legacy]


def test_turn_selection_rechecks_owner_page_head_and_epoch(client, completed_turn):
    from agentbridge.workspace.stores import WorkspaceConflictError

    payload = selection(client)
    authoring = client.service.skill_authoring
    for changes in (dict(turn_ids=[str(uuid4())]), dict(webPage=uuid4().hex), dict(epoch=payload["epoch"] + 1),
                    dict(turn_ids=payload["turn_ids"] * 2), dict(expectedRevision=False), dict(instance_id="other")):
        with pytest.raises((ValueError, PermissionError, WorkspaceConflictError)):
            generate(authoring, client.account, {**payload, **changes})
    current = client.read()
    client.create(current, "下一个会话", requestKey="switch")
    assert not list_turns(client.store, client.account)["items"]
    with pytest.raises(PermissionError):
        generate(authoring, client.account, payload)
    assert not authoring.workbench.jobs(OWNER)["items"]
