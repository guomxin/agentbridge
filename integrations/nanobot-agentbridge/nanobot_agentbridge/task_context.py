"""Create one server-bound task for an accepted run and validate its current lease."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import re


class TaskContext:
    def __init__(self, session, request, host_meta, *, host_type="nanobot", verify_telegram=None, repair_source=None, on_trace=None):
        self.session = session
        self.request = request
        self.host_meta = host_meta
        if host_type not in {"nanobot", "pi"}:
            raise ValueError("Unsupported private coordinator implementation")
        self.host_type, self.verify_telegram = host_type, verify_telegram
        self.repair_source = repair_source
        self.on_trace = on_trace
        self.task_id = None
        self.task_table = "planning_repairs" if repair_source else "tasks"
        self.meta = None
        self.read_outcome = None
        self.pending_list_summary = None
        self.pending_operation = None
        self.delegated = False
        self.waiting_oa_login = False
        self.db = Path(request["userDir"]) / "coordinated-runs.sqlite3"
        with sqlite3.connect(self.db) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS tasks (
                run_id TEXT PRIMARY KEY, endpoint TEXT NOT NULL, task_id TEXT NOT NULL UNIQUE, version INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS pending_queries (
                run_id TEXT PRIMARY KEY, endpoint TEXT NOT NULL, task_id TEXT NOT NULL UNIQUE,
                item_count INTEGER NOT NULL, complete INTEGER NOT NULL)""")
            if repair_source:
                db.execute("""CREATE TABLE IF NOT EXISTS planning_repairs (
                    run_id TEXT PRIMARY KEY, endpoint TEXT NOT NULL, task_id TEXT NOT NULL UNIQUE, version INTEGER NOT NULL)""")

    def ensure_arguments(self):
        req = self.request
        sender = re.fullmatch(r"telegram:([0-9]+):([0-9]+)", req["endpointKey"])
        account = (req["workspaceEndpointKey"] if sender else req["endpointKey"])[len("workspace:" + req["instance"] + ":"):]
        args = {"agent_host":self.host_type, "host_task_key":req["runId"], "endpoint_key":req["endpointKey"],
                "client_type":"telegram" if sender else "web", "external_subject":sender.group(2) if sender else account,
                "account_id":sender.group(1) if sender else account, "conversation_ref":req["conversation"],
                "title":("Pi" if self.host_type == "pi" else "NanoBot") + " 工作台任务", "task_scope":"independent"}
        if sender:
            args["route"] = {"channel":"telegram", "to":sender.group(2), "accountId":sender.group(1)}
        if self.repair_source:
            args.update(host_task_key=req["runId"] + ":plan-repair", tool_name="agentbridge_task_plan_prepare",
                        planning_task_key=req["runId"], planning_repair_source_task_id=self.repair_source)
        return args

    async def get(self, *, existing_only=False):
        req = self.request
        prefix = "workspace:" + req["instance"] + ":"
        sender = re.fullmatch(r"telegram:([0-9]+):([0-9]+)",req["endpointKey"])
        if sender:
            from .telegram_identity import verify_telegram_binding
            if not req.get("workspaceEndpointId") or not req.get("workspaceEndpointKey","").startswith(prefix):
                raise PermissionError("No bound Workspace counterpart")
            verifier = self.verify_telegram or verify_telegram_binding
            if not await verifier(self.session,req["instance"],req["subject"],self.host_meta,req["endpointKey"]):
                raise PermissionError("Original Telegram pairing no longer active")
        elif not req["endpointKey"].startswith(prefix):
            raise PermissionError("No private endpoint binding")
        with sqlite3.connect(self.db) as db:
            row = db.execute(
                f"SELECT task_id,version FROM {self.task_table} WHERE run_id=? AND endpoint=?",
                (req["runId"], req["endpoint"]),
            ).fetchone()
        if row is None:
            if existing_only:
                raise PermissionError("No previously bound task")
            result = await self.session.call_tool(
                "agentbridge_host_task_ensure", self.ensure_arguments(),
                meta=self.host_meta,
            )
            payload = result.structuredContent or {}
            endpoint = payload.get("endpoint") or {}
            task_id = (payload.get("task") or {}).get("taskId")
            lease = payload.get("coordinatorLease") or {}
            if (
                result.isError
                or not task_id
                or endpoint.get("endpointId") != req["endpoint"]
                or lease.get("hostInstanceId") != req["instance"]
                or self.repair_source and ((payload.get("task") or {}).get("summary") or {}).get("planRepair", {}).get("sourceTaskId") != self.repair_source
            ):
                raise PermissionError("Central endpoint or coordinator unavailable")
            version = int(lease["version"])
            with sqlite3.connect(self.db) as db:
                db.execute(
                    f"INSERT OR IGNORE INTO {self.task_table} VALUES(?,?,?,?)",
                    (req["runId"], req["endpoint"], task_id, version),
                )
                row = db.execute(
                    f"SELECT task_id,version FROM {self.task_table} WHERE run_id=? AND endpoint=?",
                    (req["runId"], req["endpoint"]),
                ).fetchone()
            if not row or row[0] != task_id:
                raise PermissionError("Conflicting task binding")
        task_id, version = row
        self.task_id = task_id
        if self.on_trace is not None:
            self.on_trace("task", task_id=task_id)
        result = await self.session.call_tool(
            "agentbridge_host_coordinator_lease_acquire",
            {
                "task_id": task_id,
                "lease_seconds": 600,
                "expected_version": version,
                "takeover": False,
            },
            meta=self.host_meta,
        )
        lease = (result.structuredContent or {}).get("coordinatorLease") or {}
        if (
            result.isError
            or lease.get("hostInstanceId") != req["instance"]
            or int(lease.get("version", 0)) != version
        ):
            raise PermissionError("Original coordinator lease is unavailable")
        if self.on_trace is not None:
            self.on_trace("lease", task_id=task_id)
        self.meta = {
            **self.host_meta,
            "io.agentbridge/task": {
                "taskId": task_id,
                "coordinatorLeaseVersion": str(version),
                "endpointId": req["endpoint"],
                "conversationRef": req["conversation"],
                "hostRunId": req["runId"],
            },
        }
        return self.meta

    async def call_workspace_oa(self, name, arguments):
        """The Workspace task card owns the wait, including after this model turn exits."""
        waiting = "请在原任务的 OA 登录卡完成登录。"
        if self.waiting_oa_login:
            return None, waiting
        meta = await self.get()
        result = await self.session.call_tool(name, arguments=arguments,
            meta={**meta, "io.agentbridge/workspace-oa-login": True})
        data = result.structuredContent or {}
        if not result.isError and data.get("taskId") == meta["io.agentbridge/task"]["taskId"]:
            if data.get("status") == "requires_user_action" and data.get("workspaceLogin") == "waiting":
                self.waiting_oa_login = True
                return result, ("请在原任务的 OA 登录卡完成登录，随后会继续查询待办。"
                                if name == "oa_workflow_pending_list" else waiting)
            if name == "oa_session_login" and data.get("workspaceLogin") == "active" and data.get("status") == "succeeded":
                return result, "本人 OA 账号已通过验证。"
        return result, None

    def observe_read(self, tool, result):
        """Only explicit central read receipts can close an otherwise unowned run."""
        if tool == "oa_workflow_pending_list":
            self.pending_list_summary = None
            self.pending_operation = None
        if result is None or result.isError or result.meta:
            self.delegated = True
            return
        data = result.structuredContent or {}
        if (
            tool == "oa_workflow_pending_list"
            and self.meta
            and data.get("status") == "succeeded"
            and re.fullmatch(r"telegram:[0-9]+:[0-9]+", self.request.get("endpointKey", ""))
        ):
            task_id = self.meta["io.agentbridge/task"]["taskId"]
            expected = {"taskId": task_id, "userSubject": self.request.get("subject"),
                        "capability": "oa.workflow.pending.list"}
            if data.get("interaction") or any(k in data and data[k] != v for k, v in expected.items()):
                self.delegated = True
                return
            payload = data.get("result") if isinstance(data.get("result"), dict) else data
            items, coverage = payload.get("items"), payload.get("coverage")
            complete = (isinstance(coverage, dict) and coverage.get("status") == "complete"
                        and coverage.get("hasMore", False) is False)
            if isinstance(items, list):
                self.pending_list_summary = (len(items), complete)
                if complete:
                    from .telegram_pending_read import confirmed_operation, remember_answer
                    self.pending_operation = confirmed_operation(data, task_id, self.request.get("subject"))
                    if items and self.pending_operation:
                        remember_answer(self.db, task_id, self.pending_operation)
            if isinstance(items, list) and items:
                with sqlite3.connect(self.db) as db:
                    db.execute(
                        "INSERT OR REPLACE INTO pending_queries VALUES(?,?,?,?,?)",
                        (self.request["runId"], self.request["endpoint"], task_id, len(items), int(complete)),
                    )
        if data.get("interaction") or data.get("operationId"):
            self.delegated = True
        elif tool == "database_execute" and (data.get("status") == "succeeded" or
                (data.get("status") == "rejected" and data.get("code") == "DATABASE_CAPABILITY_DENIED")):
            outcome = "succeeded" if data["status"] == "succeeded" else "failed"
            if self.read_outcome and self.read_outcome != outcome:
                self.delegated = True
            self.read_outcome = outcome
        elif data.get("status") in {"failed", "rejected", "unknown", "requires_user_action", "partial"}:
            self.delegated = True

    async def direct_pending_query(self, message, read):
        """An explicit, unfiltered Telegram read uses the existing authenticated tool once."""
        from agentbridge.core.pending_query_intent import is_current_own_pending_query

        if (not re.fullmatch(r"telegram:[0-9]+:[0-9]+", self.request.get("endpointKey", ""))
                or not is_current_own_pending_query(message)):
            return None
        self.pending_list_summary = None
        self.pending_operation = None
        # No model fallback after starting the tool. Only its bound receipt can
        # establish a count. The private card and result-view senders are unchanged.
        await read()
        if self.pending_list_summary is None:
            return "本次未能确认 OA 待办结果，请在原任务查看登录或查询状态。"
        count, complete = self.pending_list_summary
        if not complete:
            return f"本次读到 {count} 项 OA 待办，结果尚不完整。"
        answer = f"本次查到 {count} 项 OA 待办。" if count else "当前没有 OA 待办。"
        if self.pending_operation:
            from .telegram_pending_read import remember_answer
            remember_answer(self.db, self.meta["io.agentbridge/task"]["taskId"], self.pending_operation, answer)
        return answer

    async def finish_confirmed_read(self):
        if not self.meta or self.delegated or self.read_outcome is None:
            return
        task = self.meta["io.agentbridge/task"]
        from .turn_transport import category
        try:
            result = await self.session.call_tool("agentbridge_host_task_finish", {
                "agent_host": self.host_type, "task_id": task["taskId"], "outcome": self.read_outcome,
                "reason": "confirmed_read_receipt", "causation_ref": self.request["runId"],
            }, meta=self.meta)
        except Exception as exc:
            # Only the ACK of a completed non-delegated read can be recovered.
            # A lost ACK is never permission to call finish or issue a query again.
            if (self.read_outcome == "succeeded" and category(exc) in {"timeout", "transport"}
                    and await self._confirmed_closed_read(task)):
                return
            raise
        if result.isError:
            raise PermissionError("Central completion of the read could not be confirmed")
        if self.on_trace is not None:
            self.on_trace("finish", task_id=task["taskId"])

    async def _confirmed_closed_read(self, task):
        import asyncio
        req = self.request
        if (not req.get("runId") or task.get("hostRunId") != req["runId"] or
                not req.get("endpoint") or task.get("endpointId") != req["endpoint"] or
                not req.get("conversation") or task.get("conversationRef") != req["conversation"]):
            return False
        try:
            async with asyncio.timeout(5):
                result = await self.session.call_tool("agentbridge_host_task_snapshot", {
                    "agent_host": self.host_type, "endpoint_key": req["endpointKey"],
                    "task_id": task["taskId"], "event_limit": 1, "artifact_limit": 1,
                }, meta=self.host_meta)
            data = result.structuredContent or {}
            actual = data.get("task") or {}
            return bool(not result.isError and data.get("status") == "succeeded"
                        and data.get("schemaVersion") == "agentbridge.host-task-snapshot.v1"
                        and (data.get("endpoint") or {}).get("endpointId") == req["endpoint"]
                        and actual.get("taskId") == task["taskId"] and actual.get("status") == "succeeded"
                        and actual.get("agentHost") == self.host_type and actual.get("userSubject") == req["subject"]
                        and actual.get("activeConversationRef") == req["conversation"]
                        and actual.get("originEndpointId") == req["endpoint"] and actual.get("finishedAt")
                        and not actual.get("currentOperationId") and not actual.get("currentInteractionId")
                        and not data.get("interaction") and not data.get("plan") and not data.get("batchVerification"))
        except Exception:
            return False


def pending_query_for_run(directory: Path, run_id: str, endpoint: str) -> dict | None:
    path = directory / "coordinated-runs.sqlite3"
    if not path.is_file():
        return None
    with sqlite3.connect(path, timeout=8) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_queries'").fetchone():
            return None
        row = db.execute(
            """SELECT p.task_id, t.version, p.item_count, p.complete
               FROM pending_queries p JOIN tasks t ON t.run_id=p.run_id AND t.endpoint=p.endpoint AND t.task_id=p.task_id
               WHERE p.run_id=? AND p.endpoint=?""",
            (run_id, endpoint),
        ).fetchone()
    if not row:
        return None
    return {"taskId": row[0], "version": row[1], "count": row[2], "complete": bool(row[3])}
