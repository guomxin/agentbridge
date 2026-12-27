"""E04. A fresh, authorized report request may cross hosts. Its transport receipt cannot."""
import base64
from contextlib import closing
import csv
from hashlib import sha256
import io
import json
import os
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core import conversation_tool_delivery as delivery
from agentbridge.core import conversations as conv
from agentbridge.core.store_transactions import store_transaction
from agentbridge.database.independent import IndependentDatabase
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.database_fixtures import configured_source
from tests.support.native_tool_scenarios import OWNER, mark_rendered
from tests.test_native_cross_endpoint import ENDS, _checked, _step, _finish, conversation, _hash  # noqa: F401
from tests.test_native_database_tools import _Logs, EXECUTE, SID, STATS
from tests.test_native_reports import CASES, DOWNLOAD, EXPORT, _finish_telegram_csv

QUERY_PROMPT = "查合成日志库 2026 年 8 月 30 日项目工时前十"
QUERY_ANSWER = "数据库返回甲项目 12.5 小时，未关联项目 2 小时。"
EXPORT_PROMPT = "把刚才数据库查询结果按原条件导出为 CSV"
EXPORT_ANSWER = "按原条件重查生成了两行 CSV，两次结果一致。"
FETCH_PROMPT = "领取刚刚生成的 CSV"


