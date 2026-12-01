"""Paired local channel scheduling measurements; no real Bot, MCP or OA calls.

Run with the repository Python: -m tests.support.channel_latency_probe --output PATH.
The baseline modules are read from the explicitly named Git commit. Network
delays are identical injected waits, and each sample uses a fresh durable ledger.
This measures scheduling and ordering, not production transport or client paint.
"""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from types import ModuleType, SimpleNamespace
from uuid import UUID

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "integrations/nanobot-agentbridge/nanobot_agentbridge"
sys.path.insert(0, str(PACKAGE.parent))

from nanobot_agentbridge.notifications import TerminalMessages
from nanobot_agentbridge.telegram import TelegramPilot
from nanobot_agentbridge.workspace_query_delivery import WorkspaceQueries

RPC = .03
CARD = .20
BOT = .01
ADMISSION = .30
OWNER_TICK = .25


def baseline_module(revision, filename):
    relative = (PACKAGE / filename).relative_to(ROOT).as_posix()
    code = subprocess.check_output(["git", "show", f"{revision}:{relative}"], cwd=ROOT).decode()
    name = "nanobot_agentbridge._baseline_latency_" + filename.removesuffix(".py")
    module = ModuleType(name)
    module.__package__ = "nanobot_agentbridge"
    module.__file__ = str(PACKAGE / filename)
    sys.modules[name] = module
    exec(compile(code, module.__file__, "exec"), module.__dict__)
    return module, hashlib.sha256(code.encode()).hexdigest()


def guid(number):
    return str(UUID(int=number))


