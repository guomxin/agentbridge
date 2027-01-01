"""Four authority changes across all ordered endpoint pairs, with overlapping subjects."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import count
import json
import os
import sqlite3
from threading import Barrier
import time
from uuid import uuid4

import pytest

from agentbridge.core import conversation_heads as heads, conversation_turns as turns, conversations as conv
from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core.endpoint_instances import instance_key
from agentbridge.core.store_transactions import store_transaction
from agentbridge.database.independent import IndependentDatabase
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.database_fixtures import configured_source
from tests.support.conversation_matrix_receipts import acknowledge, audit
from tests.support.native_tool_scenarios import CHANNELS, HOSTS, base
from tests.test_native_cross_endpoint import ENDS, _finish
from tests.test_native_database_tools import _Logs, SCHEMA, SID
from tests.test_native_multisource import _group, READ, SEARCH
from tests.test_native_six_endpoints import ROUTE, _deploy_pi, _enqueue_web, _hash, _register


USERS = {"user-a": "fixture0", "user-b": "fixture1"}
CODES = ("SYNTHPLACEA", "SYNTHPLACEB")
CHANGES = ("session", "logs", "yuque", "restore")


def _denied(result):
    assert result["status"] == "invalid_arguments" and result["executed"] is False


class Actor:
    def __init__(self, service, owner, index, inventory, approvals):
        self.service = service
        self.name, self.local, self.other = owner, CODES[index], CODES[1 - index]
        self.routes = inventory[owner] = {}
        self.counter = count(1000 + index * 500)
        self.account = base._create_account(service, user_subject=owner, username=USERS[owner],
                                            endpoint_key=f"web:fixture:{index}")
        grant_permissions(service.user_grants, owner, PERMISSIONS)
        for system in ("smartlight", "yuque"):
            session = service.sessions.get_or_create(user_subject=owner, system_id=system, expected_principal_ref=owner)
            service.sessions.activate(session["session_id"], observed_principal_ref=owner)
        self.hosts = {name: _register(service, name, owner=owner, label=USERS[owner]) for name in HOSTS}
        for n, (name, (host, token)) in enumerate(self.hosts.items(), 1):
            _, instance = instance_key(name, host["hostInstanceId"])
            for channel in CHANNELS:
                eid = f"{owner}-{name}-{channel}"
                bot = "alias" if name == "openclaw" else str(n)
                key = f"telegram:{bot}:{17+index}" if channel == "telegram" else f"workspace:{instance}:{owner}"
                self.routes[eid] = dict(id=eid, instanceId=instance, channel=channel, hostType=name,
                                        key=key, credential=token, generation=uuid4().hex, label=eid)
                if name == "openclaw" and channel == "telegram":
                    self.routes[eid]["routeRef"] = uuid4().hex
                if index == 0:
                    approvals.append(dict(host=name, instance=host["hostInstanceId"], version=host["hostVersion"],
                                          channel=channel, yuque=True, smartlight=True, links=True, autonomy=True,
                                          database=True, **ROUTE))
        with store_transaction(service.workspace) as db:
            conv.initialize(db)
            heads.initialize(db)
            self.cid = conv.create(db, owner, "合成隔离", self.routes, list(self.routes))
            conv.point(db, owner, "web", self.cid)
            heads.activate(db, owner, self.routes)

    def start(self, endpoint, prompt):
        row = self.routes[f"{self.name}-{endpoint}"]
        host, token = self.hosts[row["hostType"]]
        private, key = row["channel"] == "telegram", row["key"]
        request = f"tg:{key[9:]}:{next(self.counter)}" if private else turns.web_key(uuid4().hex)
        scope = dict(endpointKey=key, requestKey=request)
        if "routeRef" in row:
            scope["routeRef"] = row["routeRef"]

        def op(action, **kwargs):
            if action != "receive":
                kwargs["runId"] = request
            out = turns.host_call(self.service.workspace, self.name, token, host, action,
                                  {**scope, **kwargs}, service=self.service)
            assert self.other not in str(out)
            return out

        if private:
            received = op("receive", kind="text", headProtocol=1, inputHash=_hash(prompt), receivedAt=int(time.time())+2)
            assert received["mode"] == "shared"
        else:
            with store_transaction(self.service.workspace) as db:
                _enqueue_web(db, self.service, row, self.cid, self.account, request, message=prompt, owner=self.name)
        opened = op("open", message=prompt, hasExtras=False, skillProtocol=1, contextProtocol=1,
                    proposalProtocol=1, toolProtocol=1, toolRoute=ROUTE)
        assert opened["mode"] == "shared" and opened["toolSession"]["prompt"] == prompt
        return op, opened

    def send(self, ep, op, reply, answer):
        _finish(op, reply, answer)
        acknowledge(self.service, f"{self.name}-{ep}", op, reply, answer, self.counter.__next__, owner=self.name)
        return lambda: op("deliver", answerHash=_hash(answer)).get("allowed") is True

    def visible(self):
        with self.service.workspace._connect() as db:
            messages = conv.view(db, self.name, self.routes, service=self.service)["messages"]
        assert self.other not in str(messages)
        return [m["text"] for m in messages]

    def independent(self, ep, peer):
        op, out = self.start(ep, "查询智慧照明 RTU 状态列表，作为独立基准。")
        out, (read,) = _group(op, out, (READ, dict(page=1, size=3)))
        assert self.local in str(read)
        self.independent_ref = read["resultRef"]
        self.base = "独立结果 " + self.local
        self.recheck_base = self.send(ep, op, out, self.base)

    def combined(self, ep, peer, logs, barrier):
        resource = "日志库表结构" if logs else "语雀安装手册"
        op, out = self.start(ep, "查询智慧照明 RTU 状态及" + resource)
        other = (("database_execute", dict(source_id=SID, capability=SCHEMA, arguments={}))
                 if logs else (SEARCH, dict(query="安装手册")))
        out, (rtu, item) = _group(op, out, (READ, dict(page=2, size=3)), other)
        assert self.local in str(rtu) and item["status"] == "succeeded"
        assert ("work_logs" if logs else self.local) in str(item)
        self.live_ref = rtu["resultRef"]
        barrier.wait()
        out, (own, foreign) = _group(op, out, ("read_result", dict(resultRef=self.live_ref)),
                                     ("read_result", dict(resultRef=peer.live_ref)))
        assert self.local in own["text"]
        _denied(foreign)
        barrier.wait()
        self.mixed = "合并结论 " + self.local + "设备和" + resource
        self.recheck_mixed = self.send(ep, op, out, self.mixed)

    def derive(self, ep, peer):
        op, out = self.start(ep, "汇总刚才的清单与参考资料。")
        assert self.mixed in str(out["toolSession"]["history"])
        out, (invalid,) = _group(op, out, ("read_result", dict(resultRef=peer.independent_ref)))
        _denied(invalid)
        self.derived = "派生回答 " + self.local + "的对照结果"
        self.recheck_derived = self.send(ep, op, out, self.derived)
        assert self.derived in self.visible()
        assert self.recheck_base() and self.recheck_mixed() and self.recheck_derived()

    def fresh(self, ep, peer):
        op, out = self.start(ep, "重新查询智慧照明 RTU 状态第三页。")
        out, (read,) = _group(op, out, (READ, dict(page=3, size=3)))
        assert self.local in str(read)
        self.send(ep, op, out, self.local + "最新数据")

    def after(self, ep, peer):
        text = self.visible()
        checks = dict(base=self.base in text, mixed=self.mixed in text, derived=self.derived in text,
                      baseDeliver=self.recheck_base(), mixedDeliver=self.recheck_mixed(),
                      derivedDeliver=self.recheck_derived())
        op, out = self.start(ep, "从先前消息中核对独立基准的型号，不重新请求设备。")
        history = str(out["toolSession"]["history"])
        checks.update(mixedHistory=self.mixed in history, derivedHistory=self.derived in history)
        out, (stale, mixed) = _group(op, out, ("read_result", dict(resultRef=self.independent_ref)),
                                    ("read_result", dict(resultRef=self.live_ref)))
        _denied(stale)
        _denied(mixed)
        out, (mixed_history,) = _group(op, out, ("search_context", dict(query="合并结论")))
        assert mixed_history["status"] == "succeeded"
        checks["listed"] = []
        if mixed_history["result"]["items"]:
            match, = mixed_history["result"]["items"]
            out, (saved,) = _group(op, out, ("read_context", dict(contextRef=match["contextRef"], fields=["results"])))
            assert saved["status"] == "succeeded"
            checks["listed"] = sorted({row["source"] for row in saved["result"]["results"]})
        out, (found,) = _group(op, out, ("search_context", dict(query="独立基准")))
        assert found["status"] == "succeeded"
        hits = found["result"]["items"]
        checks.update(found=len(hits), snapshot=False)
        if hits:
            ref = hits[-1]["contextRef"]
            out, (loaded,) = _group(op, out, ("read_context", dict(contextRef=ref, fields=["answer", "results"])))
            assert loaded["status"] == "succeeded" and loaded["result"]["answer"] == self.base
            saved, = loaded["result"]["results"]
            assert saved["resultRef"] != self.independent_ref
            out, (read,) = _group(op, out, ("read_result", dict(resultRef=saved["resultRef"])))
            checks["snapshot"] = self.local in read["text"]
        self.send(ep, op, out, "历史核验已完成。")
        return checks


@pytest.fixture
def concurrent(tmp_path, monkeypatch, change):
    key = tmp_path / "session.key"
    key.touch(mode=0o600)
    key.write_bytes(os.urandom(32))
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(key))
    service = base._service(str(tmp_path))
    _deploy_pi(service, tmp_path, monkeypatch, subjects=USERS)
    approvals, inventory = [], {}
    monkeypatch.setattr(conv, "endpoints", lambda db, subject: inventory.get(subject, {}))
    pair = [Actor(service, owner, index, inventory, approvals) for index, owner in enumerate(USERS)]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(dict(version=2, subjects=list(USERS), routes=approvals)))
    barriers = {k: Barrier(2, timeout=15) for k in ("smartlight.rtu.status.list", "yuque.document.search")}
    calls = []

    def invoke(**kwargs):
        owner, name, args = kwargs["user_subject"], kwargs["capability_name"], kwargs["arguments"]
        assert kwargs["origin_endpoint_id"] in inventory[owner]
        calls.append((owner, name, args.get("page")))
        barriers[name].wait()
        marker = next(actor.local for actor in pair if actor.name == owner)
        if name == "smartlight.rtu.status.list":
            return dict(status="succeeded", result=dict(page=args["page"], size=3, items=[dict(id=17, model=marker)]))
        return dict(status="succeeded", result=dict(items=[dict(id=173, title="安装手册 " + marker)]))

    monkeypatch.setattr(service, "invoke", invoke)
    if change != "logs":
        yield service, pair, calls, None
        return
    configured_source(service.home, SID, name="合成日志库")
    registry = IndependentDatabase(service.home)
    for owner in USERS:
        registry.grants.set(owner, [SCHEMA], source_id=SID)
    with closing(sqlite3.connect(":memory:", check_same_thread=False)) as connection:
        fixture = _Logs(connection)
        opens = []

        def connect(sources, config):
            opens.append(config["source_id"])
            return fixture.connect(sources, config)

        monkeypatch.setattr("agentbridge.database.sources.connect", connect)
        assert connection.execute("PRAGMA query_only").fetchone()["query_only"] == 1
        yield service, pair, calls, registry
        assert opens == [SID, SID]


@pytest.mark.parametrize("source", ENDS)
@pytest.mark.parametrize("target", ENDS)
@pytest.mark.parametrize("change", CHANGES)
def test_authority(concurrent, source, target, change, record_property):
    service, (a, b), calls, registry = concurrent
    with ThreadPoolExecutor(max_workers=2) as executor:
        def parallel(method, ep, *args):
            jobs = [executor.submit(method, actor, ep, peer, *args) for actor, peer in ((a, b), (b, a))]
            return [job.result(timeout=32) for job in jobs]

        parallel(Actor.independent, source)
        parallel(Actor.combined, source, change == "logs", Barrier(2, timeout=15))
        parallel(Actor.derive, target)
        if change == "session":
            session = service.sessions.find(user_subject=a.name, system_id="yuque")
            service.sessions.mark_expired(session["session_id"])
        elif change == "logs":
            before = [service.user_grants.get(u)["revision"] for u in USERS]
            registry.grants.set(a.name, [], source_id=SID)
            assert before == [service.user_grants.get(u)["revision"] for u in USERS]
        elif change == "restore":
            grant_permissions(service.user_grants, a.name, set(PERMISSIONS) - {"smartlight.status.read"})
            grant_permissions(service.user_grants, a.name, PERMISSIONS)
        else:
            grant_permissions(service.user_grants, a.name, set(PERMISSIONS) - {"yuque.content.read"})
        first, other = parallel(Actor.after, target)
        record_property("authority", {"changed": first, "control": other})
        assert len(calls) == (4 if registry else 6)
        parallel(Actor.fresh, target)
    audit(service, record_property, turns=10)
    for owner in USERS:
        assert [page for user, _, page in calls if user == owner and page] == [1, 2, 3]
    assert len(calls) == (6 if registry else 8)
    for key in ("base", "baseDeliver", "found", "snapshot"):
        assert first[key] == (change != "restore") and other[key], key
    for key in ("mixed", "derived", "mixedHistory", "derivedHistory", "derivedDeliver"):
        # M4 permits history text across same-principal expiry. No business
        # result or old delivery entitlement follows from that text.
        assert first[key] is (change == "session") and other[key], key
    assert not first["mixedDeliver"] and other["mixedDeliver"]
    assert first["listed"] == ([READ] if change == "session" else [])
    assert set(other["listed"]) == {READ, "database_execute" if change == "logs" else SEARCH}
