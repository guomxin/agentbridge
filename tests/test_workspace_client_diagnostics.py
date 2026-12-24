"""Tests for content-free frontend client diagnostics ingestion (POST /api/client-diagnostics)."""
import http.client
import json
import threading

from agentbridge.admin.application import AdminControlPlane
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.workspace.application import WorkspaceApplication
from agentbridge.workspace.server import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    create_workspace_http_server,
    validate_workspace_server_config,
)
from tests.test_workspace import _create_account, _free_port, _service


def _post(port, session, path, body):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    raw = json.dumps(body).encode("utf-8")
    conn.request(
        "POST",
        path,
        body=raw,
        headers={
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{port}",
            "Cookie": f"{SESSION_COOKIE}={session['session_token']}; {CSRF_COOKIE}={session['csrf_token']}",
            "X-AgentBridge-CSRF": session["csrf_token"],
        },
    )
    resp = conn.getresponse()
    data = json.loads(resp.read())
    conn.close()
    return resp.status, data


def test_client_diagnostics_allowlist_and_signal_emission(tmp_path):
    svc = _service(str(tmp_path))
    account = _create_account(svc, user_subject="user-a", username="alice", endpoint_key="telegram:*:alice")
    app = WorkspaceApplication(service=svc)
    session = svc.workspace.create_session(account["account_id"])
    port = _free_port()
    config = validate_workspace_server_config(
        host="127.0.0.1", port=port, public_base_url=f"http://127.0.0.1:{port}",
        tls_cert=None, tls_key=None,
    )
    server = create_workspace_http_server(config=config, application=app)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    worker.start()
    try:
        status, data = _post(
            port,
            session,
            "/api/client-diagnostics",
            {"event": "present_ack_timeout", "reason": "ack_failed", "durationMs": 1200, "host": "pi"},
        )
        assert status == 200
        assert data == {"recorded": True}

        # Reject unknown keys and free text.
        status, _ = _post(
            port,
            session,
            "/api/client-diagnostics",
            {"event": "send_blocked", "reason": "host_changing", "message": "SECRET_FREE_TEXT"},
        )
        assert status == 400
        status, _ = _post(
            port,
            session,
            "/api/client-diagnostics",
            {"event": "send_blocked", "reason": "free text with spaces!"},
        )
        assert status == 400
        status, _ = _post(
            port,
            session,
            "/api/client-diagnostics",
            {"event": "unknown_event", "reason": "ok"},
        )
        assert status == 400

        control = AdminControlPlane(
            service=svc,
            identity_store=McpIdentityTokenStore(svc.db_path),
            workspace_diagnostics_provider=app.observability_diagnostics,
        )
        diag = control.runtime_governance()["unified_conversations"]["client_diagnostics"]
        assert diag["total"] == 1
        assert diag["by_event"]["present_ack_timeout"]["ack_failed"] == 1
        signals = svc.runtime_governance.list_signals(limit=20)
        assert any(s["signal_type"] == "client.present_ack_timeout" for s in signals)
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)
