"""I06 pilot with real central storage and isolated origin host callbacks."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_background as bg, conversation_tool_catalog as catalog
from agentbridge.core import conversations as conv
from agentbridge.core.store_transactions import store_transaction
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.native_tool_scenarios import OWNER, mark_rendered
from tests.test_native_cross_endpoint import ENDS, _checked, _hash, _step, conversation
from tests.test_native_progress import READ, lab


PROMPT = "连续只读分析。允许后台。查智慧照明 RTU 状态列表前 3 页，每页 3 条，只统计返回条数。"


def _start(lab, eid=ENDS[0], prompt=PROMPT):
    service = lab.service
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="smartlight", expected_principal_ref=OWNER)
    service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
    # Background is a frozen RTU example, never entered by interpreting new questions.
    op, opened = lab.issued("foreground", eid, prompt)
    turn = opened["turnId"]
    rule, = (r for r in lab.rules if f"{r['host']}-{r['channel']}" == eid)
    with service.workspace._connect() as db:
        endpoint = conv.endpoints(db, OWNER)[eid]
        row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (turn,)).fetchone()
    permit = bg.Approval(OWNER, eid, catalog.digest(rule), time.time() + 120)
    env = SimpleNamespace(op=op, opened=opened, turn=turn, endpoint=endpoint, row=row,
                          permit=permit, seen=[], lab=lab)

    def send(origin, attempt, take):
        assert origin.turn == turn and origin.subject == OWNER and origin.endpoint == eid
        assert origin.conversation == row["conversation"] and origin.epoch == row["epoch"]
        assert origin.host == row["host"] and origin.instance == row["instance"]
        assert origin.generation == endpoint["generation"] and origin.channel == row["channel"]
        assert origin.task != row["run"]
        text = take()
        with pytest.raises(PermissionError):
            take()
        env.seen.append((origin, text))
        return bg.Receipt(origin, attempt, _hash(text), lab.start.next_message(), True)

    env.worker = bg.Background(service, lambda: env.permit, send)
    return env


def _ack(env):
    if env.row["channel"] == "web":
        mark_rendered(SimpleNamespace(store=env.lab.service.workspace, reply=env.opened))
    else:
        assert env.op("present", answerHash=_hash(env.ack), messageIds=[env.lab.start.next_message()],
                      complete=True, presentationVersion=2, partCount=1)["allowed"]


def _hand(env, *, present=True, size=3):
    env.worker.admit(env.turn, env.opened["snapshotId"])
    env.after, _ = _step(env.op, env.opened, READ, dict(page=1, size=size))
    env.ack = env.worker.handoff(env.turn, env.after["snapshotId"])
    assert "尚未完成，可取消" in env.ack and "X-174" not in env.ack
    assert env.op("deliver", answerHash=_hash(env.ack))["allowed"]
    if present:
        _ack(env)
    return env


def _state(env):
    with env.lab.service.workspace._connect() as db:
        return bg._get(db, env.lab.service, env.turn)[1]


@pytest.mark.parametrize("eid", ENDS)
def test_full_background(lab, eid):
    env = _hand(_start(lab, eid))
    assert env.worker.run(env.turn) == "delivered"
    assert lab.calls == [(eid, p) for p in (1, 2, 3)]
    assert lab.visible() == [PROMPT, env.ack]
    (origin, text), = env.seen
    assert text == "智慧照明 RTU 状态列表前 3 页，每页请求 3 条，实际合计返回 3 条。"
    state = _state(env)
    assert state["phase"] == "delivered" and state["receipt"]["origin"]["task"] == origin.task
    assert "X-174" not in str(state) and "private-marker" not in str(state)
    assert state["completed"] < state["until"] <= state["scope"]["stop"] <= env.row["deadline"]
    with pytest.raises(PermissionError):
        env.worker.run(env.turn)
    with lab.service.workspace._connect() as db:
        assert db.execute("SELECT count(*) FROM conversation_turns").fetchone()[0] == 1
        assert db.execute("SELECT phase,sealed FROM conversation_tool_runs").fetchone()[:] == ("answered", None)


@pytest.mark.parametrize("pages,size", [(2, 1), (10, 50)])
def test_bounded_natural_scope(lab, pages, size):
    prompt = f"请连续只读分析：同意转到后台继续处理，请查询智慧照明rtu状态列表的前{pages}页，每页{size}条，只汇总实际返回的条数！"
    env = _hand(_start(lab, prompt=prompt), size=size)
    assert env.worker.run(env.turn) == "delivered"
    assert lab.calls == [(ENDS[0], p) for p in range(1, pages + 1)]
    assert f"实际合计返回 {pages} 条。" in env.seen[0][1]


@pytest.mark.parametrize("prompt", [
    PROMPT.replace("允许后台。", ""), PROMPT.replace("允许", "禁止"), "复述：" + PROMPT,
    PROMPT + "然后更新备注。", PROMPT.replace("前 3", "前 11"), PROMPT.replace("每页 3", "每页 51"),
    PROMPT.replace("每页 3", "每页 0"), PROMPT.replace("连续只读分析。", ""),
])
def test_reject_implicit_or_expanded_scope(lab, prompt):
    env = _start(lab, prompt=prompt)
    with pytest.raises(PermissionError):
        env.worker.admit(env.turn, env.opened["snapshotId"])
    assert not lab.calls and not _state(env)


@pytest.mark.parametrize("fault", ["late", "first-page", "size", "changed", "running", "unsettled", "mixed"])
def test_only_an_authorized_settled_boundary(lab, fault):
    env = _start(lab)
    if fault != "late":
        env.worker.admit(env.turn, env.opened["snapshotId"])
        with pytest.raises(PermissionError):
            env.worker.admit(env.turn, env.opened["snapshotId"])
    if fault == "mixed":
        calls = [dict(key=READ, args=dict(page=p, size=3), callId=uuid4().hex, nativeId=uuid4().hex) for p in (1, 3)]
        after = env.op("toolStep", **_checked(env.op, env.opened), batchId=uuid4().hex, calls=calls)
    else:
        after, _ = _step(env.op, env.opened, READ, dict(page=2 if fault == "first-page" else 1,
                                                        size=4 if fault == "size" else 3))
    if fault == "late":
        with pytest.raises(PermissionError):
            env.worker.admit(env.turn, after["snapshotId"])
    if fault == "running":
        _checked(env.op, after)
    if fault in ("changed", "unsettled"):
        with store_transaction(lab.service.workspace) as db:
            db.execute("UPDATE conversation_tool_calls SET " + (
                "result_hash='other'" if fault == "changed" else "state='unknown'"))
    with pytest.raises(PermissionError):
        env.worker.handoff(env.turn, after["snapshotId"])
    with pytest.raises(PermissionError):
        env.worker.claim(env.turn)
    assert not env.seen


def test_multi_read_handoff_and_queue_release(lab):
    env = _start(lab, prompt=PROMPT.replace("前 3", "前 4"))
    env.worker.admit(env.turn, env.opened["snapshotId"])
    calls = [dict(key=READ, args=dict(page=p, size=3), callId=uuid4().hex, nativeId=uuid4().hex) for p in (1, 2)]
    after = env.op("toolStep", **_checked(env.op, env.opened), batchId=uuid4().hex, calls=calls)
    env.ack = env.worker.handoff(env.turn, after["snapshotId"])
    assert "前 2 页" in env.ack
    assert env.op("deliver", answerHash=_hash(env.ack))["allowed"]
    _ack(env)
    with pytest.raises(PermissionError):
        env.worker.handoff(env.turn, after["snapshotId"])
    assert not env.op("finish", turnId=env.turn, snapshotId=after["snapshotId"], answer="已完成")["allowed"]
    assert not env.op("check", turnId=env.turn, snapshotId=after["snapshotId"], attempt=2)["allowed"]
    assert not env.op("toolStep", turnId=env.turn, snapshotId=after["snapshotId"], calls=calls)["allowed"]
    # A different host can start a new user request before the job completes.
    _, opened = lab.start(ENDS[-1], "请问现在有哪些可用助手？")
    assert opened["turnId"] != env.turn and len(lab.calls) == 2
    assert env.worker.run(env.turn) == "delivered"
    assert lab.calls == [(ENDS[0], p) for p in (1, 2, 3, 4)]


@pytest.mark.parametrize("eid", ["nanobot-telegram", "pi-web"])
def test_first_receipt_is_mandatory(lab, eid):
    env = _hand(_start(lab, eid), present=False)
    with pytest.raises(PermissionError):
        env.worker.claim(env.turn)
    assert lab.calls == [(eid, 1)] and not env.seen
    _ack(env)
    assert env.worker.run(env.turn) == "delivered"


def _winner(action):
    def enter(_):
        try:
            return action()
        except PermissionError:
            return "rejected"

    with ThreadPoolExecutor(max_workers=2) as pool:
        values = list(pool.map(enter, range(2)))
    assert values.count("rejected") == 1
    return next(value for value in values if value != "rejected")


def test_one_lease_and_one_send_across_workers(lab):
    env = _hand(_start(lab))
    lease = _winner(lambda: env.worker.claim(env.turn))
    assert lease.secret not in repr(lease) and lease.secret not in str(_state(env))
    second = bg.Background(lab.service, env.worker.approval, env.worker.send)
    with pytest.raises(PermissionError):
        second.advance(bg.Lease(env.turn, "wrong"))
    assert second.advance(lease) == "claimed"
    assert second.advance(lease) == "ready"
    _winner(lambda: second.deliver(lease))
    with pytest.raises(PermissionError):
        env.worker.deliver(lease)
    assert len(env.seen) == 1 and len(lab.calls) == 3


def _invalidate(env, monkeypatch, fault):
    service = env.lab.service
    if fault == "revoke":
        grant_permissions(service.user_grants, OWNER, set(PERMISSIONS) - {"smartlight.read"})
    elif fault == "disable":
        monkeypatch.setenv(catalog.ROUTES, json.dumps([]))
    elif fault == "grant":
        env.permit = None
    elif fault == "owner":
        env.permit = replace(env.permit, subject="another")
    elif fault == "route":
        env.permit = replace(env.permit, route_hash="other")
    elif fault == "endpoint":
        env.permit = replace(env.permit, endpoint=ENDS[-1])
    elif fault == "generation":
        env.endpoint["generation"] = uuid4().hex
    elif fault == "expired":
        monkeypatch.setattr(bg, "time", lambda: time.time() + 31)
    elif fault == "cancel":
        with pytest.raises(PermissionError):
            env.worker.cancel(env.turn, "wrong")
        env.worker.cancel(env.turn, env.endpoint["credential"])
    else:
        with store_transaction(service.workspace) as db:
            if fault == "clear":
                cur = conv.cursor(db, OWNER)
                conv.handle_web(db, OWNER, None, None, conv.endpoints(db, OWNER),
                                dict(action="clear", conversationId=env.row["conversation"], epoch=cur["epoch"],
                                     expectedRevision=cur["revision"], requestKey=uuid4().hex), service=service)
            else:
                db.execute({
                    "deadline": "UPDATE conversation_turns SET deadline=0",
                    "extended": "UPDATE conversation_turns SET deadline=deadline+300",
                    "dispatch": "UPDATE agent_host_dispatches SET state='failed'",
                    "evidence": "UPDATE conversation_tool_calls SET result_hash='other'",
                    "archive": "UPDATE conversation_directory SET archived=1",
                    "epoch": "UPDATE conversations SET epoch=epoch+1",
                    "origin": "DELETE FROM conversation_renderings",
                }[fault])


@pytest.mark.parametrize("fault", ["revoke", "disable", "grant", "owner", "route", "endpoint", "generation",
                                   "expired", "cancel", "clear", "deadline", "extended", "dispatch",
                                   "evidence", "archive", "epoch", "origin"])
def test_recheck_each_read(lab, monkeypatch, fault):
    env = _hand(_start(lab, "pi-web"))
    lease = env.worker.claim(env.turn)
    assert env.worker.advance(lease) == "claimed"
    _invalidate(env, monkeypatch, fault)
    with pytest.raises(PermissionError):
        env.worker.advance(lease)
    with pytest.raises(PermissionError):
        env.worker.claim(env.turn)
    assert not env.seen and lab.calls == [("pi-web", 1), ("pi-web", 2)]


@pytest.mark.parametrize("fault", ["lost", "timeout", "cancel", "wrong-page", "unavailable", "login"])
def test_unknown_or_stopped_read_never_replayed(lab, monkeypatch, fault):
    env = _hand(_start(lab))
    lease = env.worker.claim(env.turn)
    invoke = lab.service.invoke

    def interrupted(**kw):
        assert kw["host_run_id"] == _state(env)["scope"]["origin"]["task"] != env.row["run"]
        assert kw["request_id"] == _state(env)["attempt"]
        with pytest.raises(PermissionError):
            env.worker.advance(lease)
        answer = invoke(**kw)
        if fault == "timeout":
            raise TimeoutError
        if fault == "lost":
            return {"status": "unknown"}
        if fault == "wrong-page":
            answer["result"]["page"] = 1
        if fault == "cancel":
            _invalidate(env, monkeypatch, fault)
        if fault == "unavailable":
            return {"status": "failed"}
        if fault == "login":
            return {"status": "requires_user_action", "error": {"code": "LOGIN_REQUIRED"}}
        return answer

    monkeypatch.setattr(lab.service, "invoke", interrupted)
    if fault in ("login", "unavailable"):
        assert env.worker.advance(lease) == "stopped"
        assert _state(env)["reason"] == fault
    else:
        with pytest.raises((TimeoutError, RuntimeError, PermissionError)):
            env.worker.advance(lease)
        assert _state(env)["phase"] == ("cancelled" if fault == "cancel" else "unknown")
    with pytest.raises(PermissionError):
        env.worker.advance(lease)
    with pytest.raises(PermissionError):
        env.worker.run(env.turn)
    assert not env.seen and len(lab.calls) == 2


@pytest.mark.parametrize("fault", ["empty", "lost", "wrong", "id", "partial", "body", "attempt", "no-take",
                                   "cancel", "expired", "clear", "revoke", "disable", "origin"])
def test_only_complete_one_time_original_delivery(lab, monkeypatch, fault):
    env = _hand(_start(lab, "pi-web"))
    lease = env.worker.claim(env.turn)
    assert env.worker.advance(lease) == "claimed"
    assert env.worker.advance(lease) == "ready"
    send = env.worker.send
    intercepted = fault in ("cancel", "expired", "clear", "revoke", "disable", "origin")

    def broken(origin, attempt, take):
        if intercepted:
            _invalidate(env, monkeypatch, fault)
        if fault == "no-take":
            return bg.Receipt(origin, attempt, "invented", 1, True)
        receipt = send(origin, attempt, take)
        if fault == "lost":
            raise TimeoutError
        return {
            "empty": None, "wrong": replace(receipt, origin=replace(origin, endpoint=ENDS[-1])),
            "id": replace(receipt, visible_id=0), "partial": replace(receipt, complete=False),
            "body": replace(receipt, body_hash="wrong"), "attempt": replace(receipt, attempt=uuid4().hex),
        }[fault]

    env.worker.send = broken
    with pytest.raises((TimeoutError, PermissionError)):
        env.worker.deliver(lease)
    with pytest.raises(PermissionError):
        env.worker.deliver(lease)
    with pytest.raises(PermissionError):
        env.worker.run(env.turn)
    assert len(env.seen) == (0 if intercepted or fault == "no-take" else 1) and len(lab.calls) == 3
    if fault not in ("cancel", "clear"):
        assert _state(env)["phase"] == "unknown"


def test_only_origin_can_see_progress_or_cancel(lab):
    env = _hand(_start(lab))
    worker, owner = env.worker, env.endpoint["credential"]
    with pytest.raises(PermissionError):
        worker.status(env.turn, "wrong")
    assert worker.status(env.turn, owner) == dict(phase="queued", pages=3, settled=1, reason=None)
    lease = worker.claim(env.turn)
    worker.advance(lease)
    assert worker.status(env.turn, owner) == dict(phase="claimed", pages=3, settled=2, reason=None)
    worker.cancel(env.turn, owner)
    assert worker.status(env.turn, owner)["phase"] == "cancelled"
    with pytest.raises(PermissionError):
        worker.advance(lease)
    assert len(lab.calls) == 2 and not env.seen


def test_lease_capped_by_original_approval(lab, monkeypatch):
    env = _start(lab, "nanobot-web")
    until = time.time() + 10
    env.permit = replace(env.permit, until=until)
    _hand(env)
    with store_transaction(lab.service.workspace) as db:
        db.execute("UPDATE agent_host_dispatches SET state='completed'")
    lease = env.worker.claim(env.turn)
    assert _state(env)["until"] == _state(env)["scope"]["stop"] == until
    monkeypatch.setattr(bg, "time", lambda: until)
    with pytest.raises(PermissionError):
        env.worker.advance(lease)
    assert len(lab.calls) == 1 and not env.seen


@pytest.mark.parametrize("fault", ["paused", "old-message", "session", "lease"])
def test_origin_scope_and_visible_message_identity(lab, monkeypatch, fault):
    env = _hand(_start(lab, "pi-telegram"))
    lease = env.worker.claim(env.turn)
    assert env.worker.advance(lease) == "claimed"
    assert env.worker.advance(lease) == "ready"
    if fault == "old-message":
        send = env.worker.send
        env.worker.send = lambda *a: replace(send(*a), visible_id=_state(env)["progressMessage"])
    elif fault == "session":
        session = lab.service.sessions.find(user_subject=OWNER, system_id="smartlight")
        lab.service.sessions.mark_expired(session["session_id"])
    elif fault == "lease":
        deadline = _state(env)["until"]
        monkeypatch.setattr(bg, "time", lambda: deadline)
        assert env.worker.status(env.turn, env.endpoint["credential"])["phase"] == "expired"
    else:
        from agentbridge.core.conversation_heads import pause
        with store_transaction(lab.service.workspace) as db:
            pause(db, OWNER, "pi-telegram", True)
    with pytest.raises(PermissionError):
        env.worker.deliver(lease)
    assert len(env.seen) == int(fault == "old-message")
    assert _state(env)["phase"] != "delivered"


def test_lease_lost_mid_query_is_never_reacquired(lab, monkeypatch):
    env = _hand(_start(lab, "openclaw-telegram"))
    lease = env.worker.claim(env.turn)
    invoke = lab.service.invoke

    def crash(**kw):
        invoke(**kw)
        raise SystemExit

    monkeypatch.setattr(lab.service, "invoke", crash)
    with pytest.raises(SystemExit):
        env.worker.advance(lease)
    restarted = bg.Background(lab.service, env.worker.approval, env.worker.send)
    deadline = _state(env)["until"]
    monkeypatch.setattr(bg, "time", lambda: deadline)
    assert restarted.status(env.turn, env.endpoint["credential"])["phase"] == "unknown"
    with pytest.raises(PermissionError):
        restarted.run(env.turn)
    with pytest.raises(PermissionError):
        restarted.advance(lease)
    assert len(lab.calls) == 2 and not env.seen
