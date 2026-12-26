"""Isolated Work Log comparison for local Chrome. All downstream traffic is simulated."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from agentbridge.adapters.taihua import TaihuaCentralAdapter
from agentbridge.workspace.application import WorkspaceApplication
from agentbridge.workspace.server import create_workspace_http_server, validate_workspace_server_config
from tests import test_conversation_lifecycle as lifecycle, test_conversation_tasks as chat
from tests.test_workspace import FakeGateway, PASSWORD, _free_port
from tests.test_workspace_daily_comparison import DAY, _log

PREVIEW = f"根据 {DAY} 的 OA 已办和已发预览工作日志草稿。"


def install_reads(shared):
    shared.logs = [dict(_log("one", "整理离线事项，已交接。"), hours=2, projectName="合成项目"),
                   _log("two", "合成库存盘点")]
    shared.log_calls = []
    adapter = TaihuaCentralAdapter(base_url="http://taihua.example.test")

    def send(worker, method, path):
        assert method == "GET" and path == f"/api/work-logs/range?startDate={DAY}&endDate={DAY}"
        shared.log_calls.append((method, path))
        return shared.logs

    adapter._authorized_json = send
    shared.service._adapters_by_system["taihua"] = adapter


@contextmanager
def server(app):
    port = _free_port()
    origin = f"http://127.0.0.1:{port}"
    config = validate_workspace_server_config(host="127.0.0.1", port=port, public_base_url=origin,
                                              tls_cert=None, tls_key=None)
    with create_workspace_http_server(config=config, application=app) as http:
        yield http, port, origin


def main():
    from tests.support.workspace_host_acceptance import add_fixture_signin

    fixture = chat.case.__wrapped__()
    try:
        runner = next(fixture)
        runner.tokens.renew(runner.origin["token_id"], expected_revision=runner.origin["edit_revision"],
                            new_expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                            request_id="local-read-only", actor="fixture", reason="隔离合成验收")
        shared = chat.shared.__wrapped__(runner)
        shared.ask(PREVIEW)
        task = shared.ask(chat.FILL)["task"]
        lifecycle.expire(shared.service, task["taskId"])
        install_reads(shared)
        app = WorkspaceApplication(service=shared.service, gateway=FakeGateway())
        try:
            with server(app) as (http, _, origin):
                add_fixture_signin(http, origin, {"alice": PASSWORD})
                print(origin + "/fixture-signin", flush=True)
                http.serve_forever()
        finally:
            app.close()
    finally:
        fixture.close()


if __name__ == "__main__":
    main()
