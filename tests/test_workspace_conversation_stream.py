"""Tests for account-level unified conversation SSE, wakeups, quota separation, and shared progress."""
import json
import threading
import time
from uuid import uuid4

from agentbridge.core import conversation_heads as heads, conversations as conv
from agentbridge.core.store_transactions import store_transaction
from agentbridge.workspace.application import WorkspaceApplication
from tests.test_workspace import _create_account, _service, _wait_until
from tests.test_workspace_streams import _event, _server


def _activate_unified(app, account):
    subject = account["user_subject"]
    with store_transaction(app.store) as db:
        cid_a = str(uuid4())
        cid_b = str(uuid4())
        for cid, title in ((cid_a, "主题 A"), (cid_b, "主题 B")):
            db.execute(
                "INSERT INTO conversations(id,subject,title,created) VALUES(?,?,?,?)",
                (cid, subject, title, time.time()),
            )
        db.execute(
            "INSERT INTO account_conversation_heads VALUES(?,?,1,1,?,'web',NULL,0)",
            (subject, cid_a, int(time.time())),
        )
    return cid_a, cid_b


def test_conversation_stream_pushes_head_switch_promptly_and_isolates_accounts(tmp_path):
    with _server(tmp_path) as (app, account_a, _session_a, _server_obj, connect):
        _cid_a, cid_a2 = _activate_unified(app, account_a)
        account_b = _create_account(
            app.service, user_subject="user-b", username="bob", endpoint_key="telegram:*:bob"
        )
        _cid_b, cid_b2 = _activate_unified(app, account_b)

        _, response = connect("/api/conversations/stream")
        assert response.status == 200
        initial = _event(response)
        assert initial["event"] == "head"
        assert initial["data"]["revision"] == 1

        # User B switching conversations must NEVER emit on User A's stream.
        with store_transaction(app.store) as db:
            prepared_b = heads.prepare(db, account_b["user_subject"], "web", "b-switch-1", 1, {"t": cid_b2})
            heads.move(db, prepared_b, cid_b2, "select")

        # User A switching conversations MUST wake the stream promptly (< 1s).
        started = time.monotonic()
        with store_transaction(app.store) as db:
            prepared_a = heads.prepare(db, account_a["user_subject"], "web", "a-switch-1", 1, {"t": cid_a2})
            heads.move(db, prepared_a, cid_a2, "select")
        updated = _event(response)
        elapsed = time.monotonic() - started
        assert elapsed < 1.0, f"expected prompt wakeup, took {elapsed:.3f}s"
        assert updated["event"] == "head"
        assert updated["data"]["revision"] == 2


def test_head_stream_quota_is_isolated_from_send_and_timeline_streams(tmp_path):
    with _server(tmp_path) as (app, account, _session, server_obj, connect):
        _activate_unified(app, account)
        head_streams = [connect("/api/conversations/stream") for _ in range(8)]
        assert all(resp.status == 200 for _, resp in head_streams)
        _, overflow = connect("/api/conversations/stream")
        assert overflow.status == 429
        assert json.loads(overflow.read())["error"]["code"] == "HEAD_STREAM_LIMIT_REACHED"
        # Regular timeline/event/send stream quota (6) remains completely free.
        _, timeline = connect("/api/timeline/stream?after=0")
        assert timeline.status == 200
        for conn, resp in head_streams:
            resp.close()
            conn.close()
        _wait_until(lambda: not server_obj._head_stream_counts, timeout=2)


