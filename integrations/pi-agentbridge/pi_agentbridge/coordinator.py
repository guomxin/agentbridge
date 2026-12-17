"""Run governed preparation in the existing private Python coordinator."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat

from .plan_admission import admission_rejection

PROTECTED = {"idempotency_key", "authorization_id", "input_submission_id", "approved", "decision"}


def executable(value):
    path = Path(value)
    info = path.lstat()
    if (not path.is_absolute() or not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.getuid())
            or info.st_mode & 0o022 or not os.access(path, os.X_OK)):
        raise PermissionError("Expected a trusted private Pi coordinator launcher")
    return path


class Coordinator:
    def __init__(self, host):
        self.host = host
        self.governed_runs = set()
        self.presentations = {}
        self.monitors = {}
        self.program = executable(host.spec["coordinatorProgram"])
        if not host.spec.get("trustedCardOrigins"):
            raise ValueError("The coordinator requires trusted card origins")

    def __fspath__(self):
        return str(self.program)

    def waiting(self, record, run):
        path = self.host.user_directory(record) / "coordinated-private.sqlite3"
        if not path.is_file():
            return None
        with sqlite3.connect(path) as db:
            db.row_factory = sqlite3.Row
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='card_versions'").fetchone():
                return None
            return db.execute("""SELECT c.central_task AS task,c.kind,c.interaction,v.revision FROM coordinated c
                JOIN card_versions v ON v.run=c.run AND v.interaction=c.interaction
                WHERE c.run=? AND c.endpoint=? AND c.phase='waiting'""", (run, record["endpoint_id"])).fetchone()

    async def recover(self):
        from nanobot_agentbridge.recovery import (
            TERMINAL_NON_RECONCILABLE_PHASES,
            ReconcileBackoff,
            reconcile,
            recovery_rows,
        )
        jobs = {}
        backoff = ReconcileBackoff()
        try:
            while True:
                seen_runs = set()
                rows = self.host.ledger.db.execute("SELECT DISTINCT binding FROM runs WHERE state IN ('completed','unknown')").fetchall()
                for row in rows:
                    key = tuple(json.loads(row[0]))
                    record = self.host.bindings.get(key)
                    if record is None and key[2].startswith("telegram:"):
                        try:
                            record = await self.host.telegram.verified(key)
                        except Exception:
                            continue
                    if not record:
                        continue
                    self.host.commands.recover_queries(record)
                    for run, task, phase in recovery_rows(self.host.user_directory(record), key[1]):
                        seen_runs.add(run)
                        if run in self.monitors:
                            continue
                        existing = jobs.get(run)
                        if existing and not existing[0].done():
                            continue
                        if existing:
                            job, ran_phase = jobs.pop(run)
                            await asyncio.gather(job, return_exceptions=True)
                            backoff.record_attempt(run, ran_phase)
                        if phase in TERMINAL_NON_RECONCILABLE_PHASES:
                            backoff.clear(run)
                            continue
                        try:
                            item = self.host.ledger.snapshot(run, subject=key[0], endpoint=key[1], conversation=key[3])
                        except KeyError:
                            backoff.clear(run)
                            continue
                        if item["binding"] == row[0] and (item["state"] == "unknown" or item["state"] == "completed" and phase == "waiting"):
                            if not backoff.is_due(run, phase):
                                continue
                            jobs[run] = (
                                asyncio.create_task(reconcile(self.host, record, run, task, phase)),
                                phase,
                            )
                        else:
                            backoff.clear(run)
                for run in list(jobs):
                    if run not in seen_runs and jobs[run][0].done():
                        job, _ = jobs.pop(run)
                        await asyncio.gather(job, return_exceptions=True)
                backoff.prune(seen_runs)
                await asyncio.sleep(8)
        finally:
            for job, _ in jobs.values():
                job.cancel()
            await asyncio.gather(*(job for job, _ in jobs.values()), return_exceptions=True)

    async def dispatch(self, central, record, run, tool, arguments, *, plan=False, skill_pin=None):
        if central.level != "L3" or tool not in central.governed or PROTECTED.intersection(arguments):
            raise PermissionError("Governed Pi scope required")
        central.task_context.delegated = True
        fingerprint = hashlib.sha256(json.dumps([tool, arguments, plan, skill_pin], ensure_ascii=False,
                                                sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if central.governed_result:
            return central.governed_result[0] if central.governed_fingerprint == fingerprint else "conflict"
        # Stopping generation cannot certify cancellation of an authorized write.
        self.governed_runs.add(run)
        asyncio.current_task().add_done_callback(lambda _: self.governed_runs.discard(run))
        central.governed_fingerprint = fingerprint
        central.governed_result = ("unknown", tool)
        meta = await central.task_context.get()
        request = self.host.worker_payload(record, run)
        request.update(task=meta["io.agentbridge/task"], tool=tool, arguments=arguments)
        if plan:
            request["mode"] = "durable_plan"
        if skill_pin:
            request["skillPin"] = skill_pin
        if plan:
            from nanobot_agentbridge.pending_input import work_log_plan
        if plan and record["endpoint_key"].startswith("telegram:"):
            outcome = await self._telegram_plan(request, record)
        elif plan and work_log_plan(skill_pin):
            outcome = await self._workspace_input(central, request)
        else:
            outcome = await self.invoke(request)
        if plan and admission_rejection(outcome, task_id=meta["io.agentbridge/task"]["taskId"], idempotency_key="pi:" + run):
            central.governed_result = None
            central.governed_fingerprint = None
            self.governed_runs.discard(run)
            return outcome
        central.governed_result = (outcome, tool)
        return outcome

    def presented(self, run, card):
        """Only a fresh, privately presented input card can end the chat wait."""
        signal = self.presentations.get(run)
        if (signal and not signal.done() and card.get("type") == "business_input"
                and card.get("state") == "pending" and card.get("interactionId")):
            signal.set_result((card.get("taskId"), card["interactionId"]))

    async def _telegram_plan(self, request, record):
        # The chat has a 240s budget including model time. Keep the same
        # coordinator alive after handing off to the original private card.
        run = request["runId"]
        signal = self.presentations[run] = asyncio.get_running_loop().create_future()
        job = asyncio.create_task(self.invoke(request))
        try:
            await asyncio.wait((job, signal), return_when=asyncio.FIRST_COMPLETED)
            if not job.done():
                task, interaction = signal.result()
                waiting = self.waiting(record, run)
                if (waiting and task == request["task"]["taskId"] == waiting["task"]
                        and waiting["interaction"] == interaction and waiting["kind"] == "business_input"):
                    self.monitors[run] = job
                    job.add_done_callback(lambda done: self._monitor_finished(run, done))
                    return "waiting"
            return await job
        finally:
            self.presentations.pop(run, None)
            if run not in self.monitors and not job.done():
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)

    async def _workspace_input(self, central, request):
        # The Workspace card lives on the original central task. Do not make
        # completing the chat conditional on the user clicking its open action.
        from nanobot_agentbridge.pending_input import before_completion

        run = request["runId"]
        job = asyncio.create_task(self.invoke(request))
        try:
            item = await before_completion(job, request, central.session, central.meta)
            if item and not job.done():
                self.monitors[run] = job
                job.add_done_callback(lambda done: self._monitor_finished(run, done))
                return "waiting"
            return await job
        finally:
            if run not in self.monitors and not job.done():
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)

    def _monitor_finished(self, run, job):
        self.monitors.pop(run, None)
        if not job.cancelled():
            # Recovery only observes the original journal on errors or timeouts.
            job.exception()

    async def close(self):
        jobs = list(self.monitors.values())
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    async def invoke(self, payload):
        process = await asyncio.create_subprocess_exec(str(self.program), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, cwd=payload["userDir"],
            env={"HOME": payload["userDir"], "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"})
        try:
            async with asyncio.timeout(245):
                data, _ = await process.communicate(json.dumps(payload).encode())
                if process.returncode or len(data) > 4096:
                    return "unknown"
                return json.loads(data).get("outcome", "unknown")
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()
