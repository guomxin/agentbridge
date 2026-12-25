"""One owner per Pi instance. Only public conversation text enters the run journal."""

import asyncio
import fcntl
import hashlib
import json
import logging
import math
import re
import sqlite3
import time
from types import SimpleNamespace
from uuid import uuid4


def _transport_helpers():
    try:
        from nanobot_agentbridge import turn_transport as tt
        return tt
    except ModuleNotFoundError:
        pass

    _token = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
    _modes = frozenset({"none", "pre_admission_retry", "reconcile_only"})

    def _safe(value, default=None):
        if isinstance(value, str) and _token.fullmatch(value):
            return value
        return default

    def _policy(*, last_confirmed_stage="", failure_stage="", failure_category="",
                terminal_state="unknown", has_run=True, has_task=False):
        if terminal_state in {"completed", "stopped"}:
            return "none"
        if not has_run and not has_task and failure_stage in {"intake", "reception", "admission_bind"}:
            if failure_category in {"connect", "admission_unavailable"}:
                return "pre_admission_retry"
        return "reconcile_only"

    def _lifecycle(*, last_confirmed_stage="", failure_stage=None, terminal_state="unknown", has_run=True):
        if not has_run:
            return "unadmitted"
        if terminal_state == "completed":
            return "confirmed"
        if terminal_state == "stopped":
            return "failed"
        if last_confirmed_stage in {"answer_generated", "completed"}:
            return "answer_generated"
        if last_confirmed_stage in {"tool_started", "tool_finished", "tool_result_sent", "model_after_tool", "task", "lease"}:
            return "tool_executed"
        return "admitted" if terminal_state == "accepted" else "failed"

    class _NoWorkerFailure(Exception):
        stage = "worker"

    return SimpleNamespace(
        RECOVERY_MODES=_modes,
        WorkerFailure=_NoWorkerFailure,
        sanitize_stage=lambda value, default="worker": _safe(value, default),
        sanitize_category=lambda value, default="other": _safe(value, default),
        sanitize_tool_name=lambda value: _safe(value, None),
        sanitize_task_id=lambda value: _safe(value, None),
        recovery_policy=_policy,
        lifecycle_state=_lifecycle,
        category=lambda exc: "timeout" if isinstance(exc, TimeoutError) else "other",
        phase=lambda exc: "worker",
    )


class Conflict(ValueError):
    pass


class UnconfirmedOperation(Exception):
    """The private coordinator could not verify the original business effect."""


