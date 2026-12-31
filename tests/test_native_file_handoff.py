"""One outbound permit per authorized file. No external chat, model or downstream service."""
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
from threading import Barrier
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentbridge.core import conversation_turns as turns, conversations as conv, workspace_media_delivery as media
from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_delivery as delivery
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.core.store_transactions import store_transaction
from tests.support.native_tool_scenarios import HOSTS, OWNER, base
from tests.support.web_items import present
from tests.test_native_cross_endpoint import _hash, conversation  # noqa: F401
from tests.test_native_delivery import TELEGRAM, _authorize, _private_receipt, _propose, prepare
from tests.test_native_files import ALARM, REPORT, _report


@pytest.fixture(params=HOSTS)
def files(request, conversation, monkeypatch, tmp_path):
    host = request.param
    web, tg = host + "-web", host + "-telegram"
    service, start, _ = conversation
    with service.workspace._connect() as db:
        target = conv.endpoints(db, OWNER)[tg]
    scope = (host, target["instanceId"])
    binding = dict(endpoint_key=target["key"], token_id=target["credential"], _binding_hash="paired")
    monkeypatch.setattr(media, "endpoint_instances", lambda *a: {web: scope, tg: scope})
    monkeypatch.setattr(media.query, "pair", lambda *a: (binding, "pair-proof"))
    monkeypatch.setattr(media.query, "registered", lambda *a: True)
    monkeypatch.setattr(media, "permits_delivery", lambda *a: True)
    op = prepare(service, start, monkeypatch, tg)
    _private_receipt(op, TELEGRAM, 200)
    lab = SimpleNamespace(service=service, start=start, tg=tg, inbox=[])
    args = dict(subject=OWNER, host=host, instance=scope[1], endpoint_key=target["key"],
                token_id=target["credential"])

    def restart():
        fresh = base._service(str(tmp_path))
        tokens = McpIdentityTokenStore(fresh.db_path)
        fresh.set_task_plan_authority_resolver(
            lambda credential, scopes: tokens.resolve_client(credential, required_scopes=scopes))
        lab.service = fresh

    # Retain the sender's original identity while replacing the entire central instance.
    host_call = turns.host_call
    def call(store, subject, token, host, action, data, *, service):
        return host_call(lab.service.workspace, subject, token, host, action, data, service=lab.service)
    monkeypatch.setattr(turns, "host_call", call)

    def direct(action="fileClaim", **extra):
        return op(action, answerHash=_hash(TELEGRAM), **extra)

    def claim():
        return media.claim(lab.service, OWNER, *scope, target["key"], target["credential"], 4, 30)

    def control(job, action, **extra):
        return media.handle(lab.service, **args, action=action, pairing_ref=job["pairingRef"],
                            delivery_id=job["deliveryId"], attempt_count=job["attemptCount"], **extra)

    def receive(payload):
        body = base64.b64decode(payload["contentBase64"], validate=True)
        assert b"fixture-body" in body
        lab.inbox.append(body)
        return 200 + len(lab.inbox)

    def states():
        return [item["deliveryState"] for item, _ in present(lab.service, OWNER) if item["kind"] == "file"]

    def timeout():
        with store_transaction(lab.service.tasks) as db:
            db.execute("UPDATE workspace_media_deliveries SET due='2000-01-01T00:00:00+00:00'")
            db.execute("UPDATE conversation_item_receipts SET updated=0 WHERE kind='file' AND endpoint=?", (tg,))

    lab.restart, lab.direct, lab.claim, lab.control = restart, direct, claim, control
    lab.receive, lab.states, lab.timeout = receive, states, timeout
    return lab


