"""One NanoBot instance owns this ledger and its background SDK runs."""

import asyncio
from collections.abc import Awaitable, Callable
import fcntl
import hashlib
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4


Execute = Callable[[str, Callable[[str], None]], Awaitable[str]]


class RunCoordinator:
    """Use from one event loop. A browser observer never owns an execution task."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if directory.is_symlink() or directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
            raise PermissionError("NanoBot run state requires a private, owner-only directory")
        self._lock = (directory / "owner.lock").open("a+b")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock.close()
            raise RuntimeError("NanoBot instance already has a run coordinator") from None
        self._tasks: dict[str, asyncio.Task] = {}
        self._waiters: dict[str, set[asyncio.Event]] = {}
        self._closed = False
        try:
            self._db = sqlite3.connect(directory / "runs.sqlite3")
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    subject TEXT NOT NULL, endpoint TEXT NOT NULL, conversation TEXT NOT NULL,
                    request_key TEXT NOT NULL, payload_digest TEXT NOT NULL,
                    state TEXT NOT NULL, answer TEXT,
                    UNIQUE (subject, request_key)
                );
                CREATE TABLE IF NOT EXISTS run_public_prompts (
                    run_id TEXT PRIMARY KEY REFERENCES runs(run_id), text_digest TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS run_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    kind TEXT NOT NULL, text TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS run_event_order ON run_events(run_id, sequence);
                CREATE TABLE IF NOT EXISTS run_diagnostics (
                    run_id TEXT PRIMARY KEY REFERENCES runs(run_id),
                    request_key_sha256 TEXT NOT NULL,
                    task_id TEXT,
                    last_confirmed_stage TEXT NOT NULL,
                    last_tool TEXT,
                    failure_stage TEXT,
                    failure_category TEXT,
                    terminal_state TEXT NOT NULL,
                    recovery_allowed TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS run_steps (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    stage TEXT NOT NULL,
                    tool TEXT,
                    category TEXT,
                    task_id TEXT,
                    recorded_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS run_steps_order ON run_steps(run_id, sequence);
                CREATE TABLE IF NOT EXISTS run_stage_counts (
                    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                    stage TEXT NOT NULL, occurrences INTEGER NOT NULL,
                    first_at REAL NOT NULL, last_at REAL NOT NULL, first_category TEXT,
                    PRIMARY KEY(run_id, stage)
                );
                CREATE TABLE IF NOT EXISTS admission_diagnostics (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_key_sha256 TEXT NOT NULL,
                    endpoint_sha256 TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    category TEXT NOT NULL,
                    recovery_allowed TEXT NOT NULL,
                    recorded_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS admission_diag_lookup ON admission_diagnostics(request_key_sha256, endpoint_sha256, sequence);
            """)
            # The prior owner might have crossed a business side-effect boundary.
            now = time.time()
            with self._db:
                abandoned = self._db.execute("SELECT run_id, request_key FROM runs WHERE state='accepted'").fetchall()
                self._db.execute("""INSERT INTO run_events(run_id, kind, text)
                    SELECT run_id, 'unknown', '' FROM runs WHERE state='accepted'""")
                self._db.execute("UPDATE runs SET state='unknown' WHERE state='accepted'")
                for row in abandoned:
                    existing = self._db.execute(
                        "SELECT last_confirmed_stage, task_id, last_tool FROM run_diagnostics WHERE run_id=?",
                        (row["run_id"],),
                    ).fetchone()
                    last_stage = existing["last_confirmed_stage"] if existing else "accepted"
                    self._db.execute(
                        """INSERT INTO run_diagnostics
                           (run_id, request_key_sha256, task_id, last_confirmed_stage, last_tool,
                            failure_stage, failure_category, terminal_state, recovery_allowed, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, 'process_restart', 'unknown', 'reconcile_only', ?)
                           ON CONFLICT(run_id) DO UPDATE SET
                             failure_stage=excluded.failure_stage,
                             failure_category='process_restart',
                             terminal_state='unknown',
                             recovery_allowed='reconcile_only',
                             updated_at=excluded.updated_at""",
                        (
                            row["run_id"],
                            hashlib.sha256(row["request_key"].encode()).hexdigest(),
                            existing["task_id"] if existing else None,
                            last_stage,
                            existing["last_tool"] if existing else None,
                            last_stage,
                            now,
                        ),
                    )
        except BaseException:
            self._lock.close()
            raise

    def accept(self, *, subject: str, endpoint: str, conversation: str,
               request_key: str, payload_digest: str, execute: Execute, public_prompt: str | None = None) -> dict:
        if self._closed:
            raise RuntimeError("NanoBot run coordinator is closing")
        if not all(isinstance(value, str) and value.strip() for value in
                   (subject, endpoint, conversation, request_key, payload_digest)):
            raise ValueError("A verified binding, request key and payload digest are required")
        loop = asyncio.get_running_loop()
        with self._db:
            existing = self._db.execute("SELECT * FROM runs WHERE subject=? AND request_key=?",
                                        (subject, request_key)).fetchone()
            if existing is not None:
                if (existing["endpoint"], existing["conversation"], existing["payload_digest"]) != (
                    endpoint, conversation, payload_digest
                ):
                    raise ValueError("IDEMPOTENCY_PAYLOAD_MISMATCH")
                if public_prompt is not None:
                    proof = self._db.execute("SELECT text_digest FROM run_public_prompts WHERE run_id=?",(existing["run_id"],)).fetchone()
                    if proof and (not isinstance(public_prompt,str) or hashlib.sha256(public_prompt.encode()).hexdigest()!=proof[0]):
                        raise ValueError("IDEMPOTENCY_PAYLOAD_MISMATCH")
                return self._public(existing)
            run_id = str(uuid4())
            self._db.execute("""INSERT INTO runs
                (run_id,subject,endpoint,conversation,request_key,payload_digest,state)
                VALUES (?,?,?,?,?,?,'accepted')""",
                (run_id, subject, endpoint, conversation, request_key, payload_digest))
            self._db.execute(
                """INSERT INTO run_diagnostics
                   (run_id, request_key_sha256, task_id, last_confirmed_stage, last_tool,
                    failure_stage, failure_category, terminal_state, recovery_allowed, updated_at)
                   VALUES (?, ?, NULL, 'accepted', NULL, NULL, NULL, 'accepted', 'none', ?)""",
                (run_id, hashlib.sha256(request_key.encode()).hexdigest(), time.time()),
            )
            if public_prompt is not None:
                if not isinstance(public_prompt,str) or not public_prompt.strip():
                    raise ValueError("Invalid original public prompt")
                self._db.execute("INSERT INTO run_public_prompts VALUES(?,?)",
                                 (run_id,hashlib.sha256(public_prompt.encode()).hexdigest()))
            self._event(run_id, "accepted")
        self._tasks[run_id] = loop.create_task(self._execute(run_id, execute))
        self._tasks[run_id].add_done_callback(lambda _: self._tasks.pop(run_id, None))
        return {"run_id": run_id, "state": "accepted", "answer": None}

    async def _execute(self, run_id: str, execute: Execute) -> None:
        def emit(public_text: str) -> None:
            if not isinstance(public_text, str):
                raise TypeError("Only public text may enter the Workspace stream")
            with self._db:
                inserted = self._db.execute("""INSERT INTO run_events(run_id,kind,text)
                    SELECT run_id,'delta',? FROM runs WHERE run_id=? AND state='accepted'""",
                    (public_text, run_id))
            if inserted.rowcount:
                self._notify(run_id)
        try:
            answer = await execute(run_id, emit)
            if not isinstance(answer, str):
                raise TypeError("Invalid NanoBot answer")
        except asyncio.CancelledError:
            self._finish(run_id, "unknown", failure_stage="host", failure_category="cancelled")
            raise
        except Exception as exc:
            from .turn_transport import WorkerFailure, category, phase
            import logging
            f_stage = exc.stage if isinstance(exc, WorkerFailure) else phase(exc)
            f_cat = exc.category if isinstance(exc, WorkerFailure) else category(exc)
            self._finish(run_id, "unknown", failure_stage=f_stage, failure_category=f_cat)
            logging.getLogger(__name__).warning("NanoBot result unknown run=%s stage=%s category=%s",
                run_id, f_stage, f_cat)
        else:
            self._finish(run_id, "completed", answer)

    def _notify(self, run_id: str) -> None:
        waiters = self._waiters.get(run_id)
        if waiters:
            for waiter in tuple(waiters):
                waiter.set()

    def _event(self, run_id: str, kind: str, text: str = "") -> None:
        self._db.execute("INSERT INTO run_events(run_id,kind,text) VALUES (?,?,?)",
                         (run_id, kind, text))

    def record_step(self, run_id: str, stage: str, *, tool: str | None = None,
                    task_id: str | None = None, reason: str | None = None) -> None:
        from .turn_transport import sanitize_category, sanitize_stage, sanitize_task_id, sanitize_tool_name
        safe_stage = sanitize_stage(stage, "worker")
        safe_tool = sanitize_tool_name(tool)
        safe_task = sanitize_task_id(task_id)
        safe_cat = sanitize_category(reason) if reason is not None else None
        now = time.time()
        with self._db:
            row = self._db.execute(
                "SELECT last_confirmed_stage FROM run_diagnostics WHERE run_id=?", (run_id,)
            ).fetchone()
            if row is None:
                return
            # One row per allowlisted stage, even after the detailed sample
            # fills up. Keep the original category and time across retries.
            self._db.execute("""INSERT INTO run_stage_counts VALUES(?,?,1,?,?,?)
                ON CONFLICT(run_id,stage) DO UPDATE SET
                    occurrences=occurrences+1, last_at=excluded.last_at""",
                (run_id, safe_stage, now, now, safe_cat))
            count = self._db.execute(
                "SELECT COUNT(*) FROM run_steps WHERE run_id=?", (run_id,)
            ).fetchone()[0]
            if count < 64:
                self._db.execute(
                    "INSERT INTO run_steps(run_id, stage, tool, category, task_id, recorded_at) VALUES(?,?,?,?,?,?)",
                    (run_id, safe_stage, safe_tool, safe_cat, safe_task, now),
                )
            confirmed_stage = row["last_confirmed_stage"] if safe_stage in {"tool_error", "model_error"} else safe_stage
            self._db.execute(
                """UPDATE run_diagnostics
                   SET last_confirmed_stage=?,
                       last_tool=COALESCE(?, last_tool),
                       task_id=COALESCE(?, task_id),
                       updated_at=?
                   WHERE run_id=?""",
                (confirmed_stage, safe_tool, safe_task, now, run_id),
            )

    def record_admission_failure(self, request_key: str, endpoint: str, *, stage: str,
                                 failure_category: str, recovery_allowed: str | None = None) -> None:
        from .turn_transport import RECOVERY_MODES, recovery_policy, sanitize_category, sanitize_stage
        safe_stage = sanitize_stage(stage, "admission_bind")
        safe_cat = sanitize_category(failure_category, "other")
        safe_recovery = (
            recovery_allowed if recovery_allowed in RECOVERY_MODES
            else recovery_policy(
                last_confirmed_stage="intake",
                failure_stage=safe_stage,
                failure_category=safe_cat,
                terminal_state="admission_unknown",
                has_run=False,
            )
        )
        req_hash = hashlib.sha256(str(request_key).encode()).hexdigest()
        ep_hash = hashlib.sha256(str(endpoint).encode()).hexdigest()
        with self._db:
            self._db.execute(
                """INSERT INTO admission_diagnostics
                   (request_key_sha256, endpoint_sha256, stage, category, recovery_allowed, recorded_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (req_hash, ep_hash, safe_stage, safe_cat, safe_recovery, time.time()),
            )

    def admission_diagnostic(self, request_key: str, *, endpoint: str) -> dict | None:
        req_hash = hashlib.sha256(str(request_key).encode()).hexdigest()
        ep_hash = hashlib.sha256(str(endpoint).encode()).hexdigest()
        row = self._db.execute(
            """SELECT stage, category, recovery_allowed, recorded_at FROM admission_diagnostics
               WHERE request_key_sha256=? AND endpoint_sha256=?
               ORDER BY sequence DESC LIMIT 1""",
            (req_hash, ep_hash),
        ).fetchone()
        if row is None:
            return None
        return {
            "stage": row["stage"],
            "category": row["category"],
            "recoveryAllowed": row["recovery_allowed"],
            "recordedAt": row["recorded_at"],
        }

    def diagnostic(self, run_id: str, *, subject: str, endpoint: str, conversation: str) -> dict | None:
        self.snapshot(run_id, subject=subject, endpoint=endpoint, conversation=conversation)
        row = self._db.execute(
            """SELECT request_key_sha256, task_id, last_confirmed_stage, last_tool,
                      failure_stage, failure_category, terminal_state, recovery_allowed, updated_at
               FROM run_diagnostics WHERE run_id=?""",
            (run_id,),
        ).fetchone()
        if row is None:
            return None
        steps = [
            {k: step[k] for k in ("sequence", "stage", "tool", "category", "task_id") if step[k] is not None}
            for step in self._db.execute(
                "SELECT sequence, stage, tool, category, task_id FROM run_steps WHERE run_id=? ORDER BY sequence",
                (run_id,),
            ).fetchall()
        ]
        from .turn_transport import lifecycle_state
        stages = self._db.execute("""SELECT * FROM run_stage_counts WHERE run_id=?
            ORDER BY first_at, rowid""", (run_id,)).fetchall()
        metrics = {}
        if stages:
            metrics["stageCounts"] = {s["stage"]: s["occurrences"] for s in stages}
            metrics["elapsedMs"] = round(1000 * (max(s["last_at"] for s in stages) - stages[0]["first_at"]))
            for stage in stages:
                if stage["stage"] in {"model_error", "tool_error"}:
                    metrics["firstError"] = dict(stage=stage["stage"], category=stage["first_category"],
                                                at=stage["first_at"])
                    break
        return {
            **metrics,
            "runId": run_id,
            "requestKeySha256": row["request_key_sha256"],
            "taskId": row["task_id"],
            "lifecycleState": lifecycle_state(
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

    def _finish(self, run_id: str, state: str, answer: str | None = None, *,
                failure_stage: str | None = None, failure_category: str | None = None) -> None:
        from .turn_transport import recovery_policy, sanitize_category, sanitize_stage
        now = time.time()
        notified = False
        with self._db:
            updated = self._db.execute(
                "UPDATE runs SET state=?, answer=? WHERE run_id=? AND state='accepted'",
                (state, answer, run_id))
            if updated.rowcount:
                notified = True
                self._event(run_id, state)
                diag = self._db.execute(
                    "SELECT last_confirmed_stage, task_id FROM run_diagnostics WHERE run_id=?",
                    (run_id,),
                ).fetchone()
                last_stage = diag["last_confirmed_stage"] if diag else "accepted"
                has_task = bool(diag and diag["task_id"])
                if state == "completed":
                    f_stage, f_cat, final_stage, rec = None, None, "completed", "none"
                elif state == "stopped":
                    f_stage, f_cat, final_stage, rec = None, None, "stopped", "none"
                else:
                    f_stage = sanitize_stage(failure_stage, last_stage) if failure_stage else last_stage
                    f_cat = sanitize_category(failure_category, "other") if failure_category else "other"
                    final_stage = last_stage
                    rec = recovery_policy(
                        last_confirmed_stage=last_stage,
                        failure_stage=f_stage,
                        failure_category=f_cat,
                        terminal_state=state,
                        has_run=True,
                        has_task=has_task,
                    )
                self._db.execute(
                    """UPDATE run_diagnostics
                       SET last_confirmed_stage=?, failure_stage=?, failure_category=?,
                           terminal_state=?, recovery_allowed=?, updated_at=?
                       WHERE run_id=?""",
                    (final_stage, f_stage, f_cat, state, rec, now, run_id),
                )
        if notified:
            self._notify(run_id)

    def reconcile_verified(self, run_id: str, *, subject: str, endpoint: str, conversation: str,
                           task_id: str, operation: dict | None=None, expected_capability: str="oa.leave.save_draft",
                           batch_snapshot: dict | None=None, expected_batch_id: str | None=None,
                           empty_plan: dict | None=None, expected_plan_id: str | None=None) -> dict:
        binding = dict(subject=subject, endpoint=endpoint, conversation=conversation)
        original = self.snapshot(run_id, **binding)
        from .recovery import verified_answer
        answer = verified_answer(subject, endpoint, task_id, operation, expected_capability, batch_snapshot, expected_batch_id,
                                 empty_plan=empty_plan, expected_plan_id=expected_plan_id)
        if original["state"] == "unknown":
            notified = False
            with self._db:
                updated = self._db.execute("""UPDATE runs SET state='completed',answer=? WHERE run_id=? AND
                    subject=? AND endpoint=? AND conversation=? AND state='unknown'""",
                    (answer,run_id,subject,endpoint,conversation))
                if updated.rowcount:
                    notified = True
                    self._event(run_id, "completed")
                    self._db.execute(
                        """UPDATE run_diagnostics
                           SET task_id=COALESCE(?, task_id),
                               last_confirmed_stage='reconciled',
                               terminal_state='completed',
                               recovery_allowed='none',
                               updated_at=?
                           WHERE run_id=?""",
                        (task_id, time.time(), run_id),
                    )
            if notified:
                self._notify(run_id)
        return self.snapshot(run_id, **binding)

    @staticmethod
    def _public(row: sqlite3.Row) -> dict:
        return {name: row[name] for name in ("run_id", "state", "answer")}

    def lookup(self, request_key: str, *, subject: str, endpoint: str, conversation: str) -> dict | None:
        row = self._db.execute("""SELECT run_id,state,answer FROM runs
            WHERE request_key=? AND subject=? AND endpoint=? AND conversation=?""",
            (request_key, subject, endpoint, conversation)).fetchone()
        return self._public(row) if row else None

    def matches_message(self, run_id: str, message: str) -> bool:
        from hashlib import sha256
        digest = sha256(message.encode()).hexdigest()
        return self._db.execute("""SELECT 1 FROM runs r LEFT JOIN run_public_prompts p USING(run_id)
            WHERE r.run_id=? AND COALESCE(p.text_digest,r.payload_digest)=?""", (run_id,digest)).fetchone() is not None

    def snapshot(self, run_id: str, *, subject: str, endpoint: str, conversation: str) -> dict:
        row = self._db.execute("""SELECT run_id,state,answer FROM runs
            WHERE run_id=? AND subject=? AND endpoint=? AND conversation=?""",
            (run_id, subject, endpoint, conversation)).fetchone()
        if row is None:
            raise KeyError("Unknown run for this binding")
        return self._public(row)

    def events(self, run_id: str, *, after: int = 0, subject: str, endpoint: str,
               conversation: str) -> list[dict]:
        self.snapshot(run_id, subject=subject, endpoint=endpoint, conversation=conversation)
        return [dict(row) for row in self._db.execute(
            """SELECT sequence,kind,text FROM run_events WHERE run_id=? AND sequence>?
               ORDER BY sequence LIMIT 200""", (run_id, after))]

    async def wait_for_events(
        self,
        run_id: str,
        *,
        after: int = 0,
        wait_ms: int = 0,
        subject: str,
        endpoint: str,
        conversation: str,
    ) -> tuple[dict, list[dict]]:
        binding = dict(subject=subject, endpoint=endpoint, conversation=conversation)
        snap = self.snapshot(run_id, **binding)
        items = self.events(run_id, after=after, **binding)
        timeout_ms = min(max(int(wait_ms), 0), 250)
        if items or snap["state"] != "accepted" or timeout_ms <= 0 or self._closed:
            return snap, items
        waiter = asyncio.Event()
        bucket = self._waiters.setdefault(run_id, set())
        bucket.add(waiter)
        try:
            snap = self.snapshot(run_id, **binding)
            items = self.events(run_id, after=after, **binding)
            if not items and snap["state"] == "accepted" and not self._closed:
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=timeout_ms / 1000.0)
                except TimeoutError:
                    pass
                if self._closed:
                    return snap, items
                snap = self.snapshot(run_id, **binding)
                items = self.events(run_id, after=after, **binding)
            return snap, items
        finally:
            bucket.discard(waiter)
            if not bucket:
                self._waiters.pop(run_id, None)

    async def cancel(self, run_id: str, *, subject: str, endpoint: str, conversation: str) -> dict:
        binding = dict(subject=subject, endpoint=endpoint, conversation=conversation)
        self.snapshot(run_id, **binding)
        task = self._tasks.get(run_id)
        if task is not None:
            # Describes generation only. The central Operation ledger owns business status.
            self._finish(run_id, "stopped")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return self.snapshot(run_id, **binding)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for run_id in tuple(self._waiters):
            self._notify(run_id)
        pending = list(self._tasks.items())
        for run_id, task in pending:
            self._finish(run_id, "unknown", failure_stage="host", failure_category="process_restart")
            task.cancel()
        await asyncio.gather(*(task for _, task in pending), return_exceptions=True)
        self._db.close()
        self._lock.close()