@pytest.fixture
def reports(conversation, monkeypatch):
    service, start, _ = conversation
    routes = [dict(r, database=True, reports=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    configured_source(service.home, SID, name="合成日志库")
    db = IndependentDatabase(service.home)
    db.grants.set(OWNER, [STATS, EXPORT], source_id=SID)
    with closing(sqlite3.connect(":memory:")) as conn:
        fixture = _Logs(conn)
        monkeypatch.setattr("agentbridge.database.sources.connect", fixture.connect)
        yield service, start, db, fixture


def _args(cap, args):
    return dict(source_id=SID, capability=cap, arguments=args)


def _end(service, where, op, view, answer, shown=True):
    _finish(op, view, answer)
    if shown:
        if where.endswith("-web"):
            mark_rendered(SimpleNamespace(store=service.workspace, reply=view))
        else:
            assert op("present", answerHash=_hash(answer), messageIds=[125], complete=True,
                      presentationVersion=2, partCount=1)["allowed"]


def _query(reports, source, shown=True):
    service, start, _, _ = reports
    op, view = start(source, QUERY_PROMPT)
    view, query = _step(op, view, EXECUTE, _args(STATS, CASES[STATS]))
    _end(service, source, op, view, QUERY_ANSWER, shown)
    return op, query["queryRef"]


def _export(reports, source, ref, shown=True):
    service, start, _, _ = reports
    op, view = start(source, EXPORT_PROMPT)
    assert ref in view["toolSession"]["system"]
    view, result = _step(op, view, EXECUTE, _args(EXPORT, {"queryRef": ref}))
    assert result["comparison"] == "unchanged"
    _end(service, source, op, view, EXPORT_ANSWER, shown)
    return op, result["reportRef"]


def _attempt(op, view, cap, args):
    checked = _checked(op, view)
    call = dict(key=EXECUTE, nativeId=uuid4().hex, callId=uuid4().hex, args=_args(cap, args))
    return checked, op("toolStep", **checked, batchId=uuid4().hex, calls=[call])


def _receive(service, op, view, where, ref):
    args = {"reportRef": ref}
    if where.endswith("-web"):
        view, delivery_info = _step(op, view, EXECUTE, _args(DOWNLOAD, args))
        assert delivery_info["delivery"] == "pending"
        answer = "文件已备妥，可在当前渠道领取。"
        _end(service, where, op, view, answer)
        assert not op("fileClaim", answerHash=_hash(answer)).get("allowed")
        with store_transaction(service.workspace) as db:
            routes = conv.endpoints(db, OWNER)
            rendered = conv.view(db, OWNER, routes, service=service)
            desc, = rendered["messages"][-1]["toolFiles"]
            body = dict(action="toolFile", id=desc["id"], conversationId=rendered["activeId"],
                        expectedRevision=rendered["revision"])
            result = delivery.workspace(db, service, OWNER, routes, body)
            body.update(action="toolFileAck", sha256=result["sha256"])
            assert delivery.workspace(db, service, OWNER, routes, body)["received"]
    else:
        proof, reply = _attempt(op, view, DOWNLOAD, args)
        _finish_telegram_csv(op, proof, reply)
        ack = dict(answerHash=_hash(reply["directReply"]))
        assert not op("fileClaim", **ack).get("allowed")
        assert op("present", **ack, messageIds=[200], complete=True, presentationVersion=2, partCount=1)["allowed"]
        result = op("fileClaim", **ack)["file"]
        with store_transaction(service.workspace) as db:
            routes = conv.endpoints(db, OWNER)
            cursor = conv.cursor(db, OWNER)
            with pytest.raises(WorkspaceConflictError):
                delivery.workspace(db, service, OWNER, routes, dict(action="toolFile", id=result["id"],
                                   conversationId=cursor["active"], expectedRevision=cursor["revision"]))
        assert not op("fileClaim", **ack).get("allowed")
        assert op("fileAck", **ack, fileId=result["id"], messageId=201, sha256=result["sha256"])["allowed"]
    content = base64.b64decode(result["contentBase64"], validate=True)
    assert sha256(content).hexdigest() == result["sha256"]
    records = list(csv.reader(io.StringIO(content.decode("utf-8-sig"))))
    assert len(records) == 3 and "甲" in records[1] and "12.5" in records[1]


@pytest.mark.parametrize("source", ENDS)
def test_three_host_query_export_then_new_channel_receipt(reports, source):
    service, start, _, db = reports
    names = ["openclaw", "pi", "nanobot"]
    name, channel = source.split("-")
    opposite = "web" if channel == "telegram" else "telegram"
    middle = names[(names.index(name) + 1) % 3] + "-" + opposite
    destination = names[(names.index(name) + 2) % 3] + "-" + channel
    first, query = _query(reports, source)
    second, report = _export(reports, middle, query)
    op, view = start(destination, FETCH_PROMPT)
    assert report in view["toolSession"]["system"] and "report_id" not in str(view)
    _receive(service, op, view, destination, report)
    assert not first("fileClaim", answerHash=_hash(QUERY_ANSWER)).get("allowed")
    assert not second("fileClaim", answerHash=_hash(EXPORT_ANSWER)).get("allowed")
    assert len(db.queries) == 2 and db.queries[0] == db.queries[1]


@pytest.mark.parametrize("stage", ["query", "report"])
@pytest.mark.parametrize("change", ["unseen", "expired", "revoke", "switch"])
def test_original_reference_must_be_current_and_visible(reports, stage, change):
    service, start, db, fixture = reports
    _, ref = _query(reports, "pi-web", shown=stage != "query" or change != "unseen")
    cap, name, prompt = EXPORT, "queryRef", EXPORT_PROMPT
    if stage == "report":
        _, ref = _export(reports, "nanobot-telegram", ref, shown=change != "unseen")
        cap, name, prompt = DOWNLOAD, "reportRef", FETCH_PROMPT
    before = list(fixture.queries)
    if change == "expired":
        with store_transaction(service.workspace) as tx:
            tx.execute("UPDATE conversation_tool_resume SET expires=0")
    if change == "revoke":
        db.grants.set(OWNER, [STATS], source_id=SID)
    op, view = start("openclaw-web", prompt)
    if change != "switch":
        assert ref not in view["toolSession"]["system"]
    else:
        assert ref in view["toolSession"]["system"]
    args = _args(cap, {name: ref})
    if change == "switch":
        args["source_id"] = "different_source"
    call = dict(key=EXECUTE, nativeId=uuid4().hex, callId=uuid4().hex, args=args)
    result = op("toolStep", **_checked(op, view), batchId=uuid4().hex, calls=[call])
    output = json.loads(result["toolSession"]["groups"][-1]["results"][0]["content"])
    assert output["code"] in ("DATABASE_REPORT_REFERENCE_REQUIRED", "DATABASE_CAPABILITY_DENIED")
    assert fixture.queries == before
    with service.workspace._connect() as tx:
        assert not tx.execute("SELECT 1 FROM conversation_tool_files").fetchone()


def _disable_origin(monkeypatch):
    routes = json.loads(os.environ[catalog.ROUTES])
    for route in routes:
        if (route["host"], route["channel"]) == ("pi", "web"):
            route["reports"] = False
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))


