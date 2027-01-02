"""Regression tests for Batch 1 M1 (budget/folding/oscillation/step-cap) and M2 (sanitized live SSE progress & timeout text)."""
from datetime import datetime, timezone
import json
import os
import time
from uuid import uuid4

import pytest

from agentbridge.core import (
    conversation_tool_catalog as catalog,
    conversation_tools as ctools,
    conversation_turns as turns,
)
from agentbridge.core.store_transactions import store_transaction
from tests.support.native_tool_scenarios import OWNER
from tests.test_native_cross_endpoint import _checked, _finish, conversation
from tests.test_native_multisource import _group
from tests.test_native_parity import (
    CAPABILITIES,
    PERMISSIONS,
    IndependentDatabase,
    _bind_tasks,
    base,
    grant_permissions,
)


def _enable_all_routes(monkeypatch):
    routes = [dict(r, autonomy=True, **dict.fromkeys(catalog.SWITCHES, True))
              for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))


def test_m1_full_catalog_budget_headroom_and_multi_step_describe(conversation, monkeypatch):
    service, start_turn, _ = conversation
    _enable_all_routes(monkeypatch)
    with base.scenario(service, OWNER, expanded=True) as scenario:
        scenario.select({})
        grant_permissions(service.user_grants, OWNER, PERMISSIONS)
        for sys_id in ("oa", "yuque", "taihua", "smartlight"):
            s = service.sessions.get_or_create(user_subject=OWNER, system_id=sys_id, expected_principal_ref=OWNER)
            service.sessions.activate(s["session_id"], observed_principal_ref=OWNER)
        IndependentDatabase(service.home).grants.set(OWNER, list(CAPABILITIES), source_id=base.SOURCE)
        _bind_tasks(service, monkeypatch)

        op, opened = start_turn("openclaw-web", "先查待办和四系统概况", capture_open=True)
        first = opened["toolSession"]
        tools_bytes = len(catalog.encode(first["tools"]))
        view_bytes = len(catalog.encode(first))
        names = {t["name"] for t in first["tools"]}

        assert tools_bytes <= ctools.TOOLS_CAP + 1024
        assert 88_000 - view_bytes >= 30_000
        assert {"oa_workflow_pending_list", "yuque_public_books_list", "taihua_work_log_my_list",
                "smartlight_runtime_overview", "discover", "describe", "read_result"} <= names
        assert "oa_leave_approval_prepare" not in names

        opened, (found,) = _group(op, opened, ("discover", {"domain": "authoring"}))
        if "text" in found:
            text = found["text"]
            while found.get("nextOffset"):
                opened, (found,) = _group(op, opened, ("read_result", {
                    "resultRef": found["resultRef"], "offset": found["nextOffset"],
                }))
                text += found["text"]
            found = json.loads(text)
        items = (found.get("result") or found).get("items") or []
        authoring_keys = [i["name"] for i in items if i["name"] not in names]
        assert len(authoring_keys) >= 2
        key_a, key_b = authoring_keys[0], authoring_keys[1]
        opened, _ = _group(op, opened, ("describe", {"keys": [key_a]}))
        assert key_a in {t["name"] for t in opened["toolSession"]["tools"]}
        opened, _ = _group(op, opened, ("describe", {"keys": [key_b]}))
        final_names = {t["name"] for t in opened["toolSession"]["tools"]}
        assert {key_a, key_b} <= final_names
        from agentbridge.core import conversation_tool_store as store
        with service.tasks._connect() as db:
            index = store.unseal(service, store.run(db, opened["turnId"]))["index"]
        for domain in ("oa", "authoring", "plans"):
            keys = [k for k in index if catalog.domain(k) == domain]
            assert keys
            opened, _ = _group(op, opened, ("describe", {"keys": keys}))
            session = opened["toolSession"]
            shown = {t["name"] for t in session["tools"]}
            assert keys[0] in shown and catalog.NAVIGATION <= shown
            assert len(catalog.encode(session)) <= 88000 and len(shown) <= 128
        # Exercise the real catalog response (items, without a status field).
        for keys in (list(index), list(reversed(index))):
            opened, (page,) = _group(op, opened, ("describe", {"keys": keys}))
            session = opened["toolSession"]
            missing = [k for k in keys if k not in {t["name"] for t in session["tools"]}]
            assert missing and page["notLoaded"] == missing
            assert "分批" in page["hint"] and page["nextOffset"]
            assert len(catalog.encode(session)) <= 88000
        # A short inline response has the same contract as a paged one.
        initial = ctools._initial_catalog
        monkeypatch.setattr(ctools, "_initial_catalog", lambda view, budget, *, pin: initial(view, 8192, pin=pin))
        key = next(k for k in index if k not in {t["name"] for t in opened["toolSession"]["tools"]})
        opened, (inline,) = _group(op, opened, ("describe", {"keys": [key]}))
        assert inline["notLoaded"] == [key] and inline["items"][0]["name"] == key
        monkeypatch.setattr(ctools, "_initial_catalog", initial)
        opened, (loaded,) = _group(op, opened, ("describe", {"keys": [key]}))
        assert "notLoaded" not in loaded and key in {t["name"] for t in opened["toolSession"]["tools"]}
        _finish(op, opened, "已完成检查。")


