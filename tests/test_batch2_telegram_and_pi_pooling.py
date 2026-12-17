"""Regression tests for Batch 2 Telegram delivery exception custody, timeouts, and Pi session pooling."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
for extra in ("integrations/nanobot-agentbridge", "integrations/pi-agentbridge"):
    path_str = str(ROOT / extra)
    if path_str not in sys.path:
        sys.path.insert(0, path_str)


def test_runpy_main_telegram_exceptions_match_workspace_query_delivery_and_ack_immediately(tmp_path):
    """Running telegram.py as __main__ via runpy must never split TelegramUnavailable/TelegramRejected."""
    script = f"""
import asyncio
from concurrent.futures import Future
import json
import runpy
import sqlite3
import sys
import time
from types import SimpleNamespace

sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'integrations/nanobot-agentbridge')!r}]

# Load nanobot_agentbridge.telegram as __main__ without invoking main()
# by replacing __name__ == '__main__' guard via run_path/run_module with patched sys.argv?
# Better: execute the real module under run_name='__main__' with a patched main() entrypoint
# via ast/exec? Even simpler: runpy.run_module with sys.argv=['telegram'] fails arg parse unless
# we check class identity via runpy.run_path on a thin wrapper or inspect after stubbing ArgumentParser.
import argparse
orig_parse = argparse.ArgumentParser.parse_args
argparse.ArgumentParser.parse_args = lambda self, *a, **k: (_ for _ in ()).throw(SystemExit(0))
try:
    main_ns = runpy.run_module("nanobot_agentbridge.telegram", run_name="__main__")
except SystemExit:
    pass
finally:
    argparse.ArgumentParser.parse_args = orig_parse

# Execute the module body under __main__ cleanly using compile + exec (same mechanism as runpy)
from pathlib import Path
src = (Path({str(ROOT / 'integrations/nanobot-agentbridge/nanobot_agentbridge/telegram.py')!r})).read_text(encoding="utf-8")
main_globals = {{"__name__": "__main__", "__package__": "nanobot_agentbridge", "__file__": "telegram.py"}}
# Prevent main() from running at the bottom
exec(compile(src.replace('if __name__ == "__main__":\\n    main()', 'pass'), "telegram.py", "exec"), main_globals)

import nanobot_agentbridge.telegram as tg_mod
import nanobot_agentbridge.telegram_errors as tg_err

assert main_globals["TelegramUnavailable"] is tg_mod.TelegramUnavailable
assert main_globals["TelegramUnavailable"] is tg_err.TelegramUnavailable
assert main_globals["TelegramRejected"] is tg_mod.TelegramRejected
assert main_globals["TelegramRejected"] is tg_err.TelegramRejected
assert main_globals["numeric"] is tg_err.numeric

# Now exercise the exact production failure sequence: __main__.TelegramAPI times out on sendMessage,
# and WorkspaceQueries._complete MUST catch it, transition state from 'sending' -> 'delivery_unknown',
# record 'send' diagnostics, and immediately submit an 'ack' request with outcome='delivery_unknown'.
from nanobot_agentbridge.workspace_query_delivery import Claim, WorkspaceQueries

