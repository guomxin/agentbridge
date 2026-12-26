"""Unified chat visibility, capture retention and authoring boundaries."""
from contextlib import closing
from unittest.mock import patch

import pytest

from agentbridge.core import conversation_turns
from agentbridge.core.skill_workbench import SkillWorkbench
from agentbridge.workspace.application import WorkspaceApplication
from tests.test_conversation_heads import HOST, OWNER, client, gateway
from tests.test_workspace import FakeGateway


@pytest.fixture
def completed_turn(client):
    first = client.start()
    account, store = client.account, client.store
    authoring = client.service.skill_authoring
    authoring.preferences(OWNER, value={"auto_draft": True}, expected_revision=0)
    authoring.workbench.scopes(OWNER, scope="workspace:" + account["account_id"], enabled=True)
    question, answer = "怎样整理会议要点？", "先逐项列出已确认的事实，再列待确认的计划。"
    with patch.object(SkillWorkbench, "start"), patch.object(WorkspaceApplication, "_ensure_dispatch_worker"):
        with closing(WorkspaceApplication(service=client.service, gateway=FakeGateway())) as app:
            dispatch, _ = client.send(first, "review-quotes", question)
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
    view = client.read()
    after = client.read("clear", epoch=view["epoch"], conversationId=view["activeId"],
                        requestKey="review-clear", expectedRevision=view["revision"])
    assert not after["messages"]
    with client.store._connect() as db:
        assert db.execute("SELECT count(*) FROM skill_auto_capture WHERE assistant_text=?",
                          (answer,)).fetchone()[0] == 0, "统一会话清空后捕获表仍保留原回答"