def test_m1_folding_keeps_result_ref_and_cycle_guard_stops_oscillation(conversation, monkeypatch):
    service, start_turn, _ = conversation
    _enable_all_routes(monkeypatch)
    for sys_id in ("oa", "yuque", "taihua", "smartlight"):
        s = service.sessions.get_or_create(user_subject=OWNER, system_id=sys_id, expected_principal_ref=OWNER)
        service.sessions.activate(s["session_id"], observed_principal_ref=OWNER)

    big_rows = [{"id": f"r-{i}", "name": f"设备-{i}", "note": "详情描述" * 20} for i in range(45)]

    def invoke(**kw):
        cap = kw["capability_name"]
        if cap == "smartlight.rtu.status.list":
            return dict(status="succeeded", result=dict(page=1, size=45, items=big_rows))
        return dict(status="succeeded", result=dict(items=[dict(id=1, title="条目1")]))

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start_turn("nanobot-web", "查看照明设备状态并分析", capture_open=True)

    initial = {t["name"] for t in view["toolSession"]["tools"]}
    assert "oa_business_trip_prepare" in initial and "analyze_results" not in initial
    view, (res1,) = _group(op, view, ("smartlight_rtu_status_list", {}))
    assert "resultRef" in res1
    assert "analyze_results" in {t["name"] for t in view["toolSession"]["tools"]}
    ref1 = res1["resultRef"]

    synthetic_view = {
        "version": 1, "step": 3, "catalogRevision": "rev", "system": "sys", "prompt": "p",
        "history": [], "tools": [],
        "groups": [
            {"calls": [{"nativeId": "c1", "key": "smartlight_rtu_status_list", "args": {}}],
             "results": [{"nativeId": "c1", "content": json.dumps({"status": "succeeded", "resultRef": ref1,
                                                                   "returnedItemCount": 45, "data": "x" * 2500})}]},
            {"calls": [{"nativeId": "c2", "key": "read_result", "args": {"resultRef": ref1}}],
             "results": [{"nativeId": "c2", "content": json.dumps({"status": "succeeded", "text": "y" * 800})}]},
        ],
    }
    synthetic_state = {"route": {"autonomy": True}, "refs": {}}
    ctools._fit(synthetic_view, 2200, state=synthetic_state)
    assert len(synthetic_view["groups"]) == 2
    folded = json.loads(synthetic_view["groups"][0]["results"][0]["content"])
    assert folded["folded"] is True and folded["resultRef"] == ref1 and folded["returnedItemCount"] == 45

    view, _ = _group(op, view, ("read_result", {"resultRef": ref1, "offset": 0}))
    view, _ = _group(op, view, ("smartlight_rtu_status_list", {}))
    assert "不要重复调用相同查询" in view["toolSession"]["system"]
    view, _ = _group(op, view, ("read_result", {"resultRef": ref1, "offset": 0}))
    view, _ = _group(op, view, ("smartlight_rtu_status_list", {}))
    view, _ = _group(op, view, ("read_result", {"resultRef": ref1, "offset": 0}))
    final_call = [dict(key="smartlight_rtu_status_list", args={}, nativeId=uuid4().hex, callId=uuid4().hex)]
    final_reply = op("toolStep", **_checked(op, view), batchId=uuid4().hex, calls=final_call)
    assert final_reply["mode"] == "final_only"
    assert final_reply["toolSession"]["tools"] == []
    assert "已停止继续调用" in final_reply["toolSession"]["system"]


