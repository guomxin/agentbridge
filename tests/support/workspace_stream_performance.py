"""Paired, isolated replay of public host deltas through real HTTP and SQLite.

Use --baseline with a saved pre-change nanobot_gateway.py. The model and host
HTTP service are synthetic; both host ledgers, gateway implementations and the
central dispatch store are real. No production credentials or business tools
are used. A configurable per-snapshot delay models slow central persistence;
it is reported separately from measured SQLite time, never as measured fsync.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import math
from pathlib import Path
import secrets
import sqlite3
import statistics
import sys
from tempfile import TemporaryDirectory
import threading
import time


ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "integrations/nanobot-agentbridge", ROOT / "integrations/pi-agentbridge"):
    sys.path.insert(0, str(path))

from agentbridge.workspace import nanobot_gateway as candidate
from agentbridge.workspace.stores import WorkspaceStore
from nanobot_agentbridge.runs import RunCoordinator
from pi_agentbridge.ledger import Ledger


BINDING = {"user_subject": "synthetic-owner", "endpoint_id": "synthetic-endpoint",
           "endpoint_key": "workspace:synthetic", "session_key": "synthetic-session",
           "credential_ref": "synthetic-credential"}
INSTANCE = "synthetic-stream-replay"
KEY = "synthetic-original-query"


def load_baseline(path):
    spec = importlib.util.spec_from_file_location("agentbridge.workspace._stream_before", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def seed_host(path, host, fragments):
    path.mkdir(mode=0o700)
    timings, statements = [], Counter()

    def trace(sql):
        statements[sql.split(None, 1)[0]] += 1

    def emit_all(emit):
        for fragment in fragments:
            started = time.perf_counter()
            emit(fragment)
            timings.append((time.perf_counter() - started) * 1000)
        return "".join(fragments)

    if host == "nanobot":
        ledger = RunCoordinator(path)
        ledger._db.set_trace_callback(trace)

        async def execute(_run, emit):
            return emit_all(emit)

        accepted = ledger.accept(subject=BINDING["user_subject"], endpoint=BINDING["endpoint_id"],
            conversation=BINDING["session_key"], request_key=KEY, payload_digest="synthetic-digest", execute=execute)
        run = accepted["run_id"]
        await ledger._tasks[run]
        db_path, table, run_column = path / "runs.sqlite3", "run_events", "run_id"
    else:
        ledger = Ledger(path, INSTANCE)
        ledger.db.set_trace_callback(trace)

        async def execute(_run, _history, emit):
            return emit_all(lambda fragment: emit("delta", fragment))

        bound = json.dumps(list(BINDING.values()))
        accepted = ledger.accept(BINDING["user_subject"], bound, KEY, "synthetic-digest", "synthetic prompt", execute)
        run = accepted["id"]
        await ledger.active[run]
        db_path, table, run_column = path / "pi-runs.sqlite3", "events", "run"
    await ledger.close()
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as db:
        rows = db.execute(f"SELECT kind,text FROM {table} WHERE {run_column}=? ORDER BY sequence", (run,)).fetchall()
    assert [kind for kind, _ in rows] == ["accepted", *(["delta"] * len(fragments)), "completed"]
    assert "".join(text for kind, text in rows if kind == "delta") == "".join(fragments)
    return {"path": db_path, "table": table, "column": run_column, "run": run,
            "answer": "".join(fragments), "write_ms": sum(timings), "write_max_ms": max(timings),
            "transactions": statements["COMMIT"], "delta_transactions": len(timings)}


@contextmanager
def host_http(source, token, transport_delay_ms):
    calls = Counter()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.headers.get("Authorization") != "Bearer " + token:
                self.send_error(401)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if (body.get("instance") != INSTANCE or body.get("binding") != BINDING
                    or body.get("requestKey") != KEY):
                self.send_error(403)
                return
            action = self.path.removeprefix("/v1/")
            calls[action] += 1
            time.sleep(transport_delay_ms / 1000)
            if action == "accept":
                # Replays the already accepted receipt. Generation completed
                # before the first event read: the backlog under investigation.
                result = {"runId": source["run"], "state": "accepted"}
            elif action == "events" and body.get("runId") == source["run"]:
                with sqlite3.connect(f"file:{source['path']}?mode=ro", uri=True) as db:
                    db.row_factory = sqlite3.Row
                    rows = db.execute(f"SELECT sequence,kind,text FROM {source['table']} "
                        f"WHERE {source['column']}=? AND sequence>? ORDER BY sequence LIMIT 200",
                        (source["run"], body["after"])).fetchall()
                result = {"events": [dict(row) for row in rows], "answer": source["answer"]}
            else:
                self.send_error(400)
                return
            payload = json.dumps({"instance": INSTANCE, "hostType": source["host"],
                "adapterVersion": "synthetic-version", **result}, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.02), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            thread.join(timeout=2)


def central_store(path, host):
    store = WorkspaceStore(path)
    now = datetime.now(timezone.utc).isoformat()
    with store._connect() as db:
        # Only the dispatch store is exercised; this fixture account cannot log in.
        db.execute("INSERT INTO workspace_accounts VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
            ("synthetic-account", "synthetic", "not-a-login-hash", BINDING["user_subject"],
             BINDING["endpoint_id"], BINDING["endpoint_key"], BINDING["session_key"], "active", now, now))
    original, reused = store.create_host_dispatch(account_id="synthetic-account", user_subject=BINDING["user_subject"],
        agent_host=host, host_binding_ref=BINDING["endpoint_key"], origin_endpoint_id=BINDING["endpoint_id"],
        conversation_ref=BINDING["session_key"], message_key="synthetic-message", payload_hash="a" * 64,
        idempotency_key=KEY, deadline_seconds=300)
    assert not reused
    claimed = store.claim_next_host_dispatch(account_id="synthetic-account", claim_owner="synthetic-replay")
    assert claimed["dispatch_id"] == original["dispatch_id"]
    return store, claimed


def replay(module, host, count, *, write_delay_ms, transport_delay_ms):
    with TemporaryDirectory(prefix="agentbridge-stream-replay-") as tmp:
        root = Path(tmp)
        setup = time.perf_counter()
        fragments = [f"合成{i}🙂" for i in range(count)]
        source = asyncio.run(seed_host(root / "host", host, fragments))
        source["host"] = host
        store, dispatch = central_store(root / "central.sqlite3", host)
        token = secrets.token_hex(32)
        token_path = root / "service-token"
        token_path.write_text(token)
        token_path.chmod(0o600)
        kwargs = {"token_file": token_path, "instance_id": INSTANCE}
        with host_http(source, token, transport_delay_ms) as (url, requests):
            client = (module.PiGatewayClient(url=url, **kwargs, adapter_version="synthetic-version")
                      if host == "pi" else module.NanoBotGatewayClient(url=url, **kwargs))
            setup_ms = (time.perf_counter() - setup) * 1000
            snapshots, sqlite_ms, first_ms, final = 0, 0.0, None, None
            # The source's complete authoritative answer and all old events are
            # available at this instant. Setup/model generation is not timed as tail.
            started = time.perf_counter()
            for item in client.send_dispatch({"idempotency_key": KEY}, BINDING, "synthetic prompt", [], None):
                if item["type"] == "accepted":
                    dispatch = store.mark_host_dispatch_accepted(dispatch["dispatch_id"],
                        claim_token=dispatch["claim_token"], run_id=item["runId"], status="accepted")
                elif item.get("state") == "delta":
                    snapshots += 1
                    time.sleep(write_delay_ms / 1000)
                    before_write = time.perf_counter()
                    store.append_host_dispatch_stream_event(dispatch["dispatch_id"], claim_token=dispatch["claim_token"],
                        event_name="host_chat_delta", payload=item)
                    sqlite_ms += (time.perf_counter() - before_write) * 1000
                    if first_ms is None:
                        first_ms = (time.perf_counter() - started) * 1000
                elif item.get("state") == "final":
                    assert item["text"] == source["answer"]
                    store.finish_host_dispatch(dispatch["dispatch_id"], claim_token=dispatch["claim_token"],
                        state="completed", event=item)
                    final = item
                else:
                    raise AssertionError("Unexpected replay event")
            tail_ms = (time.perf_counter() - started) * 1000
            assert final is not None and requests == {"accept": 1, "events": 2}
        reopened = WorkspaceStore(store.db_path)
        rows = reopened.list_host_dispatch_events(dispatch["dispatch_id"], limit=1000)
        deltas = [row for row in rows if row["event_name"] == "host_chat_delta"]
        terminal = [row for row in rows if row["event_name"] == "host_dispatch_completed"]
        assert len(deltas) == snapshots and len(terminal) == 1
        assert deltas[0]["payload"]["text"] == fragments[0]
        assert deltas[-1]["payload"]["text"] == terminal[0]["payload"]["text"] == source["answer"]
        assert reopened.get_host_dispatch(dispatch["dispatch_id"])["state"] == "completed"
        return {"host": host, "source_deltas": count, "central_text_transactions": snapshots,
                "first_text_ms": first_ms, "tail_ms": tail_ms, "central_sqlite_ms": sqlite_ms,
                "injected_write_delay_ms": snapshots * write_delay_ms,
                "host_delta_write_ms": source["write_ms"], "host_max_delta_write_ms": source["write_max_ms"],
                "host_transactions": source["transactions"], "host_delta_transactions": source["delta_transactions"],
                "setup_ms": setup_ms, "http_requests": dict(requests), "verified": True}


def distribution(values):
    ordered = sorted(values)
    return {"p50": statistics.median(ordered), "p95": ordered[math.ceil(len(ordered) * .95) - 1], "max": max(ordered)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--write-delay-ms", type=float, default=10)
    parser.add_argument("--transport-delay-ms", type=float, default=20)
    args = parser.parse_args()
    if args.rounds < 1 or min(args.write_delay_ms, args.transport_delay_ms) < 0:
        parser.error("Invalid replay bounds")
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    baseline = load_baseline(args.baseline)
    hashes = {"before": hashlib.sha256(args.baseline.read_bytes()).hexdigest(),
              "after": hashlib.sha256(Path(candidate.__file__).read_bytes()).hexdigest()}
    samples = []
    for host, count in (("nanobot", 321), ("pi", 366)):
        for iteration in range(args.rounds):
            order = ("before", "after") if iteration % 2 == 0 else ("after", "before")
            for arm in order:
                try:
                    result = replay(baseline if arm == "before" else candidate, host, count,
                                    write_delay_ms=args.write_delay_ms, transport_delay_ms=args.transport_delay_ms)
                    sample = {"iteration": iteration, "arm": arm, **result}
                except Exception as exc:
                    sample = {"iteration": iteration, "arm": arm, "host": host,
                              "verified": False, "error_type": type(exc).__name__}
                    samples.append(sample)
                    (args.output / "samples.json").write_text(json.dumps(samples, indent=2))
                    raise
                samples.append(sample)
                (args.output / "samples.json").write_text(json.dumps(samples, indent=2))
            print(json.dumps({"host": host, "pair": iteration + 1, "rounds": args.rounds}), flush=True)
    summary = {"schema": "agentbridge.workspace-stream-benchmark.v1", "source_hashes": hashes,
        "rounds_per_arm_and_host": args.rounds, "write_delay_ms_per_snapshot": args.write_delay_ms,
        "transport_delay_ms_per_http_request": args.transport_delay_ms,
        "limits": "Synthetic completed backlog; real local host ledgers, gateway HTTP and central dispatch SQLite. "
                  "No model, OA, Telegram or browser; fixture setup excluded from tail. Injection is not measured fsync.",
        "results": {}}
    for host in ("nanobot", "pi"):
        arms = {}
        for arm in ("before", "after"):
            rows = [row for row in samples if row["host"] == host and row["arm"] == arm]
            arms[arm] = {"failures": sum(not row["verified"] for row in rows), **{
                metric: distribution([row[metric] for row in rows]) for metric in (
                    "first_text_ms", "tail_ms", "central_sqlite_ms", "central_text_transactions",
                    "host_delta_write_ms", "host_max_delta_write_ms", "host_delta_transactions", "setup_ms")}}
        arms["goals"] = {
            "tail_p95_under_2s": arms["after"]["tail_ms"]["p95"] <= 2000,
            "text_transactions_reduced_at_least_80pct": arms["after"]["central_text_transactions"]["max"] <= .2 * arms["before"]["central_text_transactions"]["p50"],
            "first_text_p95_regression_under_300ms": arms["after"]["first_text_ms"]["p95"] - arms["before"]["first_text_ms"]["p95"] <= 300,
        }
        summary["results"][host] = arms
    assert hashlib.sha256(Path(candidate.__file__).read_bytes()).hexdigest() == hashes["after"]
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
