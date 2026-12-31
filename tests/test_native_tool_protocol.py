"""A, I, C and V contract cases against real shared-turn persistence."""
import hashlib
import json
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_decisions, conversations
from agentbridge.core.store_transactions import store_transaction
from tests.support.native_tool_scenarios import OWNER, MODEL, base, workspace, grant_permissions

ROUTE = dict(model=MODEL, protocol="chat", mode="nativeStep")
PROFILE, CATALOG, DETAIL = catalog.PROFILE, catalog.CATALOG, catalog.DETAIL


class Host:
    def __init__(self, lab, monkeypatch, yuque=False):
        self.service, self.cid, self.eid, self.endpoint, self.host, self.token = lab
        self.store = self.service.workspace
        self.rule = dict(subject=OWNER, host=self.host["agentHost"], instance=self.host["hostInstanceId"],
                         version=self.host["hostVersion"], channel="web", **ROUTE, yuque=yuque)
        monkeypatch.setenv(catalog.ROUTES, json.dumps([self.rule]))

    def open(self, message="请查看当前服务支持的业务范围", route=ROUTE, budget=None, *, turn_limits=None, choice=None):
        self.key, self.reply = base._enqueue_and_open(
            self.service, OWNER, self.cid, self.eid, self.endpoint, self.host, self.token, message, tool_route=route, input_budget=budget,
            turn_limits=turn_limits, choice=choice)
        self.attempt = 0
        return self.reply

    def op(self, action, **data):
        return base._host_op(self.service, OWNER, self.token, self.host, self.endpoint, self.key, action, **data)

    def proof(self):
        view = self.reply["toolSession"]
        return dict(turnId=self.reply["turnId"], snapshotId=self.reply["snapshotId"],
                    step=view["step"], attempt=self.attempt, catalogRevision=view["catalogRevision"],
                    payloadDigest=catalog.digest(view), loadedHash=hashlib.sha256(view["system"].encode()).hexdigest())

    def check(self):
        self.attempt += 1
        assert self.op("check", **self.proof()) == {"allowed": True}

    def batch(self, *calls):
        return dict(**self.proof(), batchId=uuid4().hex,
                    calls=[dict(nativeId=uuid4().hex, callId=uuid4().hex, key=key, args=args) for key, args in calls])

    def call(self, *calls):
        self.check()
        self.reply = self.op("toolStep", **self.batch(*calls))
        assert self.reply["mode"] in ("continue", "final_only")
        return [json.loads(r["content"]) for r in self.reply["toolSession"]["groups"][-1]["results"]]

    def finish(self, answer):
        self.check()
        assert self.op("finish", **self.proof(), answer=answer)["allowed"]

    def view(self):
        with self.store._connect() as db:
            routes = conversations.endpoints(db, OWNER)
            return [m["text"] for m in conversations.view(db, OWNER, routes, service=self.service)["messages"]]

    def rows(self, sql):
        with self.store._connect() as db:
            return [dict(r) for r in db.execute(sql)]


@pytest.fixture
def client(tmp_path, monkeypatch):
    with workspace(tmp_path) as lab:
        yield Host(lab, monkeypatch)


@pytest.mark.parametrize("change", [dict(channel="telegram"), dict(subject="other"), dict(instance="other"),
                                    dict(model="fallback"), dict(version="unapproved"), dict(extra=True)])
def test_unapproved_combinations_remain_legacy(client, monkeypatch, change):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([{**client.rule, **change}]))
    opened = client.open()
    assert "toolSession" not in opened and "proposals" not in opened


def test_native_recheck_does_not_compete_for_the_turn_writer(client, monkeypatch):
    from contextlib import contextmanager

    contract = client.service.host_contract
    connect = contract._connect

    @contextmanager
    def fail_fast():
        with connect() as db:
            db.execute("PRAGMA busy_timeout=0")
            yield db

    monkeypatch.setattr(contract, "_connect", fail_fast)
    monkeypatch.setattr(contract, "last_seen_touch_interval_seconds", 0)
    with client.store._connect() as db:
        db.execute("UPDATE agent_host_registrations SET last_seen_at='2000-01-01T00:00:00+00:00'")
    seen = "SELECT last_seen_at FROM agent_host_registrations"
    before = client.rows(seen)
    client.open()
    client.call((PROFILE, {}))
    client.finish("已核对。")
    assert client.rows(seen) == before
    client.service.require_host_registration(
        user_subject=OWNER, agent_host=client.host["agentHost"],
        host_instance_id=client.host["hostInstanceId"], host_version=client.host["hostVersion"],
        minimum_level="L3")
    assert client.rows(seen) != before
    with client.store._connect() as db:
        db.execute("UPDATE agent_host_registrations SET accepted_level='L2'")
    with pytest.raises(PermissionError):
        catalog.verify(client.service, OWNER, client.host, client.token)