def test_dispatch_stream_wakes_via_commit_notifications_without_busy_poll(tmp_path):
    with _server(tmp_path) as (app, account, _session, _server_obj, _connect):
        subject = account["user_subject"]
        with app.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            dispatch, _ = app.store._create_host_dispatch_in_connection(
                db,
                account_id=account["account_id"],
                user_subject=subject,
                agent_host="pi",
                instance_id="pi-1",
                host_binding_ref="telegram:*:alice",
                origin_endpoint_id=account["endpoint_id"],
                conversation_ref="conv-1",
                message_key="conversation:shared:test-1",
                payload_hash="a" * 64,
                idempotency_key="shared:test-wakeup-1",
                attachment_refs=[],
                deadline_seconds=60,
            )
            db.execute(
                "UPDATE agent_host_dispatches SET claim_token='tok-1', state='dispatching' WHERE dispatch_id=?",
                (dispatch["dispatch_id"],),
            )
        stream = app._stream_host_dispatch(user_subject=subject, dispatch_id=dispatch["dispatch_id"])
        events = []

        def reader():
            for item in stream:
                events.append(item)
                if item.get("label") == "正在读取授权材料" or item.get("state") == "final":
                    break

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        time.sleep(0.05)
        start = time.monotonic()
        app.store.append_host_dispatch_stream_event(
            dispatch["dispatch_id"],
            claim_token="tok-1",
            event_name="host_progress",
            payload={"type": "progress", "kind": "phase", "phase": "reading", "label": "正在读取授权材料"},
        )
        t.join(timeout=1.5)
        assert not t.is_alive()
        assert time.monotonic() - start < 0.8
        assert events[-1]["type"] == "progress"
        assert events[-1]["label"] == "正在读取授权材料"


def test_shared_dispatch_sanitizes_progress_and_suppresses_raw_delta(tmp_path):
    app = WorkspaceApplication(service=_service(str(tmp_path)))
    account = _create_account(
        app.service, user_subject="user-a", username="alice", endpoint_key="telegram:*:alice"
    )
    subject = account["user_subject"]
    with app.store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        dispatch, _ = app.store._create_host_dispatch_in_connection(
            db,
            account_id=account["account_id"],
            user_subject=subject,
            agent_host="pi",
            instance_id="pi-1",
            host_binding_ref="telegram:*:alice",
            origin_endpoint_id=account["endpoint_id"],
            conversation_ref="conv-1",
            message_key="conversation:shared:test-2",
            payload_hash="b" * 64,
            idempotency_key="shared:test-sanitize-2",
            attachment_refs=[],
            deadline_seconds=60,
        )
        db.execute(
            "UPDATE agent_host_dispatches SET claim_token='tok-2', state='dispatching' WHERE dispatch_id=?",
            (dispatch["dispatch_id"],),
        )
    dispatch = app.store.get_host_dispatch(dispatch["dispatch_id"], user_subject=subject)

    class FakeClient:
        def readiness(self):
            return {"available": True, "recoverable": False, "capabilities": ["shared_text_v1"]}

        def send_dispatch(self, *_args, **_kwargs):
            yield {"type": "accepted", "runId": "run-2"}
            yield {
                "type": "progress",
                "kind": "tool",
                "phase": "tool",
                "label": "SECRET_TOOL_ARG_DO_NOT_LEAK",
                "args": {"secret": "SECRET_TOOL_ARG_DO_NOT_LEAK"},
            }
            yield {"type": "chat", "runId": "run-2", "state": "delta", "text": "SECRET_UNVERIFIED_DELTA"}
            yield {"type": "chat", "runId": "run-2", "state": "final", "text": "ok"}

    app.store.dispatch_binding = lambda _d: {"instance_id": "pi-1", "agent_host": "pi"}
    app._bound_client = lambda _b: FakeClient()
    app._host_dispatch_payload = lambda _d, for_host=True: ("hello", [])
    app._finish_accepted_dispatch = lambda _d, _a, _item: None
    app._process_host_dispatch(dispatch)
    recorded = app.store.list_host_dispatch_events(dispatch["dispatch_id"], after_sequence=0, limit=50)
    progress = [ev for ev in recorded if ev["event_name"] == "host_progress"]
    deltas = [ev for ev in recorded if ev["event_name"] == "host_chat_delta"]
    assert len(progress) == 1
    assert progress[0]["payload"]["label"] == "正在执行受控读取"
    assert "SECRET_TOOL_ARG_DO_NOT_LEAK" not in json.dumps(progress[0]["payload"], ensure_ascii=False)
    assert deltas == []
