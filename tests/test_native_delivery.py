"""E04. A file descriptor cannot be spent by a different channel, endpoint or turn."""
import base64
from hashlib import sha256
import json
import os
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_delivery as delivery
from agentbridge.core import conversations as conv
from agentbridge.core.store_transactions import store_transaction
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.support.native_tool_scenarios import OWNER, grant_permissions
from tests.test_native_cross_endpoint import ENDS, _checked, _step, _finish, conversation, _hash
from tests.test_native_files import _report, ADDRESS, PERSON, REPORT, ALARM

ANSWER = "已生成一份文件，等待本人领取。"
TELEGRAM = "OA 通讯录已导出 1 行。本次导出已截断，仅包含部分结果。\n文件将在本条回复后单独发送到本私聊，请以实际收到的附件为准。"
PROMPT = "请导出 OA 通讯录中姓名包含王的人员"


def prepare(service, start, monkeypatch, endpoint, prompt=PROMPT):
    rules = [dict(r, oa=True, files=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref=OWNER)
    fake = SimpleNamespace(service=service, sessions={"oa": service.sessions.activate(
        session["session_id"], observed_principal_ref=OWNER)})
    monkeypatch.setattr(service, "invoke", lambda **kw: _report(fake, **kw))
    op, view = start(endpoint, prompt)
    if endpoint.endswith("-web"):
        reply, output = _step(op, view, ADDRESS, PERSON)
        assert output["delivery"] == "pending"
        _finish(op, reply, ANSWER)
    else:
        proof = _checked(op, view)
        batch = dict(**proof, batchId=uuid4().hex, calls=[
            dict(key=ADDRESS, args=PERSON, nativeId=uuid4().hex, callId=uuid4().hex)])
        reply = op("toolStep", **batch)
        assert reply["mode"] == "direct" and reply["directReply"] == TELEGRAM
        assert op("toolStatus", **batch) == reply
        assert op("toolStep", **batch) == reply
        proof["snapshotId"] = reply["snapshotId"]
        assert not op("finish", **proof, answer=ANSWER)["allowed"]
        assert not op("finish", **proof, answer="已送达")["allowed"]
        assert not op("fileClaim", answerHash=_hash(TELEGRAM)).get("allowed")
        assert op("finish", **proof, answer=TELEGRAM)["allowed"]
    assert "fixture-body" not in str(reply)
    assert "mediaUrl" not in str(reply) and "downloadId" not in str(reply)
    assert not op("fileClaim", answerHash=_hash(ANSWER)).get("allowed")
    return op


def _check_file(file):
    content = base64.b64decode(file["contentBase64"], validate=True)
    assert b"fixture-body" in content
    assert sha256(content).hexdigest() == file["sha256"]


@pytest.mark.parametrize("endpoint", ENDS)
@pytest.mark.parametrize("prompt", [PROMPT, PROMPT + "为 CSV"])
def test_prepared_and_received_are_distinct(conversation, monkeypatch, endpoint, prompt):
    service, start, visible = conversation
    op = prepare(service, start, monkeypatch, endpoint, prompt)
    answer = ANSWER if endpoint.endswith("-web") else TELEGRAM
    assert visible() == [prompt, answer]
    proof = {"answerHash": _hash(answer)}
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
            _check_file(payload)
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
    _check_file(file)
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
    assert op("present", answerHash=_hash(TELEGRAM), messageIds=[200], complete=True,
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
    assert not op("fileClaim", answerHash=_hash(TELEGRAM)).get("allowed")


@pytest.mark.parametrize("connect,independent", [("同时", True), ("然后", False)])
def test_unknown_file_is_never_replayed_or_bypassed_in_ordered_batch(conversation, monkeypatch, connect, independent):
    service, start, _ = conversation
    rules = [dict(r, smartlight=True, files=True, autonomy=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="smartlight", expected_principal_ref=OWNER)
    fake = SimpleNamespace(service=service, sessions={"smartlight": service.sessions.activate(
        session["session_id"], observed_principal_ref=OWNER)})
    monkeypatch.setattr(service, "invoke", lambda **kw: _report(fake, **kw))
    op, view = start("pi-telegram", f"请导出最近三天的照明告警，{connect}导出最近五天的照明告警")
    for period in (3, 5):
        view, result = _step(op, view, REPORT, dict(ALARM, last_days=period))
        assert result["delivery"] == "pending"
    answer = "两份文件已备妥，以收到的附件为准。"
    _finish(op, view, answer)
    proof = dict(answerHash=_hash(answer))
    assert op("deliver", **proof)["fileCount"] == 2
    assert op("present", **proof, messageIds=[200], complete=True, presentationVersion=2, partCount=1)["allowed"]
    first = op("fileClaim", **proof)["file"]
    second = op("fileClaim", **proof)
    assert second["allowed"] is independent
    if independent:
        assert second["file"]["id"] != first["id"]
        assert not op("fileClaim", **proof)["allowed"]
    assert op("fileAck", **proof, fileId=first["id"], sha256=first["sha256"], messageId=201)["allowed"]
    if not independent:
        second = op("fileClaim", **proof)
    assert second["file"]["id"] != first["id"]
    assert not op("fileClaim", **proof)["allowed"]


def test_telegram_summary_requires_current_single_file_and_no_followup():
    item = dict(kind="database", ref="selected", expires=time.time() + 300)
    report = dict(source_id="logs", original_queried_at="2026-12-01T04:00:00+00:00", original_row_count=1,
                  queried_at="2026-12-01T04:00:30+00:00", row_count=3, comparison="changed")
    data = dict(report_id=item["ref"], public=report)
    state = dict(view=dict(prompt="导出 CSV 然后立即领取"), private=dict(
        telegramFiles=True, delivery={"one": item}, resume={"database": {"reports": {"r": data}}}))
    ok = dict(status="succeeded", result=dict(delivery="pending", fileCount=1))
    answer = delivery.telegram_reply(state, [ok])
    assert "12:00:00" in answer and "12:00:30" in answer and "返回 1 行" in answer and "导出 3 行" in answer
    assert "有变化" in answer and "一致" not in answer
    report["comparison"] = "partial"
    assert "无法比较" in delivery.telegram_reply(state, [ok])
    assert delivery.telegram_reply(state, [dict(ok, status="partial")]) is None
    assert delivery.telegram_reply(state, [ok, ok]) is None
    for other in (dict(joined=True), dict(linkPins={"taihua": "pin"}), dict(telegramFiles=False),
                  dict(delivery={}), dict(delivery={"one": item, "two": item}), dict(resume={}),
                  dict(delivery={"one": dict(item, ref="other")}), dict(delivery={"one": dict(item, expires=0)})):
        assert delivery.telegram_reply(dict(state, private={**state["private"], **other}), [ok]) is None
    for prompt in ("分别导出两份 CSV 并领取", "导出 CSV 然后查泰华", "导出 CSV 并总结数据"):
        assert delivery.telegram_reply(dict(state, view=dict(prompt=prompt)), [ok]) is None
    del report["comparison"]
    assert delivery.telegram_reply(state, [ok]) is None