def test_catalog_exact_view_and_replay(client):
    opened = client.open()
    assert not {"skillSystem", "media", "proposals", "directReply"}.intersection(opened)
    assert not opened["history"] and not opened["streamable"]
    assert {t["name"] for t in opened["toolSession"]["tools"]} == {
        PROFILE, CATALOG, DETAIL, "discover", "describe", "read_result"}
    for field in ("loadedHash", "payloadDigest", "catalogRevision", "snapshotId"):
        assert not client.op("check", **{**client.proof(), "attempt": 1, field: "tampered"})["allowed"]
    client.check()
    late = client.proof()
    client.check()
    assert not client.op("finish", **late, answer="迟到")["allowed"]
    assert not client.op("propose", **client.proof())["allowed"]
    assert not client.op("finish", answer="越过检查", turnId=late["turnId"], snapshotId=late["snapshotId"])["allowed"]
    item = client.batch((PROFILE, {}), (CATALOG, {}))
    client.reply = result = client.op("toolStep", **item)
    assert result["snapshotId"] != late["snapshotId"]
    for action in ("toolStep", "toolStatus"):
        assert client.op(action, **item) == result
        assert not client.op(action, **{**item, "calls": item["calls"][::-1]})["allowed"]
    assert len(client.rows("SELECT * FROM conversation_tool_calls")) == 2
    assert not client.op("finish", **client.proof(), answer="尚未阅读回执")["allowed"]
    results = result["toolSession"]["groups"][-1]["results"]
    assert [r["nativeId"] for r in results] == [c["nativeId"] for c in item["calls"]]
    assert json.loads(results[0]["content"]) == {"domains": ["业务助手"]}
    item = json.loads(results[1]["content"])["items"][0]
    ok, bad = client.call((DETAIL, dict(skill_id=item["id"])), (DETAIL, dict(skill_id="not-assigned")))
    assert ok["item"] == item and bad == {"status": "invalid_arguments"}
    client.finish("目录核对完成")
    assert "目录核对完成" in client.view()
    assert client.rows("SELECT phase,sealed FROM conversation_tool_runs") == [dict(phase="answered", sealed=None)]


@pytest.mark.parametrize("attack", ["extra", "duplicate", "write", "ref", "schema", "unassigned-domain"])
def test_no_partial_group_execution(client, attack):
    client.open()
    client.check()
    request = client.batch((PROFILE, {}), (CATALOG, {}))
    first, second = request["calls"]
    second.update({
        "extra": {"subject": "other"},
        "duplicate": {"nativeId": first["nativeId"]},
        "write": {"key": "oa_meeting_create_commit"},
        "ref": {"key": "read_result", "args": {"resultRef": "unknown"}},
        "schema": {"args": {"credential": "foreign"}},
        "unassigned-domain": {"key": "yuque_document_search", "args": {"query": "manual"}},
    }[attack])
    assert not client.op("toolStep", **request)["allowed"]
    assert not client.rows("SELECT * FROM conversation_tool_calls")
    assert not client.rows("SELECT * FROM conversation_tool_steps")


@pytest.mark.parametrize("interrupt", ["cancel", "revoke", "unknown", "disable"])
def test_claim_atomic_and_inflight_revocation(client, monkeypatch, interrupt):
    client.open()
    client.check()
    post = client.batch((PROFILE, {}), (CATALOG, {}))
    calls = []

    def execute(*args, wire_args):
        assert args[6] == wire_args == {}
        calls.append(args[5])
        # A fresh connection can acquire the writer while the downstream call waits.
        assert client.op("toolStatus", **post) == {"mode": "waiting"}
        assert client.op("toolStep", **post) == {"mode": "waiting"}
        if interrupt == "cancel":
            assert client.op("toolCancel", **client.proof())["allowed"]
        elif interrupt == "revoke":
            grant_permissions(client.service.user_grants, OWNER, [])
        elif interrupt == "disable":
            monkeypatch.delenv(catalog.ROUTES)
        else:
            raise TimeoutError
        return {"text": "不得外泄"}

    monkeypatch.setattr(catalog, "execute", execute)
    assert client.op("toolStep", **post)["mode"] == "stop"
    assert client.op("toolStep", **post)["mode"] == "stop"
    assert calls == [PROFILE]
    assert client.rows("SELECT state FROM conversation_tool_calls ORDER BY ordinal") == [
        {"state": "unknown"}, {"state": "skipped"}]
    assert client.rows("SELECT phase,sealed FROM conversation_tool_runs") == [dict(phase="stopped", sealed=None)]


def test_no_fixed_discovery_or_generation_count(client):
    client.open()
    for i in range(17):
        client.call(("discover", {"keywords": str(i)}))
        assert client.reply["mode"] == "continue"
    client.call(("discover", {"keywords": "16"}))
    assert client.reply["mode"] == "final_only" and client.reply["toolSession"]["tools"] == []
    client.check()
    assert not client.op("toolStep", **client.batch((PROFILE, {})))["allowed"]
    assert client.op("finish", **client.proof(), answer="没有更多匹配。")["allowed"]


