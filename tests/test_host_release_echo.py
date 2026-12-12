"""Local Workspace fixtures only. No browser, external model or Telegram calls."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import os
import time
from urllib.parse import urlsplit

import pytest

from agentbridge.workspace.application import WorkspaceApplication
from tests.support import host_release_echo as echo
from tests.test_workspace import FakeGateway, _create_account, _service


def _write(path, text):
    temp = path.with_suffix(".new")
    temp.write_text(text, encoding="utf-8")
    temp.chmod(0o600)
    temp.replace(path)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    key = tmp_path / "session.key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(key))
    gateway = FakeGateway()
    service = _service(str(tmp_path / "central"))
    accounts = [_create_account(service, user_subject="user-" + name, username=name,
                                endpoint_key="telegram:*:" + name) for name in ("alice", "bob")]
    app = WorkspaceApplication(service=service, gateway=gateway)
    directory = tmp_path / "evidence"
    directory.mkdir(mode=0o700)
    try:
        yield app, accounts, directory
    finally:
        app.close()


def _exercise(isolated, change=None, host="openclaw"):
    app, accounts, directory = isolated
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(echo.observe, app, accounts, host, directory, 8)
        ready = directory / "ready.json"
        deadline = time.monotonic() + 8
        while not ready.exists():
            if future.done() or time.monotonic() > deadline:
                future.result()
            time.sleep(0.02)
        info = json.loads(ready.read_text())
        assert info["host"] == host
        for slot, owner in zip(("first", "second"), accounts):
            url = urlsplit(info[slot]["url"])
            client = HTTPConnection("127.0.0.1", url.port, timeout=2)
            try:
                client.request("GET", url.path, headers={"Host": url.netloc})
                response = client.getresponse()
                assert response.status == 200 and owner["username"] in response.read().decode()
            finally:
                client.close()
            prompt = info[slot]["prompt"]
            marker = prompt.split()[-1]
            app.gateway.stream_events = [{"type": "chat", "state": "final", "text": marker}]
            events = list(app.send_chat_stream(owner, message=prompt, idempotency_key="echo-" + slot))
            assert events[-1]["state"] == "final"
            if slot == "second" and change:
                with app.store._connect() as db:
                    db.execute(change)
            _write(directory / (slot + ".txt"), prompt + "\n" + marker + "\n")
        return future.result()


def test_workspace_echo_correlates_two_runs_and_rechecks_captures(isolated):
    _, _, directory = isolated
    rows = _exercise(isolated)
    echo.verify_captures(directory, rows)
    for field in ("subjectSha256", "runSha256", "dispatchSha256"):
        with pytest.raises(ValueError, match="independent"):
            echo.verify_captures(directory, [rows[0], {**rows[1], field: rows[0][field]}])
    with pytest.raises(ValueError, match="changed"):
        echo.verify_captures(directory, list(reversed(rows)))
    first = directory / "first.txt"
    original = first.read_text()
    _write(first, original + "unrelated history")
    with pytest.raises(ValueError, match="exact Workspace"):
        echo.verify_captures(directory, rows)
    _write(first, original)
    first.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        echo.verify_captures(directory, rows)
    first.chmod(0o600)
    os.utime(first, (1, 1))
    with pytest.raises(ValueError, match="fresh"):
        echo._capture(first, time.time_ns())
    first.rename(directory / "private.txt")
    first.symlink_to(directory / "private.txt")
    with pytest.raises(OSError):
        echo.verify_captures(directory, rows)


def test_independent_nanobot_binding_and_run_ids(isolated):
    app, accounts, directory = isolated

    class EchoClient:
        def readiness(self):
            return {"available": True}

        def send_dispatch(self, dispatch, binding, message, attachments, trial):
            run = "nano-" + dispatch["dispatch_id"]
            yield {"type": "accepted", "runId": run}
            yield {"type": "chat", "state": "final", "runId": run, "text": message.split()[-1]}

    app.host_routes["office"] = EchoClient()
    app.hosts.save_instance("office", host_type="nanobot", display_name="NanoBot", route_ref="office",
                            adapter_version="0.2.0", state="enabled", subjects=[a["user_subject"] for a in accounts],
                            expected_revision=0, actor="admin", reason="fixture")
    for account in accounts:
        name = account["username"]
        identifier = account["account_id"]
        before = app.hosts.choices(identifier)
        endpoint, _ = app.service.tasks.ensure_endpoint(
            user_subject=account["user_subject"], agent_host="nanobot", account_id=identifier, token_id="fixture",
            client_type="web", external_subject=identifier, endpoint_key="office:web:" + name,
            conversation_ref="office-" + name)
        app.hosts.bind(identifier, "office", endpoint_id=endpoint["endpoint_id"], credential_ref=name)
        app.hosts.set_default(identifier, "office", expected_revision=before["revision"])
    rows = _exercise(isolated, host="nanobot")
    echo.verify_captures(directory, rows)
    assert not app.gateway.calls


@pytest.mark.parametrize("change", [
    "UPDATE agent_host_dispatches SET had_tool_activity=1",
    "UPDATE agent_host_dispatches SET agent_host='nanobot'",
    "UPDATE agent_host_dispatch_events SET payload_json='{}' WHERE event_name='host_dispatch_completed'",
    "UPDATE user_timeline SET text='different' WHERE role='assistant'",
])
def test_capture_alone_never_proves_the_host_run(isolated, change):
    with pytest.raises(ValueError, match="Workspace"):
        _exercise(isolated, change)


def test_workspace_echo_times_out_and_rejects_stale_directory(isolated):
    app, accounts, directory = isolated
    with pytest.raises(TimeoutError):
        echo.observe(app, accounts, "nanobot", directory, 0)
    with pytest.raises(ValueError, match="fresh"):
        echo.observe(app, accounts, "nanobot", directory, 0)


def test_only_one_original_text_request_per_account(isolated):
    app, (alice, bob), _ = isolated
    prompt = echo._PROMPT + "AB-" + "a" * 32
    with echo._echo_only(app, {(alice["account_id"], alice["user_subject"]): prompt}):
        for account, text, options in [
            (bob, prompt, {}), (alice, "other", {}), (alice, prompt, {"attachments": [{}]}),
            (alice, prompt, {"skill_trial": {"id": "other"}}), (alice, prompt, {"continuation_task_id": "task"}),
        ]:
            with pytest.raises(ValueError, match="unused Workspace echo"):
                app.send_chat_stream(account, message=text, **options)
        app.send_chat_stream(alice, message=prompt)
        with pytest.raises(ValueError, match="unused Workspace echo"):
            app.send_chat_stream(alice, message=prompt)