def test_cross_channel_reference_requires_origin_route(reports, monkeypatch):
    _, start, _, fixture = reports
    _, ref = _query(reports, "pi-web")
    _disable_origin(monkeypatch)
    op, view = start("nanobot-telegram", EXPORT_PROMPT)
    assert ref not in view["toolSession"]["system"]
    _, rejected = _attempt(op, view, EXPORT, {"queryRef": ref})
    assert "DATABASE_REPORT_REFERENCE_REQUIRED" in str(rejected)
    assert len(fixture.queries) == 1


@pytest.mark.parametrize("phase", ["in_progress", "collect", "delivery"])
def test_origin_route_rechecked_before_every_new_use(reports, monkeypatch, phase):
    service, start, _, fixture = reports
    _, ref = _query(reports, "pi-web")
    if phase == "in_progress":
        op, view = start("nanobot-telegram", EXPORT_PROMPT)
        assert ref in view["toolSession"]["system"]
        proof = _checked(op, view)
        _disable_origin(monkeypatch)
        request = dict(key=EXECUTE, nativeId=uuid4().hex, callId=uuid4().hex,
                       args=_args(EXPORT, {"queryRef": ref}))
        assert op("toolStep", **proof, calls=[request], batchId=uuid4().hex)["mode"] == "stop"
        assert len(fixture.queries) == 1
        return
    _, report = _export(reports, "nanobot-telegram", ref)
    if phase == "collect":
        _disable_origin(monkeypatch)
        op, view = start("openclaw-web", FETCH_PROMPT)
        assert report not in view["toolSession"]["system"]
        _, rejected = _attempt(op, view, DOWNLOAD, {"reportRef": report})
        assert "DATABASE_REPORT_REFERENCE_REQUIRED" in str(rejected)
    else:
        op, view = start("openclaw-web", FETCH_PROMPT)
        view, _ = _step(op, view, EXECUTE, _args(DOWNLOAD, {"reportRef": report}))
        _end(service, "openclaw-web", op, view, "已准备好文件。")
        with store_transaction(service.workspace) as db:
            routes = conv.endpoints(db, OWNER)
            rendered = conv.view(db, OWNER, routes, service=service)
            desc, = rendered["messages"][-1]["toolFiles"]
            body = dict(action="toolFile", id=desc["id"], conversationId=rendered["activeId"],
                        expectedRevision=rendered["revision"])
            _disable_origin(monkeypatch)
            with pytest.raises(WorkspaceConflictError):
                delivery.workspace(db, service, OWNER, routes, body)
            assert db.execute("SELECT state FROM conversation_tool_files").fetchone()[0] == "ready"
    assert len(fixture.queries) == 2


@pytest.mark.parametrize("destination", ["pi-web", "nanobot-web", "pi-telegram"])
def test_pre_upgrade_references_stay_local(reports, destination):
    from agentbridge.core import conversation_tool_store as receipts
    service, start, _, fixture = reports
    _, ref = _query(reports, "pi-web")
    with store_transaction(service.workspace) as db:
        record = db.execute("SELECT * FROM conversation_tool_resume").fetchone()
        context = "resume/" + record["turn"]
        old = receipts.unseal(service, dict(turn=context, sealed=record["sealed"]))
        assert old.pop("reportOrigins")
        db.execute("UPDATE conversation_tool_resume SET sealed=? WHERE turn=?",
                   (receipts.seal(service, context, old), record["turn"]))
    op, view = start(destination, EXPORT_PROMPT)
    if destination == "pi-web":
        assert ref in view["toolSession"]["system"]
        _, exported = _step(op, view, EXECUTE, _args(EXPORT, {"queryRef": ref}))
        assert exported["comparison"] == "unchanged" and len(fixture.queries) == 2
    else:
        assert ref not in view["toolSession"]["system"]
        _, rejected = _attempt(op, view, EXPORT, {"queryRef": ref})
        assert "DATABASE_REPORT_REFERENCE_REQUIRED" in str(rejected) and len(fixture.queries) == 1