@pytest.mark.parametrize("order", ["direct", "queue", "race"])
def test_only_one_owner_across_restart_and_lost_receipt(files, order):
    f = files
    assert f.states() == ["queued"]
    if order == "race":
        barrier = Barrier(2)
        def run(fn):
            barrier.wait(timeout=5)
            return fn()
        with ThreadPoolExecutor(2) as pool:
            direct, jobs = pool.map(run, [f.direct, f.claim])
    elif order == "direct":
        direct, jobs = f.direct(), f.claim()
        assert direct["allowed"]
    else:
        jobs, direct = f.claim(), f.direct()
        assert jobs
    assert int(direct["allowed"]) + len(jobs) == 1
    assert f.states() == ["claimed"]
    f.restart()
    assert not f.direct()["allowed"] and not f.claim()
    if jobs:
        job, = jobs
        payload = f.control(job, "issue")["resource"]
        assert not f.direct("fileAck", fileId=_fid(f), messageId=201, sha256=payload["sha256"])["allowed"]
        assert f.control(job, "begin")["allowed"]
        assert f.states() == ["sending"]
        f.restart()
        assert not f.control(job, "begin")["allowed"]
        assert not f.direct()["allowed"]
        def ack(message):
            return f.control(job, "ack", outcome="sent", receipt=message)["recorded"]
    else:
        payload = direct["file"]
        def ack(message):
            return f.direct("fileAck", fileId=payload["id"], messageId=message, sha256=payload["sha256"])["allowed"]
    message = f.receive(payload)
    f.timeout()
    f.restart()
    assert not f.claim() and not f.direct()["allowed"]
    assert f.states() == ["unknown"]
    if jobs:
        assert not f.control(job, "ack", outcome="retry_after", retry_after_seconds=1)["recorded"]
        assert not f.control(job, "issue")["available"]
        assert not f.control(job, "begin")["allowed"]
    assert not ack(200)  # The text receipt cannot prove a file arrived.
    assert ack(message) and ack(message) and not ack(message + 1)
    assert f.states() == ["received"]
    assert len(f.inbox) == 1 and not f.claim() and not f.direct()["allowed"]


def _fid(f):
    with f.service.tasks._connect() as db:
        return db.execute("SELECT id FROM conversation_tool_files").fetchone()[0]


@pytest.mark.parametrize("issued", [False, True])
def test_unstarted_lease_recovers_only_in_its_original_queue(files, issued):
    f = files
    old, = f.claim()
    if issued:
        assert f.control(old, "issue")["available"]
    f.timeout()
    f.restart()
    assert not f.direct()["allowed"]
    new, = f.claim()
    assert new["deliveryId"] == old["deliveryId"] and new["attemptCount"] == 2
    assert not f.control(old, "begin")["allowed"]
    assert not f.control(new, "begin")["allowed"]
    payload = f.control(new, "issue")["resource"]
    assert f.control(new, "begin")["allowed"]
    assert f.control(new, "ack", outcome="sent", receipt=f.receive(payload))["recorded"]
    assert f.states() == ["received"] and len(f.inbox) == 1


def test_new_transport_request_does_not_create_a_new_authorization(files, monkeypatch):
    f = files
    job, = f.claim()
    payload = f.control(job, "issue")["resource"]
    assert f.control(job, "begin")["allowed"]
    assert f.control(job, "ack", outcome="delivery_unknown")["recorded"]
    with store_transaction(f.service.tasks) as db:
        db.execute("""INSERT INTO workspace_media_deliveries
            (delivery_id,question_id,dispatch_id,attachment_id,ordinal,item_count,resource_json,state,due)
            SELECT ?,question_id,dispatch_id,attachment_id,ordinal+1,item_count,resource_json,'pending',?
            FROM workspace_media_deliveries""", (uuid4().hex, media.actions._now().isoformat()))
    assert not f.direct()["allowed"] and not f.claim()
    assert f.states() == ["unknown"]
    # A separately confirmed export, even of the same bytes, is independent.
    other = prepare(f.service, f.start, monkeypatch, f.tg)
    _private_receipt(other, TELEGRAM, 210)
    second = other("fileClaim", answerHash=_hash(TELEGRAM))["file"]
    assert second["sha256"] == payload["sha256"]
    assert other("fileAck", answerHash=_hash(TELEGRAM), fileId=second["id"],
                 sha256=second["sha256"], messageId=211)["allowed"]
    assert not f.claim() and not f.direct()["allowed"]


def test_one_confirmed_batch_has_separate_receipts_and_terminal_failure(files, monkeypatch):
    from tests.test_native_cross_endpoint import _step
    from tests.test_native_files import CERT, MANY, _fetch

    f = files
    # Finish the fixture's earlier export before starting a multi-file request.
    initial = f.direct()["file"]
    assert f.direct("fileAck", fileId=initial["id"], messageId=201, sha256=initial["sha256"])["allowed"]
    titles = ["合成专利甲", "合成专利乙"]
    op, view = f.start(f.tg, "请下载 OA 证照" + "、".join(titles))
    session = f.service.sessions.find(user_subject=OWNER, system_id="oa")
    items = [dict(title=title, filename=title + ".pdf", document_type="patent_certificate",
                  _download_reference=dict(resource_id=str(index), filename=title + ".pdf"))
             for index, title in enumerate(titles)]
    raw = f.service._materialize_document_downloads(session=session, result=dict(items=items))
    monkeypatch.setattr(f.service, "invoke", lambda **kw: dict(status="succeeded", result=raw))
    monkeypatch.setattr(f.service, "fetch_document_downloads", _fetch)
    view, found = _step(op, view, CERT, dict(names=titles))
    view = _propose(op, view, MANY, dict(candidateRefs=[item["candidateRef"] for item in found["items"]]))
    _authorize(f.service, op, view, TELEGRAM)
    _private_receipt(op, TELEGRAM, 210, count=2)
    assert f.states() == ["queued", "queued"]
    first, = f.claim()
    payload = f.control(first, "issue")["resource"]
    assert f.control(first, "begin")["allowed"]
    assert f.control(first, "ack", outcome="retry_after", retry_after_seconds=2)["recorded"]
    assert f.states() == ["failed", "queued"]
    second, = f.claim()
    assert first["itemIndex"] == 1 and second["itemIndex"] == 2
    other = f.control(second, "issue")["resource"]
    assert payload["fileName"] != other["fileName"]
    assert f.control(second, "begin")["allowed"]
    assert not f.control(second, "ack", outcome="sent", receipt=201)["recorded"]
    assert f.control(second, "ack", outcome="sent", receipt=211)["recorded"]
    f.timeout()
    f.restart()
    assert not f.claim()
    assert f.states() == ["failed", "received"]


