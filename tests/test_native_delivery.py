"""E04. A file descriptor cannot be spent by a different channel, endpoint or turn."""
import base64
from hashlib import sha256
import json
import os
from types import SimpleNamespace

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_delivery as delivery
from agentbridge.core import conversations as conv
from agentbridge.core.store_transactions import store_transaction
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.support.native_tool_scenarios import OWNER, grant_permissions
from tests.test_native_cross_endpoint import ENDS, _step, _finish, conversation, _hash
from tests.test_native_files import _report, ADDRESS, PERSON

ANSWER = "已生成一份文件，等待本人领取。"
PROMPT = "请导出 OA 通讯录中姓名包含王的人员"


def prepare(service, start, monkeypatch, endpoint):
    rules = [dict(r, oa=True, files=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref=OWNER)
    fake = SimpleNamespace(service=service, sessions={"oa": service.sessions.activate(
        session["session_id"], observed_principal_ref=OWNER)})
    monkeypatch.setattr(service, "invoke", lambda **kw: _report(fake, **kw))
    op, view = start(endpoint, PROMPT)
    reply, output = _step(op, view, ADDRESS, PERSON)
    assert output["delivery"] == "pending" and "fixture-body" not in str(reply)
    assert "mediaUrl" not in str(reply) and "downloadId" not in str(reply)
    assert not op("fileClaim", answerHash=_hash(ANSWER)).get("allowed")
    _finish(op, reply, ANSWER)
    return op


def _checked(file):
    content = base64.b64decode(file["contentBase64"], validate=True)
    assert b"fixture-body" in content
    assert sha256(content).hexdigest() == file["sha256"]


@pytest.mark.parametrize("endpoint", ENDS)
def test_prepared_and_received_are_distinct(conversation, monkeypatch, endpoint):
    service, start, visible = conversation
    op = prepare(service, start, monkeypatch, endpoint)
    assert visible() == [PROMPT, ANSWER]
    proof = {"answerHash": _hash(ANSWER)}
    with store_transaction(service.workspace) as db:
        routes = conv.endpoints(db, OWNER)
        result = conv.view(db, OWNER, routes, service=service)
        assert "fixture-body" not in str(result)
        buttons = result["messages"][-1].get("toolFiles")
        assert db.execute("SELECT state FROM conversation_tool_files").fetchone()[0] == "ready"
        if endpoint.endswith("-web"):
            descriptor, = buttons
            body = dict(action="toolFile", id=descriptor["id"], conversationId=result["activeId"],
                        expectedRevision=result["revision"])
            def web(**overrides):
                return delivery.workspace(db, service, OWNER, routes, {**body, **overrides})
            with pytest.raises(WorkspaceConflictError):
                web(expectedRevision=-1)
            with pytest.raises(WorkspaceConflictError):
                web(action="toolFileAck", sha256="wrong")
            assert "sha256" not in descriptor
            payload = web()
            _checked(payload)
            with pytest.raises(WorkspaceConflictError):
                web(action="toolFileAck", sha256="wrong")
            assert web(action="toolFileAck", sha256=payload["sha256"])["received"]
            assert db.execute("SELECT state FROM conversation_tool_files").fetchone()[0] == "received"
        else:
            assert not buttons
    if endpoint.endswith("-web"):
        assert not op("fileClaim", **proof).get("allowed")
        return
    assert op("deliver", **proof)["fileCount"] == 1
    assert not op("fileClaim", **proof).get("allowed")
    assert op("present", **proof, messageIds=[200], complete=True, presentationVersion=2, partCount=1)["allowed"]
    assert not op("fileClaim", answerHash=_hash("wrong")).get("allowed")
    file = op("fileClaim", **proof)["file"]
    _checked(file)
    assert not op("fileClaim", **proof).get("allowed")
    ack = dict(**proof, fileId=file["id"], messageId=201)
    assert not op("fileAck", **ack, sha256="wrong").get("allowed")
    for prev in (50, 200):
        assert not op("fileAck", **proof, fileId=file["id"], sha256=file["sha256"], messageId=prev).get("allowed")
    assert op("fileAck", **ack, sha256=file["sha256"])["allowed"]
    assert op("fileAck", **ack, sha256=file["sha256"])["allowed"]
    assert not op("fileClaim", **proof).get("allowed")


@pytest.mark.parametrize("failure", ["route", "revoke", "corrupt", "expired"])
def test_no_telegram_delivery_after_revocation(conversation, monkeypatch, failure):
    service, start, _ = conversation
    op = prepare(service, start, monkeypatch, "openclaw-telegram")
    assert op("present", answerHash=_hash(ANSWER), messageIds=[200], complete=True,
              presentationVersion=2, partCount=1)["allowed"]
    if failure == "revoke":
        grant_permissions(service.user_grants, OWNER, [])
    elif failure == "route":
        monkeypatch.delenv(catalog.ROUTES)
    elif failure == "corrupt":
        monkeypatch.setattr(service.document_downloads, "ready_payload", lambda *a, **k: dict(body=b"changed"))
    else:
        with store_transaction(service.workspace) as db:
            db.execute("UPDATE conversation_tool_files SET expires=0")
    assert not op("fileClaim", answerHash=_hash(ANSWER)).get("allowed")