@pytest.mark.parametrize("change", ["grant", "proof", "table", "endpoint", "marker"])
def test_all_derived_answers_require_original_evidence(client, change):
    first = client.open()["turnId"]
    client.call((PROFILE, {}))
    client.finish("本次目录有业务助手")
    followup = client.open("继续核对刚才的范围")
    assert followup["toolSession"]["history"][-1]["answer"] == "本次目录有业务助手"
    client.finish("派生结论")
    assert "派生结论" in client.view()
    assert len(client.rows("SELECT * FROM conversation_dependencies")) == 1
    with store_transaction(client.store) as db:
        original = db.execute("SELECT * FROM conversation_turns WHERE id=?", (first,)).fetchone()
        assert not conversation_decisions.permitted(db, None, original)
        if change == "proof":
            db.execute("DELETE FROM conversation_decisions WHERE turn=?", (first,))
        elif change == "table":
            db.execute("DELETE FROM conversation_tool_runs WHERE turn=?", (first,))
        elif change == "marker":
            db.execute("UPDATE conversation_turn_contexts SET options='{}' WHERE turn=?", (first,))
        elif change == "endpoint":
            conversations.endpoints(db, OWNER)[client.eid]["generation"] = "repaired"
    if change == "grant":
        grant_permissions(client.service.user_grants, OWNER, [])
    assert "本次目录有业务助手" not in client.view() and "派生结论" not in client.view()
    assert client.op("deliver", answerHash=hashlib.sha256("派生结论".encode()).hexdigest()).get("allowed") is not True


def test_roll_back_old_client_and_clear(client, monkeypatch):
    client.open()
    client.call((PROFILE, {}))
    client.finish("目录结论")
    monkeypatch.delenv(catalog.ROUTES)
    opened = client.open("新的普通问题", route=None)
    assert "toolSession" not in opened and opened["history"] == [] and "proposals" not in opened
    assert "目录结论" in client.view()
    with store_transaction(client.store) as db:
        cur = conversations.cursor(db, OWNER)
        conversations.handle_web(db, OWNER, None, None, conversations.endpoints(db, OWNER),
                                 dict(action="clear", conversationId=client.cid, epoch=cur["epoch"],
                                      expectedRevision=cur["revision"], requestKey=uuid4().hex), service=client.service)
    for name in ("runs", "steps", "calls"):
        assert not client.rows(f"SELECT * FROM conversation_tool_{name}")
    assert "目录结论" not in client.view()


@pytest.mark.parametrize("prompt", ["请查询我的待办", "请看上周的泰华日志", "只用本轮文字回答，不要查询其他系统",
                                   "查看可用助手", "登录语雀"])
def test_preserve_preexisting_modes(client, prompt):
    assert "toolSession" not in client.open(prompt)


def test_missing_call_receipt_denies_completed_answer(client):
    client.open()
    client.call((PROFILE, {}))
    client.finish("授权的回答")
    with store_transaction(client.store) as db:
        db.execute("DELETE FROM conversation_tool_calls")
    assert "授权的回答" not in client.view()


def test_unrelated_authorization_change_does_not_hide_plain_chat(client):
    client.open("想一个春天的标题")
    client.finish("春山初醒")
    grant_permissions(client.service.user_grants, OWNER, [])
    assert "春山初醒" in client.view()
    assert not client.rows("SELECT * FROM conversation_tool_runs")
    assert client.open("继续写作", route=None)["history"][-1]["answer"] == "春山初醒"


def test_expired_group_destroys_temporary_view(client):
    client.open()
    client.check()
    request = client.batch((PROFILE, {}))
    with store_transaction(client.store) as db:
        db.execute("UPDATE conversation_turns SET deadline=0")
    assert client.op("toolStep", **request)["mode"] == "stop"
    assert client.rows("SELECT phase,sealed FROM conversation_tool_runs") == [dict(phase="stopped", sealed=None)]


def test_memory_instructions_preserve_native_step_and_permission_checks(client):
    from agentbridge.core import conversation_memory as memory

    def manage(operation, **data):
        with store_transaction(client.store) as db:
            memory.manage(db, OWNER, conversations.endpoints(db, OWNER), {
                "action": "memory", "operation": operation, "data": data, "requestId": uuid4().hex,
                "conversationId": client.cid, "expectedRevision": conversations.cursor(db, OWNER)["revision"],
                "memoryRevision": memory.settings(db, OWNER)["revision"],
            })

    manage("settings", reading=True, writing=True)
    manage("save", scope="account", field="length", value="short", audience="both", days=30)
    reply = client.open()
    assert "skillSystem" not in reply and "本人确认的偏好" in reply["toolSession"]["system"]
    assert "不调用工具" not in reply["toolSession"]["system"]
    client.call((PROFILE, {}))
    client.finish("已查询可用范围。")