@pytest.mark.parametrize("first", ["direct", "queue"])
def test_upgrade_preserves_an_existing_sender_and_closes_the_other_path(files, first):
    f = files
    if first == "direct":
        payload = f.direct()["file"]
        with store_transaction(f.service.tasks) as db:
            # The old direct permit didn't retire its untouched queue job.
            db.execute("UPDATE workspace_media_deliveries SET state='pending'")
        f.restart()
        assert not f.claim()
        assert f.direct("fileAck", fileId=payload["id"], messageId=f.receive(payload),
                        sha256=payload["sha256"])["allowed"]
    else:
        job, = f.claim()
        payload = f.control(job, "issue")["resource"]
        with store_transaction(f.service.tasks) as db:
            # The old queue sender didn't reserve the corresponding tool file.
            db.execute("UPDATE conversation_tool_files SET state='ready'")
        f.restart()
        assert not f.direct()["allowed"]
        assert f.control(job, "begin")["allowed"]
        assert f.control(job, "ack", outcome="sent", receipt=f.receive(payload))["recorded"]
    assert not f.claim() and not f.direct()["allowed"]
    assert f.states() == ["received"] and len(f.inbox) == 1


@pytest.mark.parametrize("grouping", ["independent", "same", "legacy"])
@pytest.mark.parametrize("claimed", [False, True])
def test_expired_file_blocks_only_its_ordered_group(conversation, monkeypatch, grouping, claimed):
    service, start, _ = conversation
    rules = [dict(r, smartlight=True, files=True, autonomy=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="smartlight", expected_principal_ref=OWNER)
    lab = SimpleNamespace(service=service, sessions={"smartlight": service.sessions.activate(
        session["session_id"], observed_principal_ref=OWNER)})
    monkeypatch.setattr(service, "invoke", lambda **kw: _report(lab, **kw))
    op, view = start("pi-telegram", "请分别导出最近三天和五天的照明告警")
    for period in (3, 5):
        view = _propose(op, view, REPORT, dict(ALARM, last_days=period))

    now, save = time.time(), delivery.save
    groups = []

    def stagger(db, service, row, state):
        for item in state["private"].get("delivery", {}).values():
            if not groups:
                item["expires"] = now + 30
            if grouping == "legacy":
                item.pop("fileGroup")
            elif grouping == "same" and groups:
                item["fileGroup"] = groups[0]
            groups.append(item.get("fileGroup"))
        save(db, service, row, state)

    monkeypatch.setattr(delivery, "save", stagger)
    answer = "请核对两项提议。"
    _authorize(service, op, view, answer, 2)
    _private_receipt(op, answer, 200, count=2, tails=2)
    with service.workspace._connect() as db:
        first, second = db.execute("SELECT id, expires FROM conversation_tool_files ORDER BY ordinal")
        assert first["expires"] < now + 40 < second["expires"]
        assert not db.execute("SELECT 1 FROM workspace_media_deliveries").fetchone()
    proof = dict(answerHash=_hash(answer))
    if claimed:
        earlier = op("fileClaim", **proof)["file"]
        assert earlier["id"] == first["id"]
    monkeypatch.setattr(delivery, "time", SimpleNamespace(time=lambda: now + 40))
    result = op("fileClaim", **proof)
    assert result["allowed"] is (grouping == "independent")
    if result["allowed"]:
        assert result["file"]["id"] == second["id"]
    assert not op("fileClaim", **proof)["allowed"]
    if claimed:
        assert op("fileAck", **proof, fileId=earlier["id"], sha256=earlier["sha256"], messageId=201)["allowed"]