class Ledger:
    def __init__(self, directory, instance):
        self.lock = (directory / "pi.lock").open("ab")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.db = sqlite3.connect(directory / "pi-runs.sqlite3")
            self.db.row_factory = sqlite3.Row
            self.db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS owner(instance TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS runs(
                    id TEXT PRIMARY KEY, subject TEXT NOT NULL, binding TEXT NOT NULL,
                    key TEXT NOT NULL, digest TEXT NOT NULL, prompt TEXT NOT NULL, answer TEXT,
                    state TEXT NOT NULL, UNIQUE(subject,key));
                CREATE TABLE IF NOT EXISTS events(
                    sequence INTEGER PRIMARY KEY, run TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS run_events ON events(run,sequence);
                CREATE TABLE IF NOT EXISTS history_usage(run TEXT PRIMARY KEY, usage TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS excluded_history(run TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS run_diagnostics(
                    run TEXT PRIMARY KEY,
                    request_key_sha256 TEXT NOT NULL,
                    task_id TEXT,
                    last_confirmed_stage TEXT NOT NULL,
                    last_tool TEXT,
                    failure_stage TEXT,
                    failure_category TEXT,
                    terminal_state TEXT NOT NULL,
                    recovery_allowed TEXT NOT NULL,
                    updated_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS run_steps(
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    run TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    tool TEXT,
                    category TEXT,
                    task_id TEXT,
                    recorded_at REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS run_steps_order ON run_steps(run, sequence);
                CREATE TABLE IF NOT EXISTS admission_diagnostics(
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_key_sha256 TEXT NOT NULL,
                    endpoint_sha256 TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    category TEXT NOT NULL,
                    recovery_allowed TEXT NOT NULL,
                    recorded_at REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS admission_diag_lookup ON admission_diagnostics(request_key_sha256, endpoint_sha256, sequence);
            """)
            now = time.time()
            with self.db:
                owner = self.db.execute("SELECT instance FROM owner").fetchone()
                if owner and owner[0] != instance:
                    raise ValueError("Pi state belongs to a different instance")
                self.db.execute("INSERT OR IGNORE INTO owner VALUES(?)", (instance,))
                abandoned = self.db.execute("SELECT id, key FROM runs WHERE state='accepted'").fetchall()
                self.db.execute("INSERT INTO events(run,kind,text) SELECT id,'unknown','' FROM runs WHERE state='accepted'")
                self.db.execute("UPDATE runs SET state='unknown' WHERE state='accepted'")
                for row in abandoned:
                    existing = self.db.execute(
                        "SELECT last_confirmed_stage, task_id, last_tool FROM run_diagnostics WHERE run=?",
                        (row["id"],),
                    ).fetchone()
                    last_stage = existing["last_confirmed_stage"] if existing else "accepted"
                    self.db.execute(
                        """INSERT INTO run_diagnostics
                           (run, request_key_sha256, task_id, last_confirmed_stage, last_tool,
                            failure_stage, failure_category, terminal_state, recovery_allowed, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, 'process_restart', 'unknown', 'reconcile_only', ?)
                           ON CONFLICT(run) DO UPDATE SET
                             failure_stage=excluded.failure_stage,
                             failure_category='process_restart',
                             terminal_state='unknown',
                             recovery_allowed='reconcile_only',
                             updated_at=excluded.updated_at""",
                        (
                            row["id"],
                            hashlib.sha256(row["key"].encode()).hexdigest(),
                            existing["task_id"] if existing else None,
                            last_stage,
                            existing["last_tool"] if existing else None,
                            last_stage,
                            now,
                        ),
                    )
        except BaseException:
            if hasattr(self, "db"):
                self.db.close()
            self.lock.close()
            raise
        self.active = {}
        self.locks = {}
        self._waiters = {}
        self._closed = False

    def lookup(self, binding, key):
        return self.db.execute("SELECT * FROM runs WHERE binding=? AND key=?", (binding, key)).fetchone()

    def snapshot(self, run, *, subject, endpoint, conversation):
        row = self.db.execute("SELECT * FROM runs WHERE id=? AND subject=?", (run, subject)).fetchone()
        if row is None:
            raise KeyError("Unknown run")
        principal, ep, _, session, _ = json.loads(row["binding"])
        if (principal, ep, session) != (subject, endpoint, conversation):
            raise KeyError("Unknown original binding")
        return row

    def reconcile_verified(self, run, *, subject, endpoint, conversation, task_id, operation=None, expected_capability="",
                           batch_snapshot=None, expected_batch_id=None, empty_plan=None, expected_plan_id=None):
        from nanobot_agentbridge.recovery import verified_answer
        row = self.snapshot(run, subject=subject, endpoint=endpoint, conversation=conversation)
        answer = verified_answer(subject, endpoint, task_id, operation, expected_capability, batch_snapshot, expected_batch_id,
                                 empty_plan=empty_plan, expected_plan_id=expected_plan_id)
        notified = False
        with self.db:
            changed = self.db.execute("UPDATE runs SET state='completed',answer=? WHERE id=? AND binding=? AND state='unknown'",
                                      (answer, run, row["binding"]))
            if changed.rowcount:
                notified = True
                self.event(run, "completed", "")
                self.db.execute(
                    """UPDATE run_diagnostics
                       SET task_id=COALESCE(?, task_id),
                           last_confirmed_stage='reconciled',
                           terminal_state='completed',
                           recovery_allowed='none',
                           updated_at=?
                       WHERE run=?""",
                    (task_id, time.time(), run),
                )
        if notified:
            self._notify(run)

    def accept(self, subject, binding, key, digest, prompt, execute):
        with self.db:
            found = self.db.execute("SELECT * FROM runs WHERE subject=? AND key=?", (subject, key)).fetchone()
            if found:
                if found["binding"] != binding or found["digest"] != digest:
                    raise Conflict("Pi request payload or binding changed")
                return found
            run = str(uuid4())
            self.db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,NULL,'accepted')", (run, subject, binding, key, digest, prompt))
            self.db.execute(
                """INSERT INTO run_diagnostics
                   (run, request_key_sha256, task_id, last_confirmed_stage, last_tool,
                    failure_stage, failure_category, terminal_state, recovery_allowed, updated_at)
                   VALUES (?, ?, NULL, 'accepted', NULL, NULL, NULL, 'accepted', 'none', ?)""",
                (run, hashlib.sha256(key.encode()).hexdigest(), time.time()),
            )
            self.event(run, "accepted", "")
        self.active[run] = asyncio.create_task(self._run(run, binding, execute))
        self.active[run].add_done_callback(lambda _: self.active.pop(run, None))
        return self.lookup(binding, key)

    def record_step(self, run, stage, *, tool=None, task_id=None, reason=None):
        tt = _transport_helpers()
        safe_stage = tt.sanitize_stage(stage, "worker")
        safe_tool = tt.sanitize_tool_name(tool)
        safe_task = tt.sanitize_task_id(task_id)
        safe_cat = tt.sanitize_category(reason) if reason is not None else None
        now = time.time()
        with self.db:
            row = self.db.execute("SELECT last_confirmed_stage FROM run_diagnostics WHERE run=?", (run,)).fetchone()
            if row is None:
                return
            count = self.db.execute("SELECT COUNT(*) FROM run_steps WHERE run=?", (run,)).fetchone()[0]
            if count < 64:
                self.db.execute(
                    "INSERT INTO run_steps(run, stage, tool, category, task_id, recorded_at) VALUES(?,?,?,?,?,?)",
                    (run, safe_stage, safe_tool, safe_cat, safe_task, now),
                )
            confirmed = row["last_confirmed_stage"] if safe_stage in {"tool_error", "model_error"} else safe_stage
            self.db.execute(
                """UPDATE run_diagnostics
                   SET last_confirmed_stage=?,
                       last_tool=COALESCE(?, last_tool),
                       task_id=COALESCE(?, task_id),
                       updated_at=?
                   WHERE run=?""",
                (confirmed, safe_tool, safe_task, now, run),
            )

    def record_admission_failure(self, request_key, endpoint, *, stage, failure_category, recovery_allowed=None):
        tt = _transport_helpers()
        safe_stage = tt.sanitize_stage(stage, "admission_bind")
        safe_cat = tt.sanitize_category(failure_category, "other")
        safe_recovery = (
            recovery_allowed if recovery_allowed in tt.RECOVERY_MODES
            else tt.recovery_policy(
                last_confirmed_stage="intake",
                failure_stage=safe_stage,
                failure_category=safe_cat,
                terminal_state="admission_unknown",
                has_run=False,
            )
        )
        with self.db:
            self.db.execute(
                """INSERT INTO admission_diagnostics
                   (request_key_sha256, endpoint_sha256, stage, category, recovery_allowed, recorded_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    hashlib.sha256(str(request_key).encode()).hexdigest(),
                    hashlib.sha256(str(endpoint).encode()).hexdigest(),
                    safe_stage,
                    safe_cat,
                    safe_recovery,
                    time.time(),
                ),
            )

    def admission_diagnostic(self, request_key, *, endpoint):
        row = self.db.execute(
            """SELECT stage, category, recovery_allowed, recorded_at FROM admission_diagnostics
               WHERE request_key_sha256=? AND endpoint_sha256=?
               ORDER BY sequence DESC LIMIT 1""",
            (hashlib.sha256(str(request_key).encode()).hexdigest(), hashlib.sha256(str(endpoint).encode()).hexdigest()),
        ).fetchone()
        if row is None:
            return None
        return {
            "stage": row["stage"],
            "category": row["category"],
            "recoveryAllowed": row["recovery_allowed"],
            "recordedAt": row["recorded_at"],
        }

    def diagnostic(self, run, *, subject=None, endpoint=None, conversation=None):
        if subject is not None:
            self.snapshot(run, subject=subject, endpoint=endpoint, conversation=conversation)
        row = self.db.execute(
            """SELECT request_key_sha256, task_id, last_confirmed_stage, last_tool,
                      failure_stage, failure_category, terminal_state, recovery_allowed, updated_at
               FROM run_diagnostics WHERE run=?""",
            (run,),
        ).fetchone()
        if row is None:
            return None
        steps = [
            {k: step[k] for k in ("sequence", "stage", "tool", "category", "task_id") if step[k] is not None}
            for step in self.db.execute(
                "SELECT sequence, stage, tool, category, task_id FROM run_steps WHERE run=? ORDER BY sequence",
                (run,),
            ).fetchall()
        ]
        tt = _transport_helpers()
        return {
            "runId": run,
            "requestKeySha256": row["request_key_sha256"],
            "taskId": row["task_id"],
            "lifecycleState": tt.lifecycle_state(
                last_confirmed_stage=row["last_confirmed_stage"],
                failure_stage=row["failure_stage"],
                terminal_state=row["terminal_state"],
                has_run=True,
            ),
            "lastConfirmedStage": row["last_confirmed_stage"],
            "lastTool": row["last_tool"],
            "failureStage": row["failure_stage"],
            "failureCategory": row["failure_category"],
            "terminalState": row["terminal_state"],
            "recoveryAllowed": row["recovery_allowed"],
            "updatedAt": row["updated_at"],
            "steps": steps,
        }

    async def _run(self, run, binding, execute):
        stage = "admission"
        try:
            async with self.locks.setdefault(binding, asyncio.Lock()):
                rows = self.db.execute("""SELECT r.prompt,r.answer,u.usage FROM runs r LEFT JOIN history_usage u ON u.run=r.id
                    WHERE r.binding=? AND r.state='completed'
                      AND NOT EXISTS (SELECT 1 FROM excluded_history x WHERE x.run=r.id)
                    ORDER BY r.rowid DESC LIMIT 20""", (binding,)).fetchall()
                history, size = [], 0
                for row in rows:
                    size += len(row["prompt"]) + len(row["answer"])
                    if size > 64_000:
                        break
                    history.append({**dict(row), "usage": json.loads(row["usage"]) if row["usage"] else None})
                stage = "model"
                def emit(kind, text):
                    nonlocal stage
                    if kind in ("tool_started", "tool_finished", "delta"):
                        stage = kind
                    with self.db:
                        self.event(run, kind, text)
                    self._notify(run)
                    if kind in ("tool_started", "tool_finished"):
                        self.record_step(run, kind, tool=text)
                answer = await execute(run, history[::-1], emit)
        except asyncio.CancelledError:
            self.finish(run, "unknown", failure_stage=stage, failure_category="cancelled")
            raise
        except UnconfirmedOperation:
            self.finish(run, "unknown", "中央尚未核验原任务的业务结果，请在原任务中核对。",
                        failure_stage=stage, failure_category="unconfirmed_operation")
        except Exception as exc:
            # Internal diagnostics only. No exception text, arguments, answer or binding.
            tt = _transport_helpers()
            category = tt.category(exc)
            f_stage = exc.stage if isinstance(exc, tt.WorkerFailure) else tt.phase(exc)
            if f_stage == "worker":
                f_stage = stage
            self.finish(run, "unknown", failure_stage=f_stage, failure_category=category)
            logging.getLogger(__name__).warning("Pi result unknown run=%s last_stage=%s category=%s",
                                               run, stage, category)
        else:
            self.finish(run, "completed", answer)

    def _notify(self, run):
        waiters = self._waiters.get(run)
        if waiters:
            for waiter in tuple(waiters):
                waiter.set()

    def event(self, run, kind, text):
        self.db.execute("INSERT INTO events(run,kind,text) VALUES(?,?,?)", (run, kind, text))

    def exclude_from_history(self, run):
        """Keep delivery receipts for this run out of subsequent private model inputs."""
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO excluded_history(run) VALUES(?)", (run,))

    def record_usage(self, run, usage):
        if not isinstance(usage, dict) or not isinstance(usage.get("cost"), dict):
            return
        counts = {name: usage.get(name) for name in ("input", "output", "totalTokens", "cacheRead", "cacheWrite")}
        costs = {name: usage["cost"].get(name) for name in ("input", "output", "cacheRead", "cacheWrite", "total")}
        if any(type(value) is not int or value < 0 for value in counts.values()) or any(
                type(value) not in (float, int) or not math.isfinite(value) or value < 0 for value in costs.values()):
            return
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO history_usage VALUES(?,?)", (run, json.dumps({**counts, "cost": costs})))

    def finish(self, run, state, answer=None, *, failure_stage=None, failure_category=None):
        tt = _transport_helpers()
        now = time.time()
        notified = False
        with self.db:
            changed = self.db.execute("UPDATE runs SET state=?,answer=? WHERE id=? AND state='accepted'", (state, answer, run))
            if changed.rowcount:
                notified = True
                self.event(run, state, "")
                diag = self.db.execute(
                    "SELECT last_confirmed_stage, task_id FROM run_diagnostics WHERE run=?",
                    (run,),
                ).fetchone()
                last_stage = diag["last_confirmed_stage"] if diag else "accepted"
                has_task = bool(diag and diag["task_id"])
                if state == "completed":
                    f_stage, f_cat, final_stage, rec = None, None, "completed", "none"
                elif state == "stopped":
                    f_stage, f_cat, final_stage, rec = None, None, "stopped", "none"
                else:
                    f_stage = tt.sanitize_stage(failure_stage, last_stage) if failure_stage else last_stage
                    f_cat = tt.sanitize_category(failure_category, "other") if failure_category else "other"
                    final_stage = last_stage
                    rec = tt.recovery_policy(
                        last_confirmed_stage=last_stage,
                        failure_stage=f_stage,
                        failure_category=f_cat,
                        terminal_state=state,
                        has_run=True,
                        has_task=has_task,
                    )
                self.db.execute(
                    """UPDATE run_diagnostics
                       SET last_confirmed_stage=?, failure_stage=?, failure_category=?,
                           terminal_state=?, recovery_allowed=?, updated_at=?
                       WHERE run=?""",
                    (final_stage, f_stage, f_cat, state, rec, now, run),
                )
        if notified:
            self._notify(run)

    def events(self, run, after):
        rows = self.db.execute("SELECT sequence,kind,text FROM events WHERE run=? AND sequence>? ORDER BY sequence LIMIT 200", (run, after))
        return [dict(row) for row in rows]

    async def wait_for_events(self, binding, key, run, after, *, wait_ms=0):
        row = self.lookup(binding, key)
        items = self.events(run, after)
        timeout_ms = min(max(int(wait_ms), 0), 250)
        if items or not row or row["state"] != "accepted" or timeout_ms <= 0 or self._closed:
            return row, items
        waiter = asyncio.Event()
        bucket = self._waiters.setdefault(run, set())
        bucket.add(waiter)
        try:
            row = self.lookup(binding, key)
            items = self.events(run, after)
            if not items and row and row["state"] == "accepted" and not self._closed:
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=timeout_ms / 1000.0)
                except TimeoutError:
                    pass
                if self._closed:
                    return row, items
                row = self.lookup(binding, key)
                items = self.events(run, after)
            return row, items
        finally:
            bucket.discard(waiter)
            if not bucket:
                self._waiters.pop(run, None)

    async def stop(self, run, state, *, failure_category=None):
        job = self.active.get(run)
        if job is not None:
            self.finish(run, state, failure_stage="host" if state == "unknown" else None,
                        failure_category=failure_category or ("cancelled" if state == "unknown" else None))
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    async def close(self):
        self._closed = True
        for run in tuple(self._waiters):
            self._notify(run)
        await asyncio.gather(*(self.stop(run, "unknown", failure_category="process_restart") for run in tuple(self.active)))
        self.db.close()
        self.lock.close()
