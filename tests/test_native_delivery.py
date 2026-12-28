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
from tests.test_native_cross_endpoint import ENDS, _checked, conversation, _hash
from tests.support.web_items import present, post
from tests.test_native_files import _report, ADDRESS, PERSON, REPORT, ALARM

ANSWER = "已拟好导出提议，请在工作台核对。"
TELEGRAM = "请在工作台核对导出提议，确认后可回原会话领取。"
PROMPT = "请导出 OA 通讯录中姓名包含王的人员"


def _propose(op, view, key, args):
    proof = _checked(op, view)
    batch = dict(**proof, batchId=uuid4().hex, calls=[
        dict(key=key, args=args, nativeId=uuid4().hex, callId=uuid4().hex)])
    reply = op("toolStep", **batch)
    assert reply["mode"] == "continue" and "directReply" not in reply
    assert op("toolStatus", **batch) == reply
    assert op("toolStep", **batch) == reply
    result, = reply["toolSession"]["groups"][-1]["results"]
    assert set(result) == {"nativeId", "content"}
    proposal = json.loads(result["content"])
    assert proposal["status"] == "confirmation_required" and not proposal["executed"]
    return reply


def _authorize(service, op, view, answer, count=1):
    assert op("finish", **_checked(op, view), answer=answer)["allowed"]
    assert not op("fileClaim", answerHash=_hash(answer)).get("allowed")
    with service.workspace._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_tool_files WHERE turn=?", (view["turnId"],)).fetchone()
    items = [body for a, body in present(service, OWNER) if a["kind"] == "confirm" and a["state"] == "waiting"]
    assert len(items) == count
    results = []
    for item in items:
        outcome = post(service, OWNER, item, decision="confirm")
        assert outcome["state"] == "completed", outcome
        results.append(outcome["result"]["result"])
    return results


def _private_receipt(op, answer, message, *, count=1, tails=1):
    proof = dict(answerHash=_hash(answer), presentationVersion=3)
    assert not op("deliver", answerHash=proof["answerHash"], presentationVersion=2, partCount=1)["allowed"]
    display = op("deliver", **proof)
    assert display["allowed"] and display.get("fileCount", 0) == count
    assert len(display["tails"]) == tails and all("工作台" in t and "http" not in t for t in display["tails"])
    digest = _hash("\n\n".join([answer, *display["tails"]]))
    assert display["displayHash"] == digest and display["partCount"] == 1
    receipt = dict(**proof, partCount=1, messageIds=[message], complete=True)
    assert not op("present", **receipt, displayHash=proof["answerHash"])["allowed"]
    assert op("present", **receipt, displayHash=digest)["allowed"]
    assert op("present", **receipt, displayHash=digest)["allowed"]


def _file_control(service):
    (item, body), = [(a, b) for a, b in present(service, OWNER) if a["kind"] == "file"]
    desc, = item["toolFiles"]
    assert "sha256" not in desc
    return dict(body, action="toolFile", id=desc["id"])


def prepare(service, start, monkeypatch, endpoint, prompt=PROMPT):
    rules = [dict(r, oa=True, files=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref=OWNER)
    fake = SimpleNamespace(service=service, sessions={"oa": service.sessions.activate(
        session["session_id"], observed_principal_ref=OWNER)})
    monkeypatch.setattr(service, "invoke", lambda **kw: _report(fake, **kw))
    op, view = start(endpoint, prompt)
    reply = _propose(op, view, ADDRESS, PERSON)
    answer = ANSWER if endpoint.endswith("-web") else TELEGRAM
    result, = _authorize(service, op, reply, answer)
    assert result["delivery"] == "pending"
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
    body = _file_control(service)
    with store_transaction(service.workspace) as db:
        routes = conv.endpoints(db, OWNER)
        result = conv.view(db, OWNER, routes, service=service)
        assert "fixture-body" not in str(result)
        assert not result["messages"][-1].get("toolFiles")
        assert db.execute("SELECT state FROM conversation_tool_files").fetchone()[0] == "ready"
        if endpoint.endswith("-web"):
            def web(**overrides):
                return delivery.workspace(db, service, OWNER, routes, {**body, **overrides})
            with pytest.raises(WorkspaceConflictError):
                web(expectedRevision=-1)
            with pytest.raises(WorkspaceConflictError):
                web(action="toolFileAck", sha256="wrong")
            payload = web()
            _check_file(payload)
            with pytest.raises(WorkspaceConflictError):
                web(action="toolFileAck", sha256="wrong")
            assert web(action="toolFileAck", sha256=payload["sha256"])["received"]
            assert db.execute("SELECT state FROM conversation_tool_files").fetchone()[0] == "received"
        else:
            with pytest.raises(WorkspaceConflictError):
                delivery.workspace(db, service, OWNER, routes, {**body, "proof": "stale"})
            payload = delivery.workspace(db, service, OWNER, routes, body)
            _check_file(payload)
            ack = dict(body, action="toolFileAck", sha256=payload["sha256"])
            assert delivery.workspace(db, service, OWNER, routes, ack)["received"]
            assert db.execute("SELECT state FROM conversation_tool_files").fetchone()[0] == "ready"
    if endpoint.endswith("-web"):
        assert not op("fileClaim", **proof).get("allowed")
        return
    assert not op("fileClaim", **proof).get("allowed")
    _private_receipt(op, answer, 200)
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
    _private_receipt(op, TELEGRAM, 200)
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


@pytest.mark.parametrize("independent", [True, False])
def test_unknown_file_is_never_replayed_or_bypassed_in_ordered_batch(conversation, monkeypatch, independent):
    service, start, _ = conversation
    rules = [dict(r, smartlight=True, files=True, autonomy=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="smartlight", expected_principal_ref=OWNER)
    fake = SimpleNamespace(service=service, sessions={"smartlight": service.sessions.activate(
        session["session_id"], observed_principal_ref=OWNER)})
    monkeypatch.setattr(service, "invoke", lambda **kw: _report(fake, **kw))
    op, view = start("pi-telegram", "请导出最近三天的照明告警，然后导出最近五天的照明告警")
    for period in (3, 5):
        view = _propose(op, view, REPORT, dict(ALARM, last_days=period))
    if not independent:
        # Historical ordered batches predate per-action groups.
        save = delivery.save
        def legacy_save(db, service, row, state):
            for item in state["private"].get("delivery", {}).values():
                item.pop("fileGroup")
            save(db, service, row, state)
        monkeypatch.setattr(delivery, "save", legacy_save)
    answer = "请核对两项提议。"
    results = _authorize(service, op, view, answer, 2)
    assert all(r["delivery"] == "pending" for r in results)
    proof = dict(answerHash=_hash(answer))
    _private_receipt(op, answer, 200, count=2, tails=2)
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