db = sqlite3.connect({str(tmp_path / 'messages.sqlite3')!r})
db.row_factory = sqlite3.Row
db.executescript(\"\"\"
    CREATE TABLE telegram_card_deliveries(
        bot INTEGER NOT NULL, chat INTEGER NOT NULL, dedupe_key TEXT NOT NULL,
        delivery TEXT NOT NULL, state TEXT NOT NULL, receipt INTEGER,
        PRIMARY KEY(bot, chat, dedupe_key)
    );
\"\"\")

class TimeoutConn:
    def request(self, *args, **kwargs):
        raise TimeoutError("timed out")
    def close(self):
        pass

api = main_globals["TelegramAPI"]("123456:fixture-token", connection_factory=lambda: TimeoutConn())
requests_sent = []

class ImmediateExecutor:
    def submit(self, fn, *args, **kwargs):
        requests_sent.append((fn, args, kwargs))
        fut = Future()
        fut.channel_timing = {{"started": time.time(), "started_monotonic": time.monotonic(),
                               "finished": time.time(), "finished_monotonic": time.monotonic()}}
        fut.set_result({{"recorded": True}})
        return fut
    def shutdown(self):
        pass

binding = {{"user_subject": "u1", "endpoint_id": "ep-1", "endpoint_key": "telegram:100:200",
            "session_key": "s1", "credential_ref": "tg-" + "a"*64}}
digest = "b" * 64
pilot = SimpleNamespace(
    db=db, bot_id=100, api=api,
    control_executor=ImmediateExecutor(),
    gateway=SimpleNamespace(_request=lambda route, payload, **kw: {{"recorded": True}}),
    _binding=lambda chat: (binding, digest),
    navigation=SimpleNamespace(remember=lambda *a, **k: None),
)
wq = WorkspaceQueries(SimpleNamespace(pilot=pilot))
claim = Claim(200, binding, digest, "del-timeout-1", 1, "entry-1", "c"*64, entry="entry-1")
issued = ({{"text": "hello"}}, time.time() + 60)
assert wq._reserve(claim, issued, verified=True)
wq.issued[claim.delivery] = issued

begin_fut = Future()
begin_fut.channel_timing = {{"started": time.time(), "started_monotonic": time.monotonic(),
                             "finished": time.time(), "finished_monotonic": time.monotonic()}}
begin_fut.set_result({{"allowed": True}})

wq._complete(claim, "begin", begin_fut)

row = db.execute("SELECT state, receipt FROM telegram_card_deliveries WHERE delivery=?", (claim.delivery,)).fetchone()
assert row["state"] == "delivery_unknown", f"expected delivery_unknown, got {{row['state']}}"
assert row["receipt"] is None

# Verify ack(outcome='delivery_unknown') was immediately submitted!
assert len(requests_sent) == 1
_, args, _ = requests_sent[0]
assert args[1]["action"] == "ack"
assert args[1]["outcome"] == "delivery_unknown"

# Also verify 429 retry_after from __main__.TelegramAPI is caught and acked as retry_after!
class RateLimitConn:
    def request(self, *args, **kwargs):
        pass
    def getresponse(self):
        raw = json.dumps({{"ok": False, "error_code": 429, "parameters": {{"retry_after": 7}}}}).encode()
        return SimpleNamespace(status=429, read=lambda _: raw, will_close=True)
    def close(self):
        pass

pilot.api = main_globals["TelegramAPI"]("123456:fixture-token", connection_factory=lambda: RateLimitConn())
claim2 = Claim(200, binding, digest, "del-429-1", 1, "entry-2", "c"*64, entry="entry-2")
assert wq._reserve(claim2, issued, verified=True)
wq.issued[claim2.delivery] = issued
wq._complete(claim2, "begin", begin_fut)

row2 = db.execute("SELECT state, receipt FROM telegram_card_deliveries WHERE delivery=?", (claim2.delivery,)).fetchone()
assert row2["state"] == "retry_after"
assert len(requests_sent) == 2
assert requests_sent[1][1][1]["action"] == "ack"
assert requests_sent[1][1][1]["outcome"] == "retry_after"
assert requests_sent[1][1][1]["retryAfterSeconds"] == 7
print("OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "OK" in proc.stdout


def test_telegram_api_send_uses_15s_timeout_and_25s_keepalive_cutoff():
    from nanobot_agentbridge.telegram import TelegramAPI

    opened_timeouts = []
    closed_count = [0]

    class FakeHttpsConn:
        def __init__(self, host, timeout=None):
            self.host = host
            self.timeout = timeout
            self.sock = SimpleNamespace(settimeout=lambda t: setattr(self, "timeout", t))
            opened_timeouts.append(timeout)

        def request(self, method, path, body, headers):
            pass

        def getresponse(self):
            return SimpleNamespace(
                status=200,
                read=lambda _: b'{"ok":true,"result":{"message_id":42}}',
                will_close=False,
            )

        def close(self):
            closed_count[0] += 1

    with patch("http.client.HTTPSConnection", FakeHttpsConn):
        api = TelegramAPI("123456:fixture-token")
        # 1. Read method opens with 8s timeout
        api.call("getMe")
        assert opened_timeouts == [8]
        # 2. Immediate sendMessage reuses socket and upgrades timeout to 15s
        api.call("sendMessage", chat_id=501, text="hello")
        assert len(opened_timeouts) == 1
        assert api._conn.timeout == 15
        # 3. After 26s idle (>25s cutoff), sendMessage closes aged socket and opens a fresh 15s connection
        api._last_used = time.monotonic() - 26.0
        api.call("sendMessage", chat_id=501, text="after-idle")
        assert closed_count[0] == 1
        assert opened_timeouts == [8, 15]
        api.close()


def test_pi_bound_session_catalog_false_reuses_control_sessions_pool():
    from pi_agentbridge.server import Host

    record = {
        "user_subject": "u1",
        "endpoint_id": "ep-web",
        "endpoint_key": "workspace:pi-office:u1",
        "session_key": "sess-1",
        "credential_ref": "cred-1",
        "tokenFile": "/unused",
    }
    borrowed = []

    @asynccontextmanager
    async def fake_borrow(rec, *, lane="control"):
        borrowed.append((rec["endpoint_key"], lane))
        yield SimpleNamespace(level="L3")

    host = Host.__new__(Host)
    host.level = "L3"
    host.verified_bindings = set()
    host.telegram = SimpleNamespace(web=record)
    host.control_sessions = SimpleNamespace(borrow=fake_borrow)

    async def exercise():
        with patch("pi_agentbridge.server.connect", side_effect=AssertionError("should not open unpooled connect")):
            async with host.bound_session(record, catalog=False) as central:
                assert central.level == "L3"
        assert borrowed == [("workspace:pi-office:u1", "bound")]
        assert len(host.verified_bindings) == 1

    asyncio.run(exercise())


def test_pi_private_session_uses_pooled_catalog_false_and_preserves_governed_prepares(tmp_path):
    from pi_agentbridge.central import ControlSessions
    from pi_agentbridge.server import Host, binding_key

    token_file = tmp_path / "web.token"
    token_file.write_text("tok-secret-123")
    token_file.chmod(0o600)
    record = {
        "user_subject": "u1",
        "endpoint_id": "ep-web",
        "endpoint_key": "workspace:pi-office:u1",
        "session_key": "sess-1",
        "credential_ref": "cred-1",
        "tokenFile": str(token_file),
    }
    list_tools_calls = []

    class FakeSession:
        async def call_tool(self, name, args, meta=None):
            assert name == "agentbridge_host_identity_profile"
            return SimpleNamespace(
                isError=False,
                structuredContent={
                    "identity": {"userSubject": "u1"},
                    "host": {
                        "hostInstanceId": "pi-office",
                        "hostVersion": __import__("pi_agentbridge").VERSION,
                        "acceptedLevel": "L3",
                    },
                    "agentToolAccess": {"allowedToolNames": ["taihua_work_log_create_prepare"]},
                    "controlledPrepares": {
                        "taihua_work_log_create_prepare": {
                            "prepareCapability": "taihua.work_log.create.prepare",
                            "commitCapability": "taihua.work_log.create.commit",
                        },
                        "unallowed_prepare": {
                            "prepareCapability": "oa.leave.prepare",
                            "commitCapability": "oa.leave.commit",
                        },
                    },
                },
            )

        async def list_tools(self, cursor=None):
            list_tools_calls.append(cursor)
            raise AssertionError("private_session must not call list_tools")

    spec = {
        "instanceId": "pi-office",
        "mcpUrl": "https://bridge.example/mcp",
        "requiredLevel": "L3",
        "coordinatorProgram": "/unused",
        "trustedCardOrigins": ["https://bridge.example"],
    }
    control = ControlSessions(spec, lambda p: open(p, encoding="utf-8").read().strip())
    lanes_seen = []

    @asynccontextmanager
    async def fake_registered_session(_spec, _token, *, on_trace=None):
        yield FakeSession(), {"io.agentbridge/host-context": {"agentHost": "pi", "hostInstanceId": "pi-office"}}

    orig_borrow = control.borrow

    @asynccontextmanager
    async def spy_borrow(rec, *, lane="control"):
        lanes_seen.append(lane)
        async with orig_borrow(rec, lane=lane) as central:
            yield central

    control.borrow = spy_borrow

    host = Host.__new__(Host)
    host.level = "L3"
    host.verified_bindings = set()
    host.bindings = {binding_key(record): record}
    host.telegram = SimpleNamespace(web=record)
    host.control_sessions = control

    req = {
        "subject": "u1",
        "tokenFile": str(token_file),
        "endpointKey": record["endpoint_key"],
        "endpoint": record["endpoint_id"],
        "conversation": record["session_key"],
    }

    async def exercise():
        try:
            with (
                patch("pi_agentbridge.central.registered_session", fake_registered_session),
                patch("pi_agentbridge.server.connect", side_effect=AssertionError("must not call unpooled connect")),
            ):
                async with host.private_session(req) as (session, meta, level):
                    assert level == "L3"
                    assert isinstance(session, FakeSession)
                async with host.private_session(req, lane="result-view") as (_, _, level):
                    assert level == "L3"
            assert req["controlledPrepares"] == {
                "taihua_work_log_create_prepare": {
                    "prepareCapability": "taihua.work_log.create.prepare",
                    "commitCapability": "taihua.work_log.create.commit",
                }
            }
            assert lanes_seen == ["private-session", "result-view"]
            assert list_tools_calls == []
        finally:
            await control.close()

    asyncio.run(exercise())


def test_workspace_queries_ack_backoff_on_unrecorded_and_transport_error_without_marking_acked(tmp_path):
    from concurrent.futures import Future
    import sqlite3
    from agentbridge.workspace.gateway import GatewayRequestError
    from nanobot_agentbridge.workspace_query_delivery import Claim, WorkspaceQueries

    db = sqlite3.connect(tmp_path / "tg.sqlite3")
    db.execute(
        """CREATE TABLE telegram_card_deliveries(
            bot INTEGER NOT NULL, chat INTEGER NOT NULL, dedupe_key TEXT NOT NULL,
            delivery TEXT NOT NULL, state TEXT NOT NULL, receipt INTEGER,
            PRIMARY KEY(bot,chat,dedupe_key))"""
    )

    class StubExecutor:
        def __init__(self):
            self.submitted = []

        def submit(self, fn, *args, **kwargs):
            fut = Future()
            fut.channel_timing = {}
            self.submitted.append((fn, args, kwargs, fut))
            return fut

    exec_stub = StubExecutor()
    pilot = SimpleNamespace(
        db=db,
        bot_id=101,
        control_executor=exec_stub,
        gateway=SimpleNamespace(_request=lambda *a, **kw: None),
        diagnostics=SimpleNamespace(record=lambda *a, **kw: None, flush=lambda: None),
    )
    queries = WorkspaceQueries(SimpleNamespace(pilot=pilot, idle=None))
    claim = Claim(
        chat=501,
        binding={"endpoint_id": "ep-tg", "endpoint_key": "telegram:101:501", "user_subject": "u1"},
        digest="d1",
        delivery="deliv-expired-1",
        attempt=5,
        task="task-1",
        pairing="a" * 64,
    )
    with db:
        db.execute(
            "INSERT INTO telegram_card_deliveries VALUES(?,?,?,?,'delivery_unknown',NULL)",
            (101, 501, claim.dedupe_key, claim.delivery),
        )
        db.execute(
            """INSERT INTO telegram_workspace_query_attempts
            (bot,chat,delivery,attempt,retry_seconds,not_before,claim_json,acknowledged,next_ack)
            VALUES(?,?,?,?,NULL,NULL,'{}',0,0)""",
            (101, 501, claim.delivery, claim.attempt),
        )

    def read_row():
        return db.execute(
            "SELECT acknowledged, next_ack FROM telegram_workspace_query_attempts WHERE delivery=?",
            (claim.delivery,),
        ).fetchone()

    base = 10000.0
    with patch("nanobot_agentbridge.workspace_query_delivery.time.time", return_value=base):
        # 1st failure: recorded=False -> 5s backoff, acknowledged stays 0
        f1 = Future()
        f1.channel_timing = {}
        f1.set_result({"recorded": False})
        queries._complete(claim, "ack", f1)
        assert read_row() == (0, base + 5)

        # 2nd failure: recorded=False -> 10s backoff
        f2 = Future()
        f2.channel_timing = {}
        f2.set_result({"recorded": False})
        queries._complete(claim, "ack", f2)
        assert read_row() == (0, base + 10)

        # 3rd failure: transport error -> 20s backoff
        f3 = Future()
        f3.channel_timing = {}
        f3.set_exception(GatewayRequestError("UNAVAILABLE", "down"))
        queries._complete(claim, "ack", f3)
        assert read_row() == (0, base + 20)

        # Repeated failures cap at 1800s (30 minutes)
        for _ in range(10):
            fx = Future()
            fx.channel_timing = {}
            fx.set_result({"recorded": False})
            queries._complete(claim, "ack", fx)
        assert read_row() == (0, base + 1800)

        # Successful ack marks acknowledged=1 and clears backoff state
        ok = Future()
        ok.channel_timing = {}
        ok.set_result({"recorded": True})
        queries._complete(claim, "ack", ok)
        assert read_row()[0] == 1
        assert queries._ack_failures == {}
    db.close()


def test_telegram_idle_long_poll_uses_six_second_wait(tmp_path):
    from agentbridge.workspace.nanobot_gateway import NanoBotGatewayClient
    from nanobot_agentbridge.telegram import TelegramPilot

    pilot = object.__new__(TelegramPilot)
    pilot.bot_id = 101
    pilot.host_type = "nanobot"
    pilot.next_notifications = 0.0
    pilot.next_workspace_images = 1e18
    pilot._mirror_peers_cache = set()
    pilot._discover_mirror_peers = lambda: [501]
    pilot.gateway = object.__new__(NanoBotGatewayClient)
    pilot.db = __import__("sqlite3").connect(":memory:")
    pilot.db.row_factory = __import__("sqlite3").Row
    pilot.db.execute("CREATE TABLE messages(bot INTEGER, chat INTEGER, state TEXT, run_id TEXT)")
    scheduled = []
    pilot.terminal = SimpleNamespace(
        drain_polls=lambda: None,
        idle=None,
        pending_polls={},
        schedule_poll=lambda chat, route, digest, wait_seconds=0: scheduled.append((chat, wait_seconds)),
    )
    pilot._binding = lambda chat: ({"endpoint_id": "ep-1"}, "digest-1")
    pilot._poll_notifications()
    assert scheduled == [(501, 6)]
    pilot.db.close()