def test_interleaved_new_pages_reset_cycle_guard(conversation, monkeypatch):
    service, start_turn, _ = conversation
    _enable_all_routes(monkeypatch)
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="smartlight", expected_principal_ref=OWNER)
    service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
    monkeypatch.setattr(service, "invoke", lambda **kw: dict(status="succeeded", result=dict(
        page=kw["arguments"]["page"], size=20, items=[dict(name="设备-" + str(kw["arguments"]["page"]))])))
    op, opened = start_turn("nanobot-web", "翻页核对设备", capture_open=True)
    for n in (1, 2, 1, 3, 2, 4, 3):
        opened, (result,) = _group(op, opened, ("smartlight_rtu_status_list", {"page": n}))
        assert result["status"] == "succeeded"
    _finish(op, opened, "核对四页")


@pytest.mark.parametrize("stale", [False, True])
def test_m1_max_autonomous_steps_forces_final_only(conversation, monkeypatch, stale):
    service, start_turn, _ = conversation
    _enable_all_routes(monkeypatch)
    for sys_id in ("yuque", "smartlight"):
        s = service.sessions.get_or_create(user_subject=OWNER, system_id=sys_id, expected_principal_ref=OWNER)
        service.sessions.activate(s["session_id"], observed_principal_ref=OWNER)
    monkeypatch.setattr(ctools, "MAX_AUTONOMOUS_STEPS", 2)
    monkeypatch.setattr(service, "invoke", lambda **kw: dict(status="succeeded", result=dict(items=[])))
    op, view = start_turn("openclaw-web", "查一下语雀和照明", capture_open=True)
    view, _ = _group(op, view, ("yuque_public_books_list", {}))
    assert view["mode"] == "continue"
    call2 = [dict(key="smartlight_alarm_list", args={}, nativeId=uuid4().hex, callId=uuid4().hex)]
    reply2 = op("toolStep", **_checked(op, view), batchId=uuid4().hex, calls=call2)
    assert reply2["mode"] == "final_only"
    assert reply2["toolSession"]["tools"] == []
    assert "查询步骤上限" in reply2["toolSession"]["system"]
    from agentbridge.workspace.ephemeral_deltas import _EphemeralDeltaHub
    hub = service.workspace.provisional_deltas = _EphemeralDeltaHub()
    proof = _checked(op, reply2)
    with service.workspace._connect() as db:
        dispatch = db.execute("SELECT dispatch FROM conversation_turns WHERE id=?", (proof["turnId"],)).fetchone()[0]
    assert op("provisional", **proof, text="正在归纳两个系统。")["allowed"]
    assert hub.latest(dispatch, after_seq=0)["text"] == "正在归纳两个系统。"
    if stale:
        monkeypatch.setattr(turns, "_current", lambda *a, **kw: False)
        assert op("finish", **proof, answer="已失效")["mode"] == "stop"
        assert hub.latest(dispatch, after_seq=1)["reset"]
        return
    assert not op("finish", **proof, answer="[[AGENTBRIDGE_PROPOSE:拒绝]]")["allowed"]
    assert hub.latest(dispatch, after_seq=1)["reset"]
    assert not op("provisional", **proof, text="Bearer synthetic-only")["allowed"]
    assert op("finish", **proof, answer="未发现更多。")["allowed"]


