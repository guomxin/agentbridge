"""Workspace read projections for tasks, history, artifacts, events, and timeline."""

from __future__ import annotations

import base64
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import re
import sqlite3
import time
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from agentbridge.core.session_secrets import SessionSecretError
from agentbridge.core.task_plans import task_plan_response
from agentbridge.core.task_projections import workspace_batch_projection
from agentbridge.core.task_state_rules import ACTIVE_TASK_STATUSES
from agentbridge.core.tasks import TaskNotFound
from agentbridge.core.timeline_attachments import (
    TimelineAttachmentExpired,
    TimelineAttachmentIntegrityError,
    TimelineAttachmentNotFound,
)
from agentbridge.workspace.formatting import (
    WorkspaceArtifactError,
    _can_present_task_card,
    _public_artifact,
    _public_business_execution,
    _public_event,
    _public_observation_time,
    _public_task,
    _public_timeline_entry,
    _safe_text,
    _timeline_attachments,
    _unconsumed_pending_attempt,
)
from agentbridge.workspace.gateway import GatewayRequestError
from agentbridge.workspace.host_instances import LEGACY_INSTANCE_ID


class WorkspaceProjectionsMixin:
    def _public_tasks(self, account: dict, tasks: list[dict]) -> list[dict]:
        origins = self.store.task_origin_names(account, [t["task_id"] for t in tasks]) if self.host_routes else {}
        return [{**_public_task(t), **({"host_name": origins[t["task_id"]]} if t["task_id"] in origins else {})}
                for t in tasks]

    def list_tasks(
        self,
        account: dict,
        *,
        active_only: bool = False,
        limit: int = 100,
    ) -> list[dict]:
        tasks = self.service.tasks.list_tasks(user_subject=account["user_subject"], active_only=active_only, limit=limit,
                                             task_scope=self.store.view_task_scope(account))
        return self._public_tasks(account, tasks)

    def require_task_origin(self, account: dict, task_id: str) -> dict:
        # Explicit links may follow an existing task across a default switch, after
        # checking the original instance and endpoint remain available to this account.
        try:
            return self.store.task_host(account, task_id)
        except (KeyError, PermissionError):
            raise TaskNotFound("未找到可访问的原任务") from None

    def task_detail(self, account: dict, task_id: str) -> dict:
        self.require_task_origin(account, task_id)
        return self._task_projection(account, task_id, include_history=True)

    def open_original_task(self, account: dict, task_id: str) -> dict:
        # This navigation hint never grants access. Keep read timings off the
        # original business trace, including when ownership checks fail.
        with self._time_business_action(account, "open_original", {"requestKey": str(uuid4())}):
            return self.task_detail(account, task_id)

    def task_page(self, account: dict, *, q: str | None = None, system_id: str | None = None,
                  status: str = "all", updated_from: str | None = None, updated_to: str | None = None,
                  cursor: str | None = None, before_updated_at: str | None = None,
                  before_task_id: str | None = None, limit: int = 32, active_only: bool = False) -> dict:
        """Owned task discovery; date filters use Shanghai calendar days.

        A cursor is a read boundary, never authorization. Authenticate it against
        the account and normalized filters using the existing protector, then
        reapply user ownership and every filter in the query on every page.
        """
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("每页数量需为1至100。")
        if q is not None and (not isinstance(q, str) or len(q) > 200 or "\x00" in q):
            raise ValueError("关键词不能超过200字。")
        q = (q or "").strip()
        status_filters = {
            "all": None, "active": ("active", "running", "waiting_user"),
            "attention": ("waiting_user", "outcome_unknown", "failed"),
            "waiting_user": ("waiting_user",), "outcome_unknown": ("outcome_unknown",),
            "failed": ("failed",), "completed": ("succeeded",), "canceled": ("canceled",),
            "succeeded": ("succeeded",), "running": ("running",), "expired": ("expired",),
            "superseded": ("superseded",), "partially_succeeded": ("partially_succeeded",),
        }
        if not isinstance(status, str) or status not in status_filters:
            raise ValueError("请选择有效任务状态。")
        if active_only:
            if status not in {"all", "active"}:
                raise ValueError("任务状态条件冲突。")
            status = "active"
        known_systems = tuple(sorted({spec.system for spec in self.service.registry.list()} | {"database"}))
        if system_id in (None, "", "all"):
            system_id = None
        elif not isinstance(system_id, str) or system_id not in {*known_systems, "other"}:
            raise ValueError("请选择有效系统。")
        dates = []
        for value in (updated_from, updated_to):
            if value in (None, ""):
                dates.append(None)
                continue
            try:
                if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    raise ValueError()
                dates.append(date.fromisoformat(value))
            except ValueError as exc:
                raise ValueError("请输入有效日期。") from exc
        if dates[0] and dates[1] and dates[0] > dates[1]:
            raise ValueError("开始日期不能晚于结束日期。")
        shanghai = timezone(timedelta(hours=8))
        try:
            lower = datetime.combine(dates[0], datetime.min.time(), shanghai).astimezone(timezone.utc).isoformat() if dates[0] else None
            upper = datetime.combine(dates[1] + timedelta(days=1), datetime.min.time(), shanghai).astimezone(timezone.utc).isoformat() if dates[1] else None
        except (ValueError, OverflowError) as exc:
            raise ValueError("日期超出可查询范围。") from exc
        task_scope = self.store.view_task_scope(account)
        scope = {"instance": task_scope[0], "account": account["account_id"], "subject": account["user_subject"], "q": q,
                 "system": system_id, "status": status, "from": lower, "before": upper}
        context = b"agentbridge.workspace-task-search.v1\x00" + json.dumps(scope, sort_keys=True, ensure_ascii=False).encode()
        boundary = None
        if cursor is not None:
            try:
                if not isinstance(cursor, str) or not 1 <= len(cursor) <= 1024:
                    raise ValueError()
                ciphertext = base64.b64decode(cursor, altchars=b"-_", validate=True)
                boundary = json.loads(self.service.session_states.protector.unprotect(ciphertext, context=context))
                if (not isinstance(boundary, list) or len(boundary) != 2
                        or not isinstance(boundary[0], str) or not isinstance(boundary[1], str)
                        or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?\+00:00", boundary[0])
                        or datetime.fromisoformat(boundary[0]).utcoffset() != timedelta(0)
                        or str(UUID(boundary[1])) != boundary[1]):
                    raise ValueError()
            except (ValueError, TypeError, UnicodeError, SessionSecretError) as exc:
                raise ValueError("翻页信息已失效，请重新查询。") from exc
        if before_updated_at is not None or before_task_id is not None:
            if boundary is None or [before_updated_at, before_task_id] != boundary:
                raise ValueError("翻页信息与当前查询不一致。")
        page = self.service.tasks.list_task_page(user_subject=account["user_subject"], task_scope=task_scope,
            title_query=q, statuses=status_filters[status], updated_from=lower, updated_before=upper,
            system_id=system_id, known_systems=known_systems,
            before_updated_at=boundary[0] if boundary else None,
            before_task_id=boundary[1] if boundary else None, limit=limit + 1)
        rows = page["items"]
        has_more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = None
        if has_more:
            last = rows[-1]
            value = json.dumps([last["updated_at"], last["task_id"]]).encode()
            opaque = base64.urlsafe_b64encode(self.service.session_states.protector.protect(value, context=context)).decode()
            next_cursor = {"updatedAt": last["updated_at"], "taskId": last["task_id"], "cursor": opaque}
        return {"items": self._public_tasks(account, rows), "hasMore": has_more,
                "nextCursor": next_cursor, "timeZone": "Asia/Shanghai", "activeCount": page["activeCount"]}

    def task_history(self, account: dict, *, before_updated_at: str | None = None,
                     before_task_id: str | None = None, limit: int = 32) -> dict:
        if (before_updated_at is None) != (before_task_id is None):
            raise ValueError("both task cursor fields are required")
        if before_updated_at is not None:
            if (not isinstance(before_updated_at, str) or len(before_updated_at) > 40
                    or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:\+00:00|Z)", before_updated_at)):
                raise ValueError("task cursor timestamp must be UTC ISO-8601")
            before_updated_at = datetime.fromisoformat(before_updated_at.replace("Z", "+00:00")).isoformat()
            if not isinstance(before_task_id, str) or str(UUID(before_task_id)) != before_task_id:
                raise ValueError("task cursor id must be a canonical UUID")
        limit = min(max(int(limit), 1), 32)
        tasks = self.service.tasks.list_tasks(user_subject=account["user_subject"],
            before_updated_at=before_updated_at, before_task_id=before_task_id, limit=limit + 1,
            task_scope=self.store.view_task_scope(account))
        has_more = len(tasks) > limit
        items = tasks[:limit]
        return {"items": self._public_tasks(account, items), "hasMore": has_more,
                "nextCursor": {"updatedAt": items[-1]["updated_at"], "taskId": items[-1]["task_id"]}
                if has_more else None}

    def _task_projection(self, account: dict, task_id: str, *, include_history: bool) -> dict:
        self.service.require_task_result_access(user_subject=account["user_subject"], task_id=task_id)
        task = self.service.tasks.get_task(
            task_id,
            user_subject=account["user_subject"],
        )
        events = self.service.tasks.list_events(
            task_id=task_id,
            user_subject=account["user_subject"],
            limit=200,
        ) if include_history else []
        artifacts = self.service.tasks.list_artifacts(
            task_id=task_id,
            user_subject=account["user_subject"],
            limit=100 if include_history else 6,
        )
        artifacts_have_more = not include_history and len(artifacts) > 5
        if not include_history:
            artifacts = artifacts[:5]
        artifacts.sort(
            key=lambda item: (
                str(item.get("created_at") or ""),
                str(item.get("artifact_id") or ""),
            )
        )
        linked_interactions = self.service.tasks.list_task_interactions(
            task_id=task_id,
            user_subject=account["user_subject"],
            limit=101,
        )
        interactions_have_more = len(linked_interactions) > 100
        linked_interactions = linked_interactions[:100]
        current_id = task.get("current_interaction_id")
        if current_id and not any(item["interaction_id"] == current_id for item in linked_interactions):
            try:
                linked_interactions.append(self.service.tasks.get_task_interaction(
                    task_id=task_id,
                    user_subject=account["user_subject"],
                    interaction_id=current_id,
                ))
            except TaskNotFound:
                # Never turn a stale or foreign task pointer into an unscoped
                # interaction lookup. Only the exact owned link may be shown.
                pass
        observations = []
        login_instance = None
        for linked in linked_interactions:
            try:
                response = self.service.get_interaction(
                    user_subject=account["user_subject"],
                    interaction_id=linked["interaction_id"],
                )
                interaction = response["interaction"]
                if (interaction["type"] == "credential" and interaction["display"].get("systemId") == "oa"
                        and interaction["state"] == "expired" and linked["interaction_id"] == current_id):
                    login_instance = self.store.task_host(account, task_id)["instance_id"]
                observations.append(
                    {
                        **interaction,
                        "presentation": {},
                        "linkedAt": linked["linked_at"],
                        "lastObservedAt": linked["last_observed_at"],
                    }
                )
            except (KeyError, PermissionError, RuntimeError):
                continue
        if observations and task["status"] in ACTIVE_TASK_STATUSES:
            # Observing an expired or consumed card can retire the original task.
            task = self.service.tasks.get_task(task_id, user_subject=account["user_subject"])
        plan = self.service.task_plans.get_for_task(
            parent_task_id=task_id,
            user_subject=account["user_subject"],
        )
        batch = self.service.tasks.get_batch_for_task(
            parent_task_id=task_id,
            user_subject=account["user_subject"],
        )
        interactions = []
        for card in observations:
            if not _can_present_task_card(task, card, plan, batch):
                interactions.append(card)
                continue
            try:
                binding = self.store.task_host(account, task_id)
                if plan and any(step.get("capability_name") == "taihua.work_log.create.prepare"
                                and step.get("interaction_id") == card["interactionId"] for step in plan["steps"]):
                    # A task ID from history is never a grant to issue a fresh presentation.
                    from agentbridge.core.task_plan_validation import PlanValidationError
                    try:
                        self.service.validate_task_plan_execution(plan)
                    except PlanValidationError:
                        interactions.append(card)
                        continue
                presented = self.service.present_interaction(
                    user_subject=account["user_subject"],
                    agent_host=binding["host_type"],
                    endpoint_key=binding["endpoint_key"],
                    interaction_id=card["interactionId"],
                    continuous_flow=True,
                )["interaction"]
            except (KeyError, PermissionError, RuntimeError):
                continue
            if presented.get("taskId") != task_id or presented.get("interactionId") != card["interactionId"]:
                continue
            card.update(presented)
            if card["state"] != "pending":
                card["presentation"] = {}
            interactions.append(card)
        interaction = next((card for card in interactions if card["interactionId"] == task["current_interaction_id"]), None)
        from agentbridge.core.actionable_results import preparation_source_task_ids
        with self.service.tasks._connect() as connection:
            actionable_sources = preparation_source_task_ids(connection, account["user_subject"], task_id, service=self.service)
        from agentbridge.workspace.credential_health import preparation_health
        delivery = preparation_health(self.service, task)
        business = self._business_task_presentation(account, task, interactions)
        if include_history and task["status"] == "expired":
            from agentbridge.workspace.oa_expired import presentation as expired_input
            evidence = expired_input(self.service, account["user_subject"], task)
            if evidence:
                business["oaExpiredInput"] = evidence
        from agentbridge.core.oa_batch_remaining import remaining_presentation
        from agentbridge.workspace.work_log_comparison import offer
        comparison = offer(self.service, account, task, plan) if include_history else None
        from agentbridge.workspace.oa_history import grouping as history_grouping, presentation as history_presentation
        history_query = history_presentation(self.service, account["user_subject"], task_id)
        grouping = history_grouping(self.service, account["user_subject"], task, history_query, plan=plan, batch=batch)
        return {
            "task": self._public_tasks(account, [task])[0],
            **({"expiredOaLoginInstance": login_instance} if login_instance and task["status"] == "expired" else {}),
            "oaHistoryQuery": history_query,
            **({"workLogComparison": comparison} if comparison else {}),
            **({"oaHistoryGrouping": grouping} if grouping is not None else {}),
            "actionableResults": self.actionable_results(account, task_id),
            "actionableSourceTaskIds": actionable_sources,
            "preparationHealth": delivery,
            "skill": self.service.skills.task_presentation(account["user_subject"], task_id),
            "feedback": self.service.skill_authoring.workbench.task_feedback(account["user_subject"], task_id),
            "plan": task_plan_response(plan) if plan is not None else None,
            "events": [_public_event(event) for event in events],
            "artifacts": [self._artifact_projection(account, item) for item in artifacts],
            "interaction": interaction,
            "interactions": interactions,
            "interactionsHasMore": interactions_have_more,
            "interactionHistoryLimit": 100,
            "batch": workspace_batch_projection(batch),
            **({"oaBatchRemaining":remaining_presentation(self.service, account["user_subject"], task_id)} if batch else {}),
            **business,
            **({"artifactsHasMore": artifacts_have_more, "historyIncluded": False} if not include_history else {}),
        }

    def _business_task_presentation(self, account: dict, task: dict, interactions: list[dict]) -> dict:
        """Display durable confirmations without rewriting the original contracts.

        A trusted business-view entry identifies the one-confirmation form; only
        its task- and owner-bound decision proves that confirmation was recorded.
        No form values, authorization IDs, error messages or source JSON escape.
        """
        user_subject, task_id = account["user_subject"], task["task_id"]
        inputs = {item["interactionId"]: item for item in interactions
                  if item.get("type") == "business_input"
                  and item.get("display", {}).get("businessView", {}).get("schemaVersion")
                  == "agentbridge.business-view.v1"}
        result = {}
        decisions, operation_linked = [], False
        if inputs:
            with self.service.tasks._connect() as connection:
                rows = connection.execute(
                    "SELECT i.interaction_id,i.resume_json,s.schema_json,d.created_at AS confirmed_at,"
                    "d.interaction_id AS authorization_interaction_id,a.authorization_id,"
                    "a.state AS authorization_state,a.commit_operation_id,a.consumed_at,"
                    "a.capability_name AS authorization_capability,a.capability_version AS authorization_version "
                    "FROM task_interactions t "
                    "JOIN interactions i ON i.interaction_id=t.interaction_id AND i.user_subject=t.user_subject "
                    "JOIN field_submissions s ON s.submission_id=i.resource_id AND s.user_subject=i.user_subject "
                    "LEFT JOIN business_draft_decisions d ON d.source_submission_id=s.submission_id "
                    "AND d.user_subject=t.user_subject AND d.task_id=t.task_id "
                    "LEFT JOIN write_authorizations a ON a.authorization_id=d.authorization_id AND a.user_subject=d.user_subject "
                    "WHERE t.task_id=? AND t.user_subject=? AND i.interaction_type='business_input' "
                    "ORDER BY i.created_at DESC LIMIT 100", (task_id, user_subject)).fetchall()
                if task.get("status") == "failed":
                    operation_linked = connection.execute(
                        "SELECT 1 FROM task_operations WHERE task_id=? AND user_subject=? AND operation_id=?",
                        (task_id, user_subject, task.get("current_operation_id"))).fetchone() is not None
            for row in rows:
                item = inputs.get(row["interaction_id"])
                if item is None or json.loads(row["resume_json"]).get("businessDraft") != "v1":
                    continue
                recorded = row["confirmed_at"] is not None
                # A legacy submit may have used a once-capable form without a
                # draft decision. Its completed history keeps the old meaning.
                if recorded or item.get("state") in {"pending", "processing"}:
                    item["confirmation"] = {"mode": "single", "state": "recorded" if recorded else "pending"}
                if recorded:
                    decisions.append(row)
                    for authorization in interactions:
                        if (authorization.get("interactionId") == row["authorization_interaction_id"]
                                and authorization.get("type") == "execution_authorization"):
                            authorization["confirmation"] = {"mode": "single", "state": "recorded",
                                "sourceInteractionId": row["interaction_id"]}
                schema = json.loads(row["schema_json"])
                title = (schema.get("review") or {}).get("title")
                if not result.get("businessTitle") and isinstance(title, str) and title.strip():
                    batch = (task.get("summary") or {}).get("batch") or {}
                    if not batch or batch.get("totalCount") == 1:
                        result["businessTitle"] = _safe_text(title, 300)
        operation_id = task.get("current_operation_id")
        # An in-flight commit is linked by the host only after it returns. Even
        # when progress storage fails, its exact owned decision/input binding
        # identifies the current attempt without inventing a phase or replay.
        if decisions and task.get("status") not in {"succeeded", "failed", "outcome_unknown", "canceled", "expired"}:
            with self.service.tasks._connect() as connection:
                for decision in decisions:
                    if decision["authorization_state"] not in {"approved", "consumed"}:
                        continue
                    exact_input = json.dumps({"authorization_id":decision["authorization_id"]},
                        ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    running = connection.execute("SELECT operation_id FROM operations WHERE user_subject=? AND capability_name=? "
                        "AND capability_version=? AND input_hash=? AND status='running' AND created_at>=? ORDER BY created_at DESC LIMIT 1",
                        (user_subject, decision["authorization_capability"], decision["authorization_version"],
                         hashlib.sha256(exact_input.encode()).hexdigest(), decision["confirmed_at"])).fetchone()
                    if running and (decision["authorization_state"] == "approved" or decision["commit_operation_id"] == running["operation_id"]):
                        operation_id = running["operation_id"]
                        break
        from agentbridge.core.business_execution_progress import pending_progress
        progress = pending_progress(self.service.tasks, user_subject=user_subject, task_id=task_id)
        if progress:
            observed_operation = self.service.operations.get(progress["operationId"])
            previous = self.service.operations.get(operation_id) if operation_id else None
            if previous is None or observed_operation["created_at"] >= previous["created_at"]:
                operation_id = progress["operationId"]
        if operation_id:
            operation = self.service.operations.get(operation_id)
            if operation.get("user_subject") == user_subject:
                execution = _public_business_execution(operation, task)
                if execution:
                    if operation["status"] == "running":
                        execution.update(operationId=operation_id, requestId=operation["request_id"],
                            operationStartedAt=operation["created_at"])
                        if not progress or progress["operationId"] != operation_id:
                            execution["phase"] = "awaiting_progress"
                    if progress and progress["operationId"] == operation_id:
                        execution.update(operationId=operation_id, requestId=operation["request_id"],
                            operationStartedAt=operation["created_at"], actualPhase=progress["phase"],
                            phaseStartedAt=progress["phaseStartedAt"], phaseObservedAt=progress["phaseObservedAt"],
                            observedPhases=progress["observedPhases"])
                        if operation["status"] == "running" and task.get("status") not in {"succeeded", "failed", "outcome_unknown", "canceled", "expired"}:
                            execution["phase"] = {"verification_completed":"verifying_result"}.get(progress["phase"], progress["phase"])
                        if "request_observed" in progress["observedPhases"]:
                            execution["requestObserved"] = True
                        if operation["status"] == "running":
                            if "submission_invoked" in progress["observedPhases"]:
                                execution["submissionState"] = "invoked"
                            elif "submission_scheduled" in progress["observedPhases"]:
                                execution["submissionState"] = "scheduled"
                    if operation_linked and any(_unconsumed_pending_attempt(operation, row) for row in decisions):
                        execution.update(phase="not_submitted", reason="pre_submit_validation_failed")
                    result["businessExecution"] = execution
                    if execution.get("readOnlyQuery") == "oa_pending" and task.get("status") == "outcome_unknown":
                        from agentbridge.core.oa_pending_recovery import pending_recovery_presentation
                        recovery = pending_recovery_presentation(self.service, subject=user_subject, task_id=task_id)
                        result["oaPendingRecovery"] = recovery
                        result["oaPendingRecoveryAvailable"] = recovery["canProbe"]
        result["businessTiming"] = self._business_journey_timing(user_subject, task, operation_id, progress)
        return result

    def _business_journey_timing(self, subject, task, operation_id, progress):
        """Read existing durable boundaries; never infer a missing event time."""
        command = (task.get("summary") or {}).get("command") or {}
        stages = [{"stage":"task_created", "observedAt":task["created_at"]}]
        requested = _public_observation_time(command.get("requestedAt"))
        if requested:
            stages.append({"stage":"preparation_requested", "observedAt":requested})
        with self.service.tasks._connect() as connection:
            ready = connection.execute("SELECT MAX(i.created_at) FROM task_interactions t JOIN interactions i "
                "ON i.interaction_id=t.interaction_id AND i.user_subject=t.user_subject "
                "WHERE t.task_id=? AND t.user_subject=? AND i.interaction_type='business_input'",
                (task["task_id"], subject)).fetchone()[0]
            decision = connection.execute("SELECT MAX(created_at) FROM business_draft_decisions WHERE task_id=? AND user_subject=?",
                (task["task_id"], subject)).fetchone()[0]
        if ready:
            stages.append({"stage":"form_ready", "observedAt":ready})
        if decision and (not ready or decision >= ready):
            stages.append({"stage":"decision_recorded", "observedAt":decision})
        operation = self.service.operations.get(operation_id) if operation_id else None
        if operation:
            stages.append({"stage":"operation_started", "observedAt":operation["created_at"]})
            if operation.get("finished_at"):
                stages.append({"stage":"operation_terminal", "observedAt":operation["finished_at"]})
        stages.extend({"stage":item["phase"], "observedAt":item["observedAt"]} for item in (progress or {}).get("stages", []))
        expected = ["task_created"]
        if command:
            expected.append("preparation_requested")
        if ready or decision:
            expected.extend(["form_ready", "decision_recorded"])
        from agentbridge.adapters.seeyon_pending_actions import PendingActionContractMismatch
        from agentbridge.core.write_catalog import _TRUSTED_WRITE_DEFINITIONS
        pending_commits = {item["commit_capability"] for item in _TRUSTED_WRITE_DEFINITIONS.values()
                           if item["contract_error"] is PendingActionContractMismatch}
        if operation and (operation["capability_name"] in pending_commits or progress) and decision:
            expected.extend(["operation_started", "waiting_business_page", "final_revalidation", "submission_scheduled", "verifying_result"])
        if task["status"] in {"succeeded", "failed", "outcome_unknown", "canceled", "expired", "partially_succeeded"} and operation:
            expected.append("operation_terminal")
        present = {item["stage"] for item in stages}
        return {"schemaVersion":"agentbridge.business-timing.v1", "taskId":task["task_id"],
            "operationId":operation_id, "requestId":operation.get("request_id") if operation else command.get("commandKey"),
            "clockSource":"central.wall", "status":task["status"], "stages":stages,
            "missingStages":[stage for stage in expected if stage not in present]}

    def task_projections(self, account: dict, task_ids: list[str], *, versions: list[int] | None = None) -> dict:
        if not isinstance(task_ids, list) or not 1 <= len(task_ids) <= 32:
            raise ValueError("task ids must contain between 1 and 32 identifiers")
        if versions is not None and (not isinstance(versions, list) or len(versions) != len(task_ids)
                or any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for value in versions)):
            raise ValueError("versions must match the bounded task identifiers")
        normalized = []
        for task_id in task_ids:
            if not isinstance(task_id, str):
                raise ValueError("task id must be a UUID")
            try:
                canonical = str(UUID(task_id))
            except (ValueError, AttributeError) as exc:
                raise ValueError("task id must be a UUID") from exc
            if canonical != task_id.lower():
                raise ValueError("task id must be a UUID")
            if canonical not in normalized:
                normalized.append(canonical)
        visible = self.service.tasks.workspace_task_ids(user_subject=account["user_subject"], task_ids=normalized,
                                                       task_scope=self.store.view_task_scope(account))
        items, unavailable = [], []
        for task_id in normalized:
            if task_id not in visible:
                unavailable.append(task_id)
                continue
            try:
                # Version hints never bypass live access, presentation expiry,
                # actionable source TTL or a freshly signed active interaction.
                detail = self._task_projection(account, task_id, include_history=False)
            except (KeyError, PermissionError):
                unavailable.append(task_id)
                continue
            items.append({"taskId": task_id, "version": detail["task"]["version"],
                          "unchanged": False, "detail": detail})
        return {"items": items, "unavailableTaskIds": unavailable}

    def history_page(self, account: dict, *, before_created_at: str | None = None,
                     before_kind: str | None = None, before_id: str | None = None,
                     limit: int = 32, message_max_sequence: int | None = None) -> dict:
        cursor = (before_created_at, before_kind, before_id)
        if any(value is not None for value in cursor):
            if not all(value is not None for value in cursor):
                raise ValueError("all workspace history cursor fields are required")
            if (not isinstance(before_created_at, str) or len(before_created_at) > 40
                    or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:\+00:00|Z)", before_created_at)):
                raise ValueError("workspace history cursor timestamp must be UTC ISO-8601")
            # Preserve stored fractional precision: a cursor is a keyset key,
            # so normalizing .000000 away would skip rows tied at that instant.
            before_created_at = before_created_at.replace("Z", "+00:00")
            datetime.fromisoformat(before_created_at)
            if before_kind not in {"message", "task"}:
                raise ValueError("workspace history cursor kind is invalid")
            if not isinstance(before_id, str) or str(UUID(before_id)) != before_id:
                raise ValueError("workspace history cursor id must be a canonical UUID")
        limit = min(max(int(limit), 1), 32)
        rows = self.service.tasks.list_workspace_history(
            user_subject=account["user_subject"], before_created_at=before_created_at,
            before_kind=before_kind, before_id=before_id, limit=limit + 1,
            message_max_sequence=message_max_sequence, chat_endpoints=self.store.visible_chat_endpoints(account),
            task_scope=self.store.view_task_scope(account))
        has_more, selected = len(rows) > limit, rows[:limit]
        # Rows descend from newest to oldest. Workspace admission records its
        # question before a task; asynchronous channel projections may arrive
        # after that task completes and cannot define the same turn boundary.
        # Trimmed rows stay behind the actual returned cursor for the next
        # page. With no user boundary, return the bounded slice unchanged so
        # large single turns and task-only histories always make progress.
        oldest_user = next((index for index in range(len(selected) - 1, -1, -1)
                            if selected[index]["kind"] == "message"
                            and selected[index]["message"].get("role") == "user"), None)
        if oldest_user is not None and oldest_user < len(selected) - 1:
            try:
                origin = self.service.tasks.get_endpoint(
                    selected[oldest_user]['message']['source_endpoint_id'], user_subject=account['user_subject'])
            except (TaskNotFound, ValueError):
                origin = {}
            if origin.get('client_type') in {'web','webchat'} and origin.get('account_id') == account['account_id']:
                selected = selected[:oldest_user + 1]
                has_more = True
        messages = self._project_timeline_entries(account,
            [row["message"] for row in reversed(selected) if row["kind"] == "message"])
        task_ids = [row["id"] for row in selected if row["kind"] == "task"]
        projections = self.task_projections(account, task_ids) if task_ids else {
            "items": [], "unavailableTaskIds": []}
        return {"schemaVersion": "agentbridge.workspace-history.v1",
                "timeline": {"items": messages},
                "cards": [item["detail"] for item in projections["items"]],
                "unavailableTaskIds": projections["unavailableTaskIds"],
                "hasMore": has_more,
                "nextCursor": {"createdAt": selected[-1]["created_at"],
                               "kind": selected[-1]["kind"], "id": selected[-1]["id"]}
                if has_more else None}

    def current(self, account: dict, *, active_limit=20, recent_limit=8, message_limit=80,
                history_limit=0) -> dict:
        active_limit = min(max(int(active_limit), 1), 20)
        recent_limit = min(max(int(recent_limit), 0), 8)
        message_limit = min(max(int(message_limit), 1), 80)
        # Watermarks precede every snapshot read. Bound chat to this watermark;
        # subsequent commits are replayed by SSE, including an explicit zero.
        timeline_cursor = self.timeline_cursor(account)
        event_cursor = self.event_cursor(account)
        history_limit = min(max(int(history_limit), 0), 32)
        task_scope = self.store.view_task_scope(account)
        if history_limit:
            history = self.history_page(account, limit=history_limit, message_max_sequence=timeline_cursor)
            active = self.service.tasks.list_tasks(user_subject=account["user_subject"], active_only=True,
                                                   limit=active_limit + 1, task_scope=task_scope)
            known = {card["task"]["task_id"] for card in history["cards"]} | set(history["unavailableTaskIds"])
            extra_ids = [task["task_id"] for task in active[:active_limit] if task["task_id"] not in known]
            extra = self.task_projections(account, extra_ids) if extra_ids else {"items": [], "unavailableTaskIds": []}
            messages = history["timeline"]["items"]
            return {"schemaVersion": "agentbridge.workspace-current.v1",
                    "cards": history["cards"] + [item["detail"] for item in extra["items"]],
                    "unavailableTaskIds": history["unavailableTaskIds"] + extra["unavailableTaskIds"],
                    "timeline": {"items": messages, "cursor": timeline_cursor,
                                 "oldestSequence": min((entry["sequence"] for entry in messages), default=None),
                                 "hasMore": history["hasMore"]},
                    "history": {key: history[key] for key in ("schemaVersion", "hasMore", "nextCursor")},
                    "dispatches": {"items": self.list_chat_dispatches(account, active_only=True, limit=20)},
                    "cursors": {"timeline": timeline_cursor, "event": event_cursor},
                    "hasMoreActive": len(active) > active_limit, "hasMoreRecent": history["hasMore"]}
        active = self.service.tasks.list_tasks(user_subject=account["user_subject"], active_only=True,
                                               limit=active_limit + 1, task_scope=task_scope)
        recent = self.service.tasks.list_tasks(user_subject=account["user_subject"], terminal_only=True,
                                               limit=recent_limit + 1, task_scope=task_scope) if recent_limit else []
        selected = active[:active_limit] + recent[:recent_limit]
        projections = self.task_projections(account, [task["task_id"] for task in selected]) if selected else {
            "items": [], "unavailableTaskIds": []}
        messages = self.list_timeline(account, entry_type="chat_message", before_sequence=timeline_cursor + 1,
                                      limit=message_limit + 1)
        more_messages = len(messages) > message_limit
        messages = messages[-message_limit:]
        return {"schemaVersion": "agentbridge.workspace-current.v1",
                "cards": [item["detail"] for item in projections["items"]],
                "unavailableTaskIds": projections["unavailableTaskIds"],
                "timeline": {"items": messages, "cursor": timeline_cursor,
                             "oldestSequence": messages[0]["sequence"] if messages else None,
                             "hasMore": more_messages},
                "dispatches": {"items": self.list_chat_dispatches(account, active_only=True, limit=20)},
                "cursors": {"timeline": timeline_cursor, "event": event_cursor},
                "hasMoreActive": len(active) > active_limit, "hasMoreRecent": len(recent) > recent_limit}

    def artifact_history(self, account: dict, *, limit: int = 20) -> list[dict]:
        limit = min(max(int(limit), 1), 50)
        artifacts = self.service.tasks.list_user_artifacts(
            user_subject=account["user_subject"], task_scope=self.store.view_task_scope(account),
            limit=min(max(limit * 10, 100), 500),
        )
        artifacts.sort(
            key=lambda item: str(item.get("updated_at") or ""),
            reverse=True,
        )
        grouped: dict[str, list[dict]] = {}
        for artifact in artifacts:
            grouped.setdefault(artifact["task_id"], []).append(artifact)
        items = []
        for task_id, task_artifacts in grouped.items():
            if len(items) >= limit:
                break
            try:
                self.service.require_task_result_access(user_subject=account["user_subject"], task_id=task_id)
                task = self.service.tasks.get_task(task_id, user_subject=account["user_subject"])
            except (KeyError, PermissionError):
                continue
            task_artifacts.sort(
                key=lambda item: (
                    str(item.get("created_at") or ""),
                    str(item.get("artifact_id") or ""),
                )
            )
            items.append(
                {
                    "task": self._public_tasks(account, [task])[0],
                    "plan": None,
                    "events": [],
                    "artifacts": [
                        self._artifact_projection(account, item) for item in task_artifacts
                    ],
                    "interaction": None,
                }
            )
        return items

    def analytics_report(self, account: dict, report_id: str) -> dict:
        raise WorkspaceArtifactError('CAPABILITY_RETIRED', '旧数据库报告入口已退役。请重新查询导出。')

    def _database_reports(self, subject, source_id, task_id):
        from agentbridge.core.business_skills import SkillRejected
        from agentbridge.database.independent import IndependentDatabase, DatabaseRejected
        from agentbridge.database.reports import Reports

        def check_query(query_capability):
            try:
                self.service.require_task_result_access(user_subject=subject, task_id=task_id)
                for capability in ('database.report.download', query_capability):
                    self.service.validate_skill_task(subject, task_id, capability=capability, source_id=source_id)
            except (SkillRejected, PermissionError, KeyError):
                raise DatabaseRejected('DATABASE_REPORT_DENIED') from None

        return Reports(IndependentDatabase(self.service.home), check_query=check_query if task_id else None)

    def database_report(self, account: dict, source_id: str, report_id: str, *, artifact_id=None) -> dict:
        from agentbridge.database.independent import DatabaseRejected
        subject = account['user_subject']
        try:
            links = self.service.tasks.database_report_artifacts(subject, source_id, report_id)
            if artifact_id is not None:
                if artifact_id not in links:
                    raise DatabaseRejected('DATABASE_REPORT_DENIED')
                task = links[artifact_id]
            else:
                if len(links) > 1:
                    raise DatabaseRejected('DATABASE_REPORT_DENIED')
                task = next(iter(links.values()), None)
            return self._database_reports(subject, source_id, task).web_download(subject, source_id, report_id)
        except PermissionError as exc:
            raise WorkspaceArtifactError('DATABASE_REPORT_DENIED', '此文件不可下载，请检查权限或重新导出。') from exc
        except DatabaseRejected as exc:
            raise WorkspaceArtifactError(str(exc),'此文件不可下载，请检查权限或重新导出。') from exc

    def database_original(self, account: dict, source_id: str, log_id: str, *,
                          comment_offset=0, comment_anchor=None, source_revision=None) -> dict:
        from agentbridge.database.independent import IndependentDatabase
        return IndependentDatabase(self.service.home).read_original(
            account['user_subject'], source_id, log_id, comment_offset=comment_offset, comment_anchor=comment_anchor,
            source_revision=source_revision)

    def _database_artifact_identity(self, account: dict, artifact: dict) -> tuple[str, str]:
        match = re.fullmatch(r"/api/database/reports/([a-z][a-z0-9_-]{0,63})/([0-9a-f]{32})/download", str(artifact.get("download_url") or ""))
        if not match:
            raise WorkspaceArtifactError("DATABASE_REPORT_UNAVAILABLE", "原报告记录不可用，请重新查询导出。")
        owned = self.service.tasks.get_artifact(task_id=artifact["task_id"], artifact_id=artifact["artifact_id"],
            user_subject=account["user_subject"], include_source_ref=True)
        if owned.get("source_ref") != f"{match[2]}:{artifact['task_id']}":
            raise WorkspaceArtifactError("DATABASE_REPORT_UNAVAILABLE", "原报告记录不可用，请重新查询导出。")
        return match[1], match[2]

    def _artifact_projection(self, account: dict, artifact: dict) -> dict:
        result = _public_artifact(artifact)
        if artifact.get("artifact_type") != "database_csv":
            return result
        from agentbridge.database.independent import DatabaseRejected
        try:
            source_id, report_id = self._database_artifact_identity(account, artifact)
            subject = account['user_subject']
            retained = self._database_reports(subject, source_id, artifact['task_id']).describe(subject, source_id, report_id)
            if retained['download_url'] and len(self.service.tasks.database_report_artifacts(subject, source_id, report_id)) > 1:
                retained['download_url'] += '?artifact_id=' + artifact['artifact_id']
        except (DatabaseRejected, WorkspaceArtifactError, KeyError, PermissionError):
            return {**result, "state":"expired", "download_url":None,
                    "report_state":"unavailable", "can_reissue":False}
        return {**result, "state":retained["state"], "download_url":retained["download_url"],
                "expires_at":retained["download_expires_at"], "report_expires_at":retained["report_expires_at"],
                "report_state":"ready", "can_reissue":retained["can_reissue"]}

    def reissue_artifact(
        self,
        account: dict,
        *,
        task_id: str,
        artifact_id: str,
    ) -> dict:
        self.require_task_origin(account, task_id)
        self.service.require_task_result_access(user_subject=account["user_subject"], task_id=task_id)
        artifact = self.service.tasks.get_artifact(task_id=task_id, artifact_id=artifact_id,
            user_subject=account["user_subject"])
        if artifact.get("artifact_type") == "database_csv":
            from agentbridge.database.independent import DatabaseRejected
            try:
                source_id, report_id = self._database_artifact_identity(account, artifact)
                subject = account['user_subject']
                self._database_reports(subject, source_id, task_id).renew_web_download(subject, source_id, report_id)
            except DatabaseRejected as exc:
                raise WorkspaceArtifactError("DATABASE_REPORT_UNAVAILABLE", "原报告已过期或访问权限已变化，请重新查询导出。") from exc
            return self.task_detail(account, task_id)
        task = self.service.tasks.get_task(task_id, user_subject=account["user_subject"])
        if task["agent_host"] in {"pi", "nanobot"}:
            dispatch = self.store.dispatch_for_result(task, account)
            if dispatch is not None:
                binding = self.store.dispatch_binding(dispatch)
                try:
                    renewed = self._bound_client(binding).reissue_artifact(binding, dispatch, task_id, artifact_id)
                except GatewayRequestError:
                    renewed = "unavailable"
                if renewed == "renewed":
                    return self.task_detail(account, task_id)
                if renewed != "owner_required":
                    raise WorkspaceArtifactError("ARTIFACT_REISSUE_UNAVAILABLE", "原宿主暂未确认下载入口已更新，请刷新文件状态。")
                # The live signed-in owner can independently request the retained file.
        result = self.service.reissue_document_download(
            user_subject=account["user_subject"],
            task_id=task_id,
            artifact_id=artifact_id,
        )
        if result.get("status") != "succeeded":
            code = str(result.get("error", {}).get("code") or "REISSUE_FAILED")
            messages = {
                "LOGIN_REQUIRED": "对应系统登录已失效，请先登录后再重新生成下载。",
                "DOWNLOAD_NOT_FOUND": "原文件记录不存在，无法重新生成下载。",
                "DOWNLOAD_ACCESS_DENIED": "无权重新生成这份文件。",
                "DOWNLOAD_INTEGRITY_FAILED": "原文件记录校验失败，无法重新生成下载。",
                "ARTIFACT_REISSUE_UNSUPPORTED": "这个文件暂不支持重新生成下载。",
                "ARTIFACT_REISSUE_CONFLICT": "文件已在另一端更新，请刷新后重试。",
                "REPORT_REGENERATION_FAILED": "报告数据暂时无法重新读取，请稍后再试。",
            }
            raise WorkspaceArtifactError(
                code,
                messages.get(code, "重新生成文件失败，请稍后再试。"),
            )
        return self.task_detail(account, task_id)

    def continue_task(self, account: dict, task_id: str) -> dict:
        from agentbridge.core import conversation_heads, conversations
        subject = account["user_subject"]
        with self.store._connect() as db:
            if (conversation_heads.enabled(db, subject) or conversation_heads.pending(db, subject)
                    or account.get("session_id") and conversations.endpoints(db, subject)):
                conversations.changed()
        binding = self.require_task_origin(account, task_id)
        task = self.service.tasks.get_task(task_id, user_subject=account["user_subject"])
        if task.get("status") == "outcome_unknown":
            # A conversational continuation can choose a write path. Unknown
            # outcomes only expose the separate, closed read-only query action.
            raise ValueError("原提交结果仍待核对，请使用只读查询或到业务系统核对；不要重复提交。")
        response = self.service.resolve_host_task_continuation(
            user_subject=account["user_subject"],
            agent_host=binding["host_type"],
            endpoint_key=binding["endpoint_key"],
            task_id=task_id,
            reuse_selected=False,
            allow_follow_up=False,
        )
        if response.get("status") != "selected":
            raise KeyError(f"task not found: {task_id}")
        task = response["task"]
        return {
            "status": "selected",
            "task": {
                "task_id": task["taskId"],
                "title": task["title"],
                "status": task["status"],
            },
            "continuation": response["continuation"],
            "message": f"继续刚才选择的“{task['title']}”任务。",
        }

    def list_events(
        self,
        account: dict,
        *,
        after_event_id: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        return [
            _public_event(event)
            for event in self.service.tasks.list_user_events(
                user_subject=account["user_subject"],
                after_event_id=after_event_id,
                task_scope=self.store.view_task_scope(account), limit=limit,
            )
        ]

    def latest_event_id(self, account: dict) -> str | None:
        return self.service.tasks.latest_user_event_id(
            user_subject=account["user_subject"], task_scope=self.store.view_task_scope(account),
        )

    def event_cursor(self, account: dict) -> str:
        return self.service.tasks.current_user_event_cursor(
            user_subject=account["user_subject"], task_scope=self.store.view_task_scope(account),
        )

    def list_timeline(
        self,
        account: dict,
        *,
        after_sequence: int | None = None,
        before_sequence: int | None = None,
        entry_type: str | None = None,
        limit: int = 200,
    ) -> list[dict]:
        entries = self.service.tasks.list_timeline(user_subject=account["user_subject"],
            after_sequence=after_sequence, before_sequence=before_sequence, entry_type=entry_type, limit=limit,
            chat_endpoints=self.store.visible_chat_endpoints(account), task_scope=self.store.view_task_scope(account))
        return self._project_timeline_entries(account, entries)

    def _project_timeline_entries(self, account: dict, entries: list[dict]) -> list[dict]:
        from agentbridge.core.telegram_media_receipts import failure_attachment
        from agentbridge.workspace import work_log_recovery
        endpoints = {
            endpoint["endpoint_id"]: endpoint
            for endpoint in self.service.tasks.list_endpoints(
                user_subject=account["user_subject"],
                active_only=False,
                limit=100,
            )
        }
        hosts = self.store.endpoint_host_names(account["account_id"])
        attachment_ids = [item.get("attachmentId") for entry in entries
            for item in _timeline_attachments(entry)]
        media = self.service.timeline_attachments.public_metadata(user_subject=account["user_subject"],
            attachment_ids=attachment_ids)
        from agentbridge.core import actionable_results as actions
        from agentbridge.core import workspace_query_delivery as query_delivery
        from agentbridge.core.endpoint_instances import endpoint_instances
        cutoff_24h = (actions._now() - timedelta(hours=24)).isoformat()
        candidates = [e["dedupe_key"].removeprefix("message:") for e in entries
                      if e.get("entry_type") == "chat_message" and
                      endpoints.get(e.get("source_endpoint_id"), {}).get("client_type") == "telegram"
                      and str(e.get("dedupe_key") or "").startswith("message:")
                      and str(e.get("created_at") or "") >= cutoff_24h]
        reference_ids = set()
        if candidates:
            subject = account["user_subject"]
            with self.service.tasks._connect() as db:
                ownership = endpoint_instances(db, subject)
                valid_pairs = set()
                web_endpoints = [
                    ep for ep in endpoints.values()
                    if ep.get("state") == "active" and ep.get("client_type") in {"web", "webchat"}
                    and (ep.get("account_id") == account["account_id"] or ep.get("endpoint_id") == account.get("endpoint_id"))
                ]
                tg_endpoints = [
                    ep for ep in endpoints.values()
                    if ep.get("state") == "active" and ep.get("client_type") == "telegram"
                ]
                for web_ep in web_endpoints:
                    scope = ownership.get(web_ep["endpoint_id"])
                    if not scope:
                        continue
                    peers = []
                    for tg_ep in tg_endpoints:
                        if ownership.get(tg_ep["endpoint_id"]) != scope:
                            continue
                        paired = query_delivery.pair(db, subject, web_ep["endpoint_id"], tg_ep["endpoint_id"], ownership)
                        if paired:
                            peers.append((paired[0]["endpoint_id"], paired[1]))
                    if len(peers) == 1:
                        valid_pairs.add(peers[0])
                if valid_pairs:
                    for row in db.execute(
                        "SELECT entry_id, endpoint_id, authority FROM telegram_history_receipts WHERE subject=? AND message_key IN ("
                        + ",".join("?" for _ in candidates) + ")",
                        (subject, *candidates),
                    ):
                        if (row["endpoint_id"], row["authority"]) in valid_pairs:
                            reference_ids.add(row["entry_id"])
        projected = []
        for entry in entries:
            if _timeline_attachments(entry):
                entry = {**entry, "payload":{**entry["payload"], "attachments":[
                    media.get(item.get("attachmentId"), failure_attachment(item) or {"type":"image", "attachmentId":item.get("attachmentId"),
                        "fileName":item.get("fileName", "附加图片"), "state":"unavailable", "mediaUrl":None})
                    for item in _timeline_attachments(entry)]}}
            source = endpoints.get(entry.get("source_endpoint_id")) or {}
            own_web = source.get("client_type") in {"web", "webchat"} and source.get("account_id") == account["account_id"]
            public = _public_timeline_entry(entry, source=source,
                is_origin=own_web or entry.get("source_endpoint_id") == account.get("endpoint_id"))
            if (entry.get("entry_type") == "chat_message" and entry.get("role") == "assistant"
                    and source.get("agent_host")):
                public["source"]["hostType"] = source["agent_host"]
            if entry.get("source_endpoint_id") in hosts:
                public["source"]["host"] = hosts[entry["source_endpoint_id"]]
            if public["entry_id"] in reference_ids and str(entry.get("created_at") or "") >= cutoff_24h:
                public["referenceable"] = True
            if str(entry.get("created_at") or "") >= cutoff_24h:
                recovery = work_log_recovery.project(self, account, entry, source,
                                                     referenceable=public.get("referenceable") is True)
                if recovery:
                    public["workLogRecovery"] = recovery
            projected.append(public)
        return projected

    def timeline_cursor(self, account: dict) -> int:
        return self.service.tasks.latest_timeline_sequence(
            user_subject=account["user_subject"],
        )

    def timeline_attachment(self, account: dict, attachment_id: str) -> dict:
        from agentbridge.core.telegram_media_receipts import authorize_download
        authorize_download(self.service, account['user_subject'], attachment_id)
        try:
            attachment = self.service.timeline_attachments.ready_payload(
                attachment_id
            )
        except TimelineAttachmentNotFound as exc:
            raise WorkspaceArtifactError(
                "TIMELINE_ATTACHMENT_NOT_FOUND",
                "The timeline attachment was not found.",
            ) from exc
        except TimelineAttachmentExpired as exc:
            raise WorkspaceArtifactError(
                "TIMELINE_ATTACHMENT_EXPIRED",
                "The timeline attachment has expired.",
            ) from exc
        except TimelineAttachmentIntegrityError as exc:
            raise WorkspaceArtifactError(
                "TIMELINE_ATTACHMENT_INTEGRITY_FAILED",
                "The timeline attachment failed its integrity check.",
            ) from exc
        if attachment["user_subject"] != account["user_subject"]:
            raise PermissionError("timeline attachment belongs to another user")
        return attachment