def expires():
    return (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()


def outbound(cls, host, candidate):
    """One slow card, one text, one completed-business notification are ready together."""
    owner = threading.get_ident()
    identities = {guid(1): "card", guid(2): "text", guid(3): "terminal"}
    sent, acknowledgements, stages = {}, {}, []
    binding = {"user_subject": "synthetic", "endpoint_id": guid(20), "credential_ref": "synthetic-local"}
    with tempfile.TemporaryDirectory() as directory:
        db = sqlite3.connect(Path(directory) / "channel.db")
        db.row_factory = sqlite3.Row
        pilot = SimpleNamespace(db=db, host_type=host, bot_id=8001, wake=threading.Event(),
            navigation=SimpleNamespace(remember=lambda *_: None), _binding=lambda _: (binding, "digest"))

        def request(route, body, **options):
            assert threading.get_ident() != owner
            kind = identities[body["deliveryId"]]
            action = body["action"]
            time.sleep(CARD if kind == "card" and action == "issue" else RPC)
            stages.append((kind, action))
            if action == "ack":
                assert body["outcome"] == "sent"
                acknowledgements[kind] = time.monotonic()
                return {"recorded": True}
            if action == "begin":
                return {"allowed": True}
            result = {"available": True, "leaseExpiresAt": expires(), "publicText": kind}
            if kind == "card":
                result["resultView"] = {"sourceTaskId": guid(11), "selectionAvailable": True,
                    "sourceExpiresAt": expires(), "expiresAt": expires(),
                    "url": "https://fixture.invalid/results/" + "a" * 43}
            elif kind == "terminal":
                result.update(sourceEventId=guid(13), sourceTaskId=guid(14), notificationKind="public_status")
            return result

        def send(method, **params):
            assert threading.get_ident() == owner and method == "sendMessage"
            time.sleep(BOT)
            kind = "card" if params.get("reply_markup") else params["text"]
            assert kind not in sent
            sent[kind] = time.monotonic()
            return {"chat": {"id": 501, "type": "private"}, "from": {"id": 8001}, "message_id": len(sent) + 100}

        pilot.gateway, pilot.api = SimpleNamespace(_request=request), SimpleNamespace(call=send)
        terminal = TerminalMessages(pilot)
        terminal.workspace_queries.executor.shutdown()
        queries = terminal.workspace_queries = cls(terminal)
        queries.executor.submit(lambda: None).result(timeout=2)
        events = [
            {"kind": "workspace_query_v2", "deliveryId": guid(1), "sourceTaskId": guid(11)},
            {"kind": "workspace_text_v2", "deliveryId": guid(2), "sourceEntryId": guid(12), "partIndex": 1, "partCount": 1},
            {"kind": "host_notification_v2", "deliveryId": guid(3), "sourceEventId": guid(13),
             "sourceTaskId": guid(14), "notificationKind": "public_status"},
        ]
        start = time.monotonic()
        try:
            for event in events:
                queries.claim(501, binding, "digest", {**event, "attempt": 1, "pairingRef": "a" * 64})
            while queries.pending:
                assert time.monotonic() - start < 5
                pilot.wake.clear()
                queries.drain()
                if queries.pending:
                    if candidate:
                        pilot.wake.wait(OWNER_TICK)
                    else:
                        time.sleep(OWNER_TICK)
            assert set(sent) == set(acknowledgements) == {"card", "text", "terminal"}
            for kind in sent:
                assert [action for item, action in stages if item == kind] == ["issue", "begin", "ack"]
            assert db.execute("SELECT count(*) FROM telegram_workspace_query_attempts WHERE acknowledged=1").fetchone()[0] == 3
            return {f"{kind}_{stage}_ms": round((stamp - start) * 1000, 3)
                for stage, samples in (("bot_receipt", sent), ("central_ack", acknowledgements)) for kind, stamp in samples.items()}
        finally:
            queries.executor.shutdown()
            terminal.claim_executor.shutdown()
            if terminal.workspace_results:
                terminal.workspace_results.executor.shutdown()
            db.close()


def intake(cls, host):
    """Local intake to central user receipt with a fixed slow admission reply."""
    binding = {"user_subject": "synthetic", "endpoint_id": guid(20), "endpoint_key": "telegram:8001:501",
               "session_key": "synthetic-conversation", "credential_ref": "synthetic-local"}
    received = []
    class Gateway:
        host_type = host
        def verify_telegram_binding(self, value):
            time.sleep(RPC)
            return value == binding
        def _request(self, route, body, **kwargs):
            assert route == "telegram-received-source"
            time.sleep(RPC)
            return {"accepted": True, "generationScoped": False}
        def send_dispatch(self, *args):
            time.sleep(ADMISSION)
            yield {"type": "accepted", "runId": guid(30)}
        def dispatch_evidence(self, *args):
            time.sleep(RPC)
            return {"prompt_observed": True, "observed_run_id": guid(30), "state": "accepted",
                    "has_result_view": False, "has_private_card": False}
        def publish_telegram_timeline(self, original, message, role, text, run, receipts, **options):
            assert original == binding and role == "user" and text == "合成待办查询"
            time.sleep(RPC)
            received.append(time.monotonic())
            return True
    with tempfile.TemporaryDirectory() as directory:
        pilot = cls(Path(directory) / "channel.db", api=SimpleNamespace(call=lambda *_args, **_kwargs: True),
            bot_id=8001, instance="fixture", gateway=Gateway(), bindings=lambda: {"501": binding},
            sender_subject=lambda chat: "synthetic" if chat == 501 else None)
        pilot._binding(501)  # Warm the route, outside the measured interval.
        start = time.monotonic()
        try:
            pilot.ingest({"update_id": 1, "message": {"message_id": 9, "date": int(time.time()),
                "chat": {"id": 501, "type": "private"}, "from": {"id": 501, "is_bot": False}, "text": "合成待办查询"}})
            pilot.reconcile()
            until = start + 5
            while not received:
                assert time.monotonic() < until
                pilot.wake.wait(.01) if hasattr(pilot, "wake") else time.sleep(.01)
                pilot.reconcile()
            assert len(received) == 1
            return {"local_intake_to_central_user_ms": round((received[0] - start) * 1000, 3)}
        finally:
            if getattr(pilot, "result_cards", None):
                executor = getattr(pilot.result_cards, "executor", None)
                if executor:
                    executor.shutdown()
            executor = getattr(pilot.timeline, "executor", None)
            if executor:
                executor.shutdown()
            pilot.media_projection.close()
            pilot.db.close()


def summary(rows):
    result = {}
    for key in rows[0]:
        values = sorted(row[key] for row in rows)
        result[key] = {"median": round(statistics.median(values), 3),
            "p95": values[math.ceil(.95 * len(values)) - 1], "max": max(values)}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="6cb3b3caa71b")
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    previous, query_hash = baseline_module(args.baseline, "workspace_query_delivery.py")
    old_timeline, timeline_hash = baseline_module(args.baseline, "telegram_timeline.py")
    old_telegram, telegram_hash = baseline_module(args.baseline, "telegram.py")
    old_telegram.TelegramTimeline = old_timeline.TelegramTimeline
    report = {"baseline": args.baseline, "rounds_per_host_and_version": args.rounds,
        "scope": "Local channel scheduling with fixed synthetic RPC and Bot delays; no production MCP/OA, client rendering, or Telegram network.",
        "excluded": ["cold MCP authentication", "Telegram message date to actual local receipt", "central receipt to client visible", "real model/OA execution"],
        "injected_seconds": {"rpc": RPC, "slow_card_issue": CARD, "bot_send": BOT,
                             "model_admission_reply": ADMISSION, "owner_tick_cap": OWNER_TICK},
        "baseline_source_sha256": {"workspace_query_delivery.py": query_hash, "telegram_timeline.py": timeline_hash, "telegram.py": telegram_hash},
        "candidate_source_sha256": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in PACKAGE.glob("*.py")
                                    if path.name in {"workspace_query_delivery.py", "telegram_timeline.py", "telegram.py", "channel_work.py",
                                        "channel_steps.py", "notifications.py", "telegram_result_cards.py", "native_cards.py", "native_card_closures.py",
                                        "chat_mirror.py", "watch_delivery.py", "telegram_files.py", "pi_workspace_images.py"}},
        "business_reads": 0, "business_writes": 0, "results": {}}
    for host in ("nanobot", "pi"):
        rows = {"baseline": [], "candidate": []}
        failures = {"baseline": 0, "candidate": 0}
        for number in range(args.rounds):
            versions = ("baseline", "candidate") if number % 2 == 0 else ("candidate", "baseline")
            for version in versions:
                candidate = version == "candidate"
                try:
                    record = outbound(WorkspaceQueries if candidate else previous.WorkspaceQueries, host, candidate)
                    record.update(intake(TelegramPilot if candidate else old_telegram.TelegramPilot, host))
                    rows[version].append(record)
                except Exception:
                    failures[version] += 1
                    raise
        report["results"][host] = {version: {"failures": failures[version], "samples": values,
            "summary_ms": summary(values), "expected_bot_sends_per_round": 3} for version, values in rows.items()}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({host: {version: value["summary_ms"] for version, value in versions.items()}
                      for host, versions in report["results"].items()}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