@pytest.mark.parametrize("complete", [True, False])
def test_m2_autonomous_emits_sanitized_web_progress_and_timeout_message(conversation, monkeypatch, complete):
    service, start_turn, _ = conversation
    _enable_all_routes(monkeypatch)
    for sys_id in ("oa", "smartlight"):
        s = service.sessions.get_or_create(user_subject=OWNER, system_id=sys_id, expected_principal_ref=OWNER)
        service.sessions.activate(s["session_id"], observed_principal_ref=OWNER)
    def invoke(**kw):
        if kw["capability_name"] == "smartlight.alarm.list":
            return dict(status="succeeded", result=dict(items=[], total=0))
        coverage = dict(status="complete" if complete else "partial", hasMore=not complete, matchedCount=1)
        return dict(status="succeeded", result=dict(
            collection="done", coverage=coverage, total=1 if complete else 2,
            items=[dict(affair_id="secret-id-999", title="机密标题", date="2026-12-28")]))

    monkeypatch.setattr(service, "invoke", invoke)

    op, view = start_turn("nanobot-web", "查 OA 已办和照明", capture_open=True)
    tid = view["turnId"]
    now_iso = datetime.now(timezone.utc).isoformat()
    with store_transaction(service.workspace) as db:
        dispatch_id = db.execute("SELECT dispatch FROM conversation_turns WHERE id=?", (tid,)).fetchone()[0]
        if not dispatch_id:
            dispatch_id = "disp-" + uuid4().hex[:8]
            db.execute("UPDATE conversation_turns SET dispatch=? WHERE id=?", (dispatch_id, tid))
        existing = db.execute("SELECT 1 FROM agent_host_dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone()
        if not existing:
            db.execute(
                """INSERT INTO agent_host_dispatches (
                    dispatch_id, account_id, user_subject, agent_host, instance_id, host_binding_ref,
                    origin_endpoint_id, conversation_ref, message_key, payload_hash, idempotency_key,
                    attachment_refs_json, state, had_tool_activity, attempt_count, retry_count,
                    next_attempt_at, created_at, updated_at, deadline_at
                ) VALUES (?, 'acc1', ?, 'nanobot', 'nb-1', 'bind-1', 'ep1', 'conv1', 'msg1', 'ph1', ?,
                          '[]', 'accepted', 0, 1, 0, ?, ?, ?, ?)""",
                (dispatch_id, OWNER, "shared:" + dispatch_id, now_iso, now_iso, now_iso, now_iso),
            )
        else:
            db.execute("UPDATE agent_host_dispatches SET state='accepted' WHERE dispatch_id=?", (dispatch_id,))

    from agentbridge.core.commit_notifications import current_version
    import pytest
    def version():
        return current_version(service.workspace.db_path, user_subject=OWNER, topic="dispatch")
    prior = version()
    with pytest.raises(RuntimeError):
        with store_transaction(service.workspace) as db:
            ctools._emit_web_progress(db, dict(subject=OWNER, channel="web", dispatch=dispatch_id),
                                      kind="tool", phase="tool", label="撤回")
            assert version() == prior
            raise RuntimeError
    assert version() == prior
    view, _ = _group(op, view, ("oa_workflow_done_list", {}), ("smartlight_alarm_list", {}))
    assert version() > prior

    with service.workspace._connect() as db:
        events = db.execute(
            "SELECT event_name, payload_json FROM agent_host_dispatch_events WHERE dispatch_id=? AND event_name='host_progress' ORDER BY sequence",
            (dispatch_id,),
        ).fetchall()
        had_tool = db.execute(
            "SELECT had_tool_activity FROM agent_host_dispatches WHERE dispatch_id=?",
            (dispatch_id,),
        ).fetchone()[0]
    assert had_tool == 1
    assert len(events) >= 2
    p1 = json.loads(events[-2]["payload_json"])
    p2 = json.loads(events[-1]["payload_json"])
    assert p1["kind"] == "tool" and "第 1 步：正在查询" in p1["label"] and "OA 已办" in p1["label"] and "照明系统" in p1["label"]
    expected = "第 1 步完成" if complete else "第 1 步有未完成项"
    assert p2["kind"] == "phase" and expected in p2["label"]
    raw_all = events[-2]["payload_json"] + events[-1]["payload_json"]
    assert "secret-id-999" not in raw_all and "机密标题" not in raw_all

    with store_transaction(service.workspace) as db:
        db.execute("UPDATE conversation_turns SET deadline=? WHERE id=?", (time.time() - 5, tid))
        timeout_ev = turns.terminal(db, dispatch_id, {"runId": "r1", "state": "error"})
        assert "超时未完成" in timeout_ev["text"]
        db.execute("UPDATE conversation_turns SET state='running', deadline=? WHERE id=?", (time.time() + 300, tid))
        normal_ev = turns.terminal(db, dispatch_id, {"runId": "r1", "state": "error"})
        assert normal_ev["text"] == "共享会话已停止，请检查会话和入口后重试。"


def test_explicit_stop_reports_cancelled_generation_without_inviting_retry(conversation, monkeypatch):
    service, start, visible = conversation
    _enable_all_routes(monkeypatch)
    before = visible()
    _, opened = start("nanobot-web", "取消测试", capture_open=True)
    with store_transaction(service.workspace) as db:
        row = db.execute("""SELECT d.* FROM agent_host_dispatches d JOIN conversation_turns t
            ON t.dispatch=d.dispatch_id WHERE t.id=?""", (opened["turnId"],)).fetchone()
        service.workspace._finish_host_dispatch_in_connection(
            db, row=row, state="stopped", error_code=None,
            event={"runId": row["accepted_run_id"], "state": "aborted", "text": "partial-response"},
            now=datetime.now(timezone.utc).isoformat())
        ev = json.loads(db.execute("""SELECT payload_json FROM agent_host_dispatch_events
            WHERE dispatch_id=? AND event_name='host_dispatch_stopped'""", (row["dispatch_id"],)).fetchone()[0])
        assert "已停止生成回复" in ev["text"] and "不代表撤销" in ev["text"]
        assert "重试" not in ev["text"] and "partial-response" not in ev["text"]
        assert ev["safeToRetry"] is False
    assert visible() == before


def test_timeout_is_visible_after_refresh_but_never_becomes_model_history(conversation, monkeypatch):
    from agentbridge.workspace.dispatch_pipeline import WorkspaceDispatchMixin
    service, start, visible = conversation
    _enable_all_routes(monkeypatch)
    for activity, private in [(False, False), (True, False), (False, True)]:
        before = visible()
        _, opened = start("nanobot-web", "查 OA 待办", capture_open=True, turn_limits={"noHistory": private})
        stage = "model_after_tool" if activity else "model_first_packet"
        evidence = {"diagnostic": {"failureCategory": "timeout", "failureStage": stage}}
        code = WorkspaceDispatchMixin._unknown_code(None, {}, evidence)
        assert code == "HOST_MODEL_TIMEOUT"
        with store_transaction(service.workspace) as db:
            row = db.execute("""SELECT d.* FROM agent_host_dispatches d JOIN conversation_turns t
                ON t.dispatch=d.dispatch_id WHERE t.id=?""", (opened["turnId"],)).fetchone()
            db.execute("UPDATE agent_host_dispatches SET had_tool_activity=? WHERE dispatch_id=?",
                       (activity, row["dispatch_id"]))
            service.workspace._finish_host_dispatch_in_connection(
                db, row=row, state="result_unknown", error_code=code,
                event={"runId": row["accepted_run_id"], "state": "error", "text": "partial-response"},
                now=datetime.now(timezone.utc).isoformat())
            turn = db.execute("SELECT * FROM conversation_turns WHERE id=?", (opened["turnId"],)).fetchone()
            notice = turns.failure_notice(db, turn)
            assert turn["state"] == "stopped"
        if private:
            assert notice is None and visible() == before
        else:
            assert notice and "模型响应超时" in notice
            assert ("可以手动重新发送" in notice) == (not activity)
            assert visible() == before + [notice]
            assert visible() == before + [notice]


def test_local_navigation_loop_stops_but_new_pages_advance(conversation, monkeypatch):
    service, start, _ = conversation
    _enable_all_routes(monkeypatch)
    s = service.sessions.get_or_create(user_subject=OWNER, system_id="smartlight", expected_principal_ref=OWNER)
    service.sessions.activate(s["session_id"], observed_principal_ref=OWNER)
    rows = [dict(id=str(i), name="设备" + str(i), note="详情描述" * 20) for i in range(45)]
    monkeypatch.setattr(service, "invoke", lambda **kw: dict(status="succeeded", result=dict(page=1, size=45, items=rows)))
    op, view = start("nanobot-web", "查看照明设备状态并分析", capture_open=True)
    view, (data,) = _group(op, view, ("smartlight_rtu_status_list", {}))
    ref = data["resultRef"]
    for offset in (0, 1, 2, 3):
        view, _ = _group(op, view, ("list_results", {}))
        args = dict(resultRef=ref, offset=offset)
        view, (page,) = _group(op, view, ("read_result", args))
        assert page["offset"] == offset
    view, _ = _group(op, view, ("list_results", {}))
    view, _ = _group(op, view, ("read_result", args))
    call = dict(key="list_results", args={}, nativeId=uuid4().hex, callId=uuid4().hex)
    final = op("toolStep", **_checked(op, view), batchId=uuid4().hex, calls=[call])
    assert final["mode"] == "final_only" and not final["toolSession"]["tools"]
    assert "重复取得相同结果" in final["toolSession"]["system"]


def test_openclaw_generation_status_is_read_only_and_bound_to_current_turn(conversation, monkeypatch):
    service, start, _ = conversation
    _enable_all_routes(monkeypatch)
    op, opened = start("openclaw-web", "只检查当前是否仍在生成", capture_open=True)
    proof = _checked(op, opened)
    scope = dict(turnId=proof["turnId"], snapshotId=proof["snapshotId"])

    def state():
        with service.workspace._connect() as db:
            return tuple(db.execute("SELECT attempt,state,deadline FROM conversation_turns WHERE id=?",
                                    (scope["turnId"],)).fetchone())

    before = state()
    for _ in range(2):
        assert op("generationStatus", **scope) == {"running": True}
    for key in ("turnId", "snapshotId", "runId"):
        assert not op("generationStatus", **dict(scope, **{key: "stale"})).get("running")
    assert state() == before
    assert op("stop", **scope)["allowed"]
    assert op("generationStatus", **scope) == {"running": False}


@pytest.mark.parametrize("outcome", ["stopped", "unknown", "timeout", "answered", "different-run"])
def test_stop_shared_openclaw_commits_before_gateway_and_never_overwrites_answer(conversation, monkeypatch, outcome):
    from types import SimpleNamespace
    import threading
    from agentbridge.workspace.dispatch_pipeline import SharedStopNotifications, WorkspaceDispatchMixin
    from agentbridge.workspace.performance import WorkspacePerformance
    from agentbridge.workspace.ephemeral_deltas import _EphemeralDeltaHub
    from agentbridge.workspace.gateway import GatewayRequestError
    from agentbridge.workspace.stores import WorkspaceConflictError

    service, start, visible = conversation
    _enable_all_routes(monkeypatch)
    app = WorkspaceDispatchMixin()
    app.store = service.workspace
    app.service = service
    app.performance = WorkspacePerformance(service.runtime_governance)
    app._stop_notifications = SharedStopNotifications()
    app._ephemeral_deltas = _EphemeralDeltaHub()
    op, opened = start("openclaw-web", "停止测试", capture_open=True)
    scope = dict(turnId=opened["turnId"], snapshotId=opened["snapshotId"])
    if outcome == "answered":
        _finish(op, opened, "已正常完成")
    else:
        proof = _checked(op, opened)
    with store_transaction(app.store) as db:
        db.execute("""UPDATE agent_host_dispatches SET state='accepted', claim_token='worker'
            WHERE dispatch_id=(SELECT dispatch FROM conversation_turns WHERE id=?)""", (scope["turnId"],))
        d = dict(db.execute("""SELECT d.* FROM agent_host_dispatches d JOIN conversation_turns t
            ON t.dispatch=d.dispatch_id WHERE t.id=?""", (scope["turnId"],)).fetchone())
    did, run = d["dispatch_id"], d["accepted_run_id"]
    account = app.store.get_account(d["account_id"])
    monkeypatch.setattr(app.store, "dispatch_binding", lambda row: dict(
        instance_id=row["instance_id"], session_key=row["conversation_ref"]))
    app._ephemeral_deltas.publish(did, db_path=app.store.db_path, user_subject=OWNER, run_id=run, text="未完成的预览")
    calls = []

    started, release = threading.Event(), threading.Event()

    def gateway_stop(binding, dispatch):
        # Even if the RPC blocks or times out, the plugin and Web reader
        # must already observe a single, durable stop for the accepted run.
        calls.append((dispatch["accepted_run_id"], binding["session_key"], dispatch["conversation_ref"],
                      op("generationStatus", **scope)["running"], app.store.get_host_dispatch(did)["state"],
                      app._ephemeral_deltas.latest(did, after_seq=1)["reset"]))
        started.set()
        if not release.wait(3):
            calls.append("stop response waited on gateway")
        if outcome == "timeout":
            raise GatewayRequestError("TIMEOUT", "no reply")
        return outcome

    def trace():
        return service.runtime_governance.trace_for_request("workspace:" + d["idempotency_key"], user_subject=OWNER)

    app.gateway = SimpleNamespace(stop_generation=gateway_stop)
    with pytest.raises(KeyError):
        app.stop_chat_generation(dict(account, account_id="other"), did)
    if outcome == "different-run":
        with store_transaction(app.store) as db:
            db.execute("UPDATE agent_host_dispatches SET accepted_run_id='other' WHERE dispatch_id=?", (did,))
        with pytest.raises(WorkspaceConflictError):
            app.stop_chat_generation(account, did)
        assert not calls and app.store.get_host_dispatch(did)["state"] == "accepted"
        assert trace() is None
        return
    if outcome == "answered":
        assert app.stop_chat_generation(account, did)["runState"] == "completed"
        assert not calls and visible()[-1] == "已正常完成"
        assert trace() is None
        return
    try:
        assert app.stop_chat_generation(account, did) == {"dispatchId": did, "runState": "stopped"}
        assert started.wait(3)
        assert not op("generationStatus", **scope)["running"]
    finally:
        release.set()
        app._stop_notifications.close()
    assert calls == [(run, d["conversation_ref"], d["conversation_ref"], False, "stopped", True)]
    from tests.test_workspace_performance import _check_cancelled
    _check_cancelled(app, d, "stopped")
    assert op("finish", **proof, answer="迟到的答案").get("allowed") is not True
    with pytest.raises(WorkspaceConflictError):
        app.store.finish_host_dispatch(did, claim_token="worker", state="completed",
            event=dict(type="chat", runId=run, state="final", text="迟到的答案"))
    events = app.store.list_host_dispatch_events(did, after_sequence=0, limit=10)
    terminal = [e["payload"] for e in events if e["payload"].get("state") == "aborted"]
    assert len(terminal) == 1 and not terminal[0]["safeToRetry"]
    assert "未完成的预览" not in str(events) and not visible()


def test_shared_stop_notifications_bound_concurrency_without_replaying_or_leaking(caplog):
    import threading
    from types import SimpleNamespace
    from agentbridge.workspace.dispatch_pipeline import SharedStopNotifications
    pool = SharedStopNotifications()
    calls = []
    release = threading.Event()
    busy = threading.Barrier(pool.LIMIT + 1)

    def abort(binding, dispatch):
        calls.append(dispatch["accepted_run_id"])
        busy.wait(timeout=3)
        release.wait(timeout=3)
        raise RuntimeError("private gateway response")

    def send(i):
        pool.send(SimpleNamespace(stop_generation=abort), {"session_key": "a"},
                  dict(dispatch_id=str(i), accepted_run_id=str(i), conversation_ref="a"))

    try:
        for i in range(pool.LIMIT):
            send(i)
        busy.wait(timeout=3)
        send(99)
    finally:
        release.set()
        pool.close()
    send(100)
    assert sorted(calls) == [str(i) for i in range(pool.LIMIT)]
    assert not pool._workers
    assert "private gateway response" not in caplog.text
