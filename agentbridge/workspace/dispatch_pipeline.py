"""Workspace chat dispatch lifecycle, streaming, reconciliation, and gateway routing."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import logging
import sqlite3
import threading
import time
from typing import Any, Iterator
from urllib.parse import urlsplit
from uuid import uuid4

from agentbridge.core import conversation_media_xlsx as xlsx

from agentbridge.core.commit_notifications import current_version, wait_for_change
from agentbridge.core.tasks import WORKSPACE_RESPONSE_MAX_CHARACTERS
from agentbridge.workspace.formatting import (
    WorkspaceChatResult,
    _HOST_DISPATCH_RETRY_DELAYS,
    _HOST_DISPATCH_TERMINAL_STATES,
    _HOST_TRANSPORT_ERROR_CODES,
    _is_safe_recoverable_pre_accept_error,
    _may_have_reached_host,
    _safe_text,
    _terminal_chat_failure_text,
    _validated_chat_attachments,
    _visible_messages,
    _workspace_gateway_failure_text,
)
from agentbridge.workspace.gateway import GatewayRequestError, OpenClawGatewayClient
from agentbridge.workspace.host_instances import LEGACY_INSTANCE_ID
from agentbridge.workspace.skill_choice import host_message, normalize_choice, verify_choice, verify_shared_choice
from agentbridge.workspace.stores import WorkspaceConflictError, normalize_skill_trial


_LOG = logging.getLogger(__name__)


class SharedStopNotifications:
    """Best-effort, run-specific aborts after a durable shared stop. Never queue or retry."""

    LIMIT = 4

    def __init__(self):
        self._lock = threading.Lock()
        self._workers = set()
        self._closed = False

    def send(self, gateway, binding, dispatch):
        did = dispatch["dispatch_id"]
        # Keep no request content, credentials or references to mutable dispatch state.
        session = binding["session_key"]
        run = dispatch["accepted_run_id"]
        if not gateway or not run or not run.strip() or session != dispatch["conversation_ref"]:
            _LOG.warning("Shared stop notification unavailable dispatch_id=%s", did)
            return

        def notify():
            try:
                outcome = gateway.stop_generation(
                    {"session_key": session}, {"conversation_ref": session, "accepted_run_id": run})
                if outcome != "stopped":
                    _LOG.warning("Shared stop notification unconfirmed dispatch_id=%s", did)
            except Exception as exc:
                _LOG.warning("Shared stop notification failed dispatch_id=%s error=%s", did, type(exc).__name__)
            finally:
                with self._lock:
                    self._workers.discard(threading.current_thread())

        with self._lock:
            if self._closed or len(self._workers) >= self.LIMIT:
                # Central generationStatus already tells the host to terminate.
                _LOG.warning("Shared stop notification skipped dispatch_id=%s", did)
                return
            worker = threading.Thread(target=notify, name="workspace-shared-stop", daemon=True)
            self._workers.add(worker)
            try:
                worker.start()
            except RuntimeError:
                self._workers.discard(worker)
                _LOG.warning("Shared stop worker unavailable dispatch_id=%s", did)

    def close(self):
        with self._lock:
            self._closed = True
            workers = tuple(self._workers)
        deadline = time.monotonic() + 2
        for worker in workers:
            worker.join(timeout=max(0, deadline - time.monotonic()))


class WorkspaceDispatchMixin:
    def chat_history(self, account: dict, *, limit: int = 100) -> dict:
        try:
            binding = self.store.view_host(account)
        except PermissionError:
            # Local account-scoped history still works when its original host is suspended.
            return {"messages": [], "sessionId": None, "source": "workspace_timeline"}
        from agentbridge.core.conversation_turns import gateway_history_managed
        origin = {"hostType": binding["host_type"], "instanceId": binding["instance_id"]}
        if (binding["instance_id"] != LEGACY_INSTANCE_ID or
                gateway_history_managed(self.store, account["user_subject"])):
            history = self.store.host_chat_history(binding, limit=limit)
            for message in history["messages"]:
                message.update(origin)
            return {**history, "source": "workspace_timeline"}
        gateway = self._gateway()
        result = gateway.call(
            "chat.history",
            {
                "sessionKey": account["openclaw_session_key"],
                "limit": min(max(int(limit), 1), 200),
                "maxChars": 200_000,
            },
            timeout_seconds=20,
        )
        from agentbridge.workspace.skill_delivery import delivered_preview_history
        result = delivered_preview_history(self.service, binding, result, account_id=account['account_id'])
        return {
            "messages": [{**message, **origin} for message in _visible_messages(result)],
            "sessionId": (
                _safe_text(result.get("sessionId"), 256)
                if isinstance(result, dict)
                else None
            ),
        }

    def chat_stream(
        self,
        account: dict,
        *,
        timeout_seconds: float = 25,
    ) -> Iterator[dict[str, Any]]:
        binding = self.store.view_host(account)
        if binding["instance_id"] != LEGACY_INSTANCE_ID:
            return iter(())
        source = self._gateway().stream(
            session_key=binding["session_key"],
            timeout_seconds=timeout_seconds,
        )
        # Old tabs can keep a private SSE reader open across a mode change.
        return ({**event, "hostType": binding["host_type"], "instanceId": binding["instance_id"]}
                for event in source if not str(event.get("runId") or "").startswith("shared:"))

    def send_chat_stream(
        self,
        account: dict,
        *,
        message: str,
        idempotency_key: str | None = None,
        attachments: list[dict] | None = None,
        skill_trial: dict | None = None,
        skill_choice: dict | None = None,
        instance_id: str | None = None,
        expected_revision: int | None = None,
        conversation: dict | None = None,
        continuation_task_id: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        if self.gateway is None and not self.host_routes:
            self._gateway()
        message = str(message or "").strip()
        shared = bool(isinstance(conversation,dict) and (conversation.get("id") or "create" in conversation))
        sheet = webp = False
        if (shared and conversation.get("id") and instance_id and isinstance(attachments, list)
                and any(isinstance(item, dict) and item.get("mimeType") not in ("image/png", "image/jpeg", "application/pdf")
                        for item in attachments)):
            from agentbridge.core import conversation_heads, conversation_media, conversations

            subject = account["user_subject"]
            with self.store._connect() as db:
                db.execute("BEGIN")
                if conversation_heads.enabled(db, subject):
                    routes = conversations.endpoints(db, subject)
                    for route in routes.values():
                        if route["instanceId"] == instance_id and route["channel"] == "web":
                            sheet = conversation_media.sheet_allowed(db, subject, route)
                            webp = conversation_media.webp_allowed(db, subject, route)
                            break
        normalized_attachments = _validated_chat_attachments(attachments, shared=shared, sheet=sheet, webp=webp)
        skill_trial = normalize_skill_trial(skill_trial)
        skill_choice = normalize_choice(skill_choice)
        if skill_choice and (skill_trial or continuation_task_id):
            raise ValueError("不能在试用或续办时更换助手。")
        if skill_trial is not None and (not message or len(message) > 3000 or '\0' in message or normalized_attachments):
            raise ValueError('短试用仅支持1至3000字的文本，不支持附件')
        if not message and normalized_attachments:
            message = "上传共享附件" if shared else "请处理附加图片中的内容。"
        if not message or len(message) > 20_000:
            raise ValueError("chat message is empty or too long")
        effective_key = _safe_text(idempotency_key, 128) or str(uuid4())
        dispatch, _reused = self.store.accept_chat_request(
            service=self.service,
            account_id=account["account_id"],
            user_subject=account["user_subject"],
            message=message,
            idempotency_key=effective_key,
            attachments=normalized_attachments,
            tasks=self.service.tasks,
            attachment_store=self.service.timeline_attachments,
            media_base_url=self.service.trusted_card_base_url,
            instance_id=instance_id, expected_revision=expected_revision, continuation_task_id=continuation_task_id,
            skill_trial=skill_trial,
            conversation=conversation,
            login_id=account.get('session_id'),
            skill_choice=skill_choice,
            validate_skill_choice=lambda choice: (
                verify_shared_choice if shared else verify_choice
            )(self.service, account["user_subject"], choice),
            validate_skill_trial=lambda db, trial: self.service.skill_authoring.validate_workspace_trial(
                db, account['user_subject'], trial),
        )
        self._ensure_dispatch_worker(account["account_id"], dispatch["instance_id"])
        return self._stream_host_dispatch(
            user_subject=account["user_subject"],
            dispatch_id=dispatch["dispatch_id"],
        )

    def list_chat_dispatches(
        self,
        account: dict,
        *,
        active_only: bool = True,
        limit: int = 20,
    ) -> list[dict]:
        items = []
        instance_id = self.store.view_instance_id(account)
        if instance_id is None:
            return []
        for dispatch in self.store.list_host_dispatches(
            user_subject=account["user_subject"],
            instance_id=instance_id,
            active_only=active_only,
            limit=limit,
        ):
            if dispatch["idempotency_key"].startswith("shared:"):
                continue
            try:
                message = self.service.tasks.get_timeline_message(
                    user_subject=account["user_subject"],
                    message_key=dispatch["message_key"],
                )
            except Exception:
                message = {"text": ""}
            items.append(
                {
                    "dispatchId": dispatch["dispatch_id"],
                    "instanceId": dispatch["instance_id"],
                    "hostType": dispatch["agent_host"],
                    "hasPrivateCard": dispatch["has_private_card"] and dispatch["state"] == "accepted",
                    **({"canStopGeneration": True} if dispatch["agent_host"] in {"pi", "nanobot", "openclaw"} and dispatch["state"] == "accepted" else {}),
                    "cardRevision": dispatch.get("card_revision"),
                    "state": dispatch["state"],
                    "runId": dispatch["accepted_run_id"],
                    "idempotencyKey": dispatch["idempotency_key"],
                    "requestMessage": message.get("text") or "",
                    "attemptCount": dispatch["attempt_count"],
                    "retryCount": dispatch["retry_count"],
                    "createdAt": dispatch["created_at"],
                    "updatedAt": dispatch["updated_at"],
                    "deadlineAt": dispatch["deadline_at"],
                    "lastErrorCode": dispatch["last_error_code"],
                }
            )
        return items

    def private_card_url(self, account: dict, dispatch_id: str, *, expected_revision: int | None = None) -> str:
        dispatch = self.store.get_host_dispatch(dispatch_id, user_subject=account["user_subject"])
        if (dispatch["account_id"] != account["account_id"] or not dispatch["accepted_run_id"]
                or dispatch["state"] != "accepted" or dispatch["instance_id"] == LEGACY_INSTANCE_ID):
            raise KeyError("该请求当前没有待办可信卡。")
        binding = self.store.dispatch_binding(dispatch)
        result = self._bound_client(binding).private_card(dispatch, binding, dispatch["accepted_run_id"])
        if not result.get("available"):
            raise KeyError("该请求当前没有待办可信卡。")
        if expected_revision is not None and result.get("cardRevision") != expected_revision:
            raise KeyError("可信卡已更新，请回到原任务打开当前卡。")
        target = urlsplit(result["url"])
        trusted = urlsplit(self.service.trusted_card_base_url or "")
        if (target.scheme != "https" or target.hostname != trusted.hostname or (target.port or 443) != (trusted.port or 443)
                or target.username or target.password or target.fragment):
            raise PermissionError("可信卡签发地址与中央服务不符。")
        return result["url"]

    def cancel_chat_dispatch(
        self,
        account: dict,
        dispatch_id: str,
    ) -> dict:
        self._ephemeral_deltas.clear(dispatch_id)
        dispatch = self.store.cancel_host_dispatch(
            dispatch_id,
            user_subject=account["user_subject"],
        )
        self.performance.record(dispatch, "workspace.host.terminal", status=dispatch["state"],
                                terminal=True, user_cancelled=True)
        return {
            "dispatchId": dispatch["dispatch_id"],
            "state": dispatch["state"],
        }

    def stop_chat_generation(self, account, dispatch_id):
        dispatch = self.store.get_host_dispatch(dispatch_id, user_subject=account["user_subject"])
        if dispatch["account_id"] != account["account_id"] or dispatch["agent_host"] not in {"pi", "nanobot", "openclaw"}:
            raise KeyError("此请求没有可停止的运行。")
        if dispatch["state"] != "accepted" or not dispatch["accepted_run_id"]:
            raise WorkspaceConflictError("HOST_DISPATCH_CANCEL_NOT_ALLOWED")
        binding = self.store.dispatch_binding(dispatch)
        shared_gateway = binding["instance_id"] == LEGACY_INSTANCE_ID and dispatch["idempotency_key"].startswith("shared:")
        if binding["instance_id"] == LEGACY_INSTANCE_ID:
            if dispatch["agent_host"] != "openclaw" or binding["session_key"] != dispatch["conversation_ref"]:
                raise PermissionError("原运行绑定不符。")
            state = (self.store.stop_shared_openclaw(dispatch) if shared_gateway
                     else self._gateway().stop_generation(binding, dispatch))
        else:
            state = self._bound_client(binding).stop_generation(binding, dispatch)
        if state == "stopped":
            self._ephemeral_deltas.revoke(
                dispatch_id,
                db_path=self.store.db_path,
                user_subject=account["user_subject"],
                run_id=dispatch["accepted_run_id"],
            )
            if shared_gateway:
                self.performance.record(dispatch, "workspace.host.terminal", status=state,
                                        terminal=True, user_cancelled=True)
                # Central has already ended the shared turn, so a late or
                # missing Gateway reply cannot extend the generation lease.
                self._stop_notifications.send(self.gateway, binding, dispatch)
            else:
                # The stream worker owns the final outcome and may have already
                # recorded it. A successful stop receipt only proves user intent.
                self.performance.record(dispatch, "workspace.host.stop_confirmed",
                                        status="cancelled", user_cancelled=True)
        return {"dispatchId": dispatch_id, "runState": state}

    def _ensure_dispatch_worker(self, account_id: str, instance_id: str) -> None:
        if (self.gateway is None and not self.host_routes) or self._dispatch_stop.is_set():
            return
        key = (account_id, instance_id)
        with self._dispatch_workers_lock:
            existing = self._dispatch_workers.get(key)
            if existing is not None and existing.is_alive():
                return
            worker = threading.Thread(
                target=self._dispatch_worker,
                args=key,
                name=f"workspace-dispatch-{account_id[:8]}-{instance_id}",
                daemon=True,
            )
            self._dispatch_workers[key] = worker
            worker.start()

    def _dispatch_worker(self, account_id: str, instance_id: str) -> None:
        key = (account_id, instance_id)
        current = threading.current_thread()
        try:
            while not self._dispatch_stop.is_set():
                dispatch = self.store.claim_next_host_dispatch(
                    account_id=account_id,
                    claim_owner=self._dispatch_instance_id,
                    instance_id=instance_id,
                )
                if dispatch is None:
                    with self._dispatch_workers_lock:
                        if not self.store.host_dispatch_work_pending(account_id, instance_id):
                            self._dispatch_workers.pop(key, None)
                            return
                    self._dispatch_stop.wait(0.2)
                    continue
                try:
                    self._process_host_dispatch(dispatch)
                except Exception as exc:
                    if (isinstance(exc, WorkspaceConflictError) and str(exc) == "HOST_DISPATCH_CLAIM_LOST"
                            and dispatch["instance_id"] == LEGACY_INSTANCE_ID
                            and dispatch["idempotency_key"].startswith("shared:")
                            and self.store.get_host_dispatch(dispatch["dispatch_id"])["state"] == "stopped"):
                        # An explicit stop terminated the dispatch while the
                        # worker was still waiting for the Gateway stream.
                        continue
                    _LOG.exception(
                        "Workspace durable dispatch failed dispatch_id=%s "
                        "error=%s",
                        dispatch["dispatch_id"],
                        exc.__class__.__name__,
                    )
                    self._finish_dispatch_internal_error(dispatch, exc)
        finally:
            with self._dispatch_workers_lock:
                if self._dispatch_workers.get(key) is current:
                    self._dispatch_workers.pop(key, None)

    def _dispatch_account(self, dispatch: dict) -> dict:
        account = self.store.get_account(dispatch["account_id"])
        return {**account, "endpoint_id": dispatch["origin_endpoint_id"]}

    def _bound_client(self, binding: dict):
        client = self.host_routes.get(binding["route_ref"])
        if not client:
            raise GatewayRequestError("HOST_NOT_CONFIGURED", "原宿主实例尚未配置连接。")
        from agentbridge.workspace.nanobot_gateway import NanoBotGatewayClient, WorkspacePiGatewayClient
        if isinstance(client, NanoBotGatewayClient) and (
                client.host_type != binding["host_type"] or client.instance_id != binding["instance_id"]):
            raise GatewayRequestError("HOST_BINDING_UNAVAILABLE", "宿主连接与原实例绑定不符。")
        if isinstance(client, WorkspacePiGatewayClient):
            with self.store._connect() as db:
                reviewed = db.execute(
                    """SELECT h.adapter_version FROM workspace_host_instances h
                       JOIN workspace_host_bindings b ON b.instance_id=h.instance_id
                       JOIN workspace_accounts a ON a.account_id=b.account_id
                       WHERE h.instance_id=:instance_id AND h.host_type='pi' AND h.route_ref=:route_ref
                       AND h.state IN ('enabled','draining') AND a.state='active' AND a.user_subject=:user_subject
                       AND b.endpoint_id=:endpoint_id AND b.endpoint_key=:endpoint_key
                       AND b.session_key=:session_key AND b.credential_ref=:credential_ref""", binding,
                ).fetchone()
            if not reviewed:
                raise GatewayRequestError("HOST_BINDING_UNAVAILABLE", "原 Pi 实例的登记已失效。")
            return client.for_binding(binding, reviewed["adapter_version"])
        return client

    def _run_evidence(self, dispatch: dict, run_ref: str) -> dict:
        try:
            binding = self.store.dispatch_binding(dispatch)
        except PermissionError as exc:
            raise GatewayRequestError("HOST_BINDING_UNAVAILABLE", "原实例的绑定已失效。") from exc
        if binding["instance_id"] != LEGACY_INSTANCE_ID:
            return self._bound_client(binding).dispatch_evidence(dispatch, binding, run_ref)
        return self._gateway().run_history_evidence(session_key=dispatch["conversation_ref"],
                                                    run_ref=run_ref, timeout_seconds=8)

    def _handle_shared_progress_item(
        self,
        dispatch: dict,
        account: dict,
        run_id: str,
        *,
        accepted: bool,
        item: dict,
    ) -> bool:
        """Sanitize and record a shared-turn progress event; return True if terminal."""
        if accepted and dispatch["instance_id"] == LEGACY_INSTANCE_ID:
            from agentbridge.core.conversation_turns import gateway_result
            final = gateway_result(self.store, dispatch, run_id, service=self.service, ended=False)
            if final:
                self._finish_accepted_dispatch(dispatch, account, final)
                return True
        phase_labels = {
            "queued": "已受理，等待宿主处理",
            "waiting_host": "正在等待宿主就绪",
            "dispatching": "正在交给宿主处理",
            "reconciling_acceptance": "正在确认受理状态",
            "thinking": "正在核验与思考",
            "tool": "正在执行受控读取",
            "reading": "正在读取授权材料",
            "generating": "正在生成回复",
        }
        raw_phase = item.get("phase") if isinstance(item.get("phase"), str) else ""
        raw_kind = item.get("kind") if isinstance(item.get("kind"), str) else ""
        safe_kind = raw_kind if raw_kind in {"tool", "phase", "status", "thinking"} else "status"
        safe_phase = raw_phase if raw_phase in phase_labels else ("tool" if safe_kind == "tool" else "thinking")
        if safe_kind == "tool":
            self.performance.record(dispatch, "workspace.host.first_tool")
        self.store.append_host_dispatch_stream_event(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
            event_name="host_progress",
            payload={
                "type": "progress",
                "kind": safe_kind,
                "phase": safe_phase,
                "label": phase_labels[safe_phase],
            },
            had_tool_activity=(safe_kind == "tool"),
        )
        return False

    def _handle_legacy_shared_item(
        self,
        dispatch: dict,
        account: dict,
        run_id: str,
        *,
        item_type: str | None,
        aborted: bool = False,
    ) -> bool:
        """Check Central authority for an OpenClaw shared turn; return True if terminal."""
        from agentbridge.core.conversation_turns import gateway_result
        final = gateway_result(self.store, dispatch, run_id, service=self.service, ended=item_type == "chat")
        if final and final["state"] == "error" and item_type == "chat" and aborted:
            final["state"] = "aborted"
        if final:
            self._finish_accepted_dispatch(dispatch, account, final)
            return True
        return False

    def _handle_shared_delta_item(
        self,
        dispatch: dict,
        run_id: str,
        *,
        accepted: bool,
        item: dict,
        suppressed: bool,
        first_text_recorded: bool,
    ) -> tuple[bool, bool]:
        """Publish an ephemeral in-memory provisional delta or revoke on failure/sensitive content."""
        raw_delta = item.get("text")
        if (
            not accepted
            or suppressed
            or not isinstance(raw_delta, str)
            or not raw_delta.strip()
        ):
            return suppressed, first_text_recorded
        from agentbridge.core.chat_mirror import public_mirror_text
        from agentbridge.core.conversation_turns import record_first_token, shared_streamable

        if shared_streamable(self.store, dispatch, run=run_id, service=self.service):
            safe_delta = public_mirror_text(raw_delta, maximum=40000)
            if safe_delta:
                self._ephemeral_deltas.publish(
                    dispatch["dispatch_id"],
                    db_path=self.store.db_path,
                    user_subject=dispatch["user_subject"],
                    run_id=run_id,
                    text=safe_delta,
                )
                if not first_text_recorded:
                    first_text_recorded = True
                    self.performance.record(dispatch, "workspace.host.first_text")
                    record_first_token(
                        self.store,
                        dispatch,
                        run_id,
                        time.time(),
                        source="workspace_delta",
                    )
                return suppressed, first_text_recorded
        self._ephemeral_deltas.revoke(
            dispatch["dispatch_id"],
            db_path=self.store.db_path,
            user_subject=dispatch["user_subject"],
            run_id=run_id,
        )
        return True, first_text_recorded

    def _process_host_dispatch(self, dispatch: dict) -> None:
        self.performance.record(dispatch, "workspace.dispatch.claimed")
        if dispatch["state"] == "accepted":
            self._observe_accepted_dispatch(dispatch)
            return
        if self.store.host_dispatch_deadline_passed(dispatch):
            account = self._dispatch_account(dispatch)
            if dispatch.get("request_sent_at"):
                self._finish_acceptance_unknown(dispatch, account)
            else:
                self._finish_expired_dispatch(dispatch, account)
            return
        if dispatch["state"] == "reconciling_acceptance":
            self._reconcile_host_acceptance(dispatch)
            return

        account = self._dispatch_account(dispatch)
        readiness_started = time.perf_counter()
        try:
            binding = self.store.dispatch_binding(dispatch)
            ready = (self._host_readiness() if binding["instance_id"] == LEGACY_INSTANCE_ID
                     else self._bound_client(binding).readiness())
        except (PermissionError, GatewayRequestError):
            ready = {"available": False, "recoverable": False, "code": "HOST_BINDING_UNAVAILABLE"}
        shared = dispatch["idempotency_key"].startswith("shared:")
        # OpenClaw proves support in the same authenticated workspace.bind
        # response that precedes chat.send. Pi/NanoBot use adapter readiness.
        if (shared and dispatch["instance_id"] != LEGACY_INSTANCE_ID
                and ready["available"] and "shared_text_v1" not in ready.get("capabilities", [])):
            ready = {"available": False, "recoverable": False, "code": "HOST_BINDING_UNAVAILABLE"}
        self.performance.record(dispatch, "workspace.gateway.readiness", started=readiness_started,
                                status="succeeded" if ready["available"] else "failed")
        if not ready["available"]:
            if ready["recoverable"]:
                self._defer_dispatch(dispatch, ready["code"])
            else:
                self._fail_dispatch_before_accept(
                    dispatch,
                    account,
                    code=ready["code"],
                    text="智能体连接配置无效，本次请求未进入业务系统。",
                )
            return

        try:
            message, attachments = self._host_dispatch_payload(dispatch, for_host=True)
            trial = self.store.skill_trial_for_dispatch(dispatch['dispatch_id'], user_subject=dispatch['user_subject'])
        except Exception as exc:
            self._fail_dispatch_before_accept(
                dispatch,
                account,
                code="HOST_DISPATCH_PAYLOAD_UNAVAILABLE",
                text="原消息或附件已不可用，本次请求未进入业务系统。",
            )
            _LOG.warning(
                "Workspace durable payload unavailable dispatch_id=%s error=%s",
                dispatch["dispatch_id"],
                exc.__class__.__name__,
            )
            return

        dispatch = self.store.record_host_dispatch_attempt(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
        )
        accepted = False
        terminal = False
        run_id = ""
        source = None
        shared_delta_suppressed = False
        shared_first_text_recorded = False
        try:
            binding = self.store.dispatch_binding(dispatch)
            if binding["instance_id"] == LEGACY_INSTANCE_ID:
                grant = self.store.issue_gateway_grant(account["account_id"])
                source = self._gateway().send_stream(
                    session_key=grant["session_key"],
                    endpoint_key=grant["endpoint_key"],
                    grant=grant["grant"],
                    binding_grant_provider=lambda: self.store.issue_gateway_grant(
                        account["account_id"]
                    )["grant"],
                    message=message,
                    idempotency_key=dispatch["idempotency_key"],
                    attachments=attachments,
                    timeout_seconds=300,
                    retry_before_accept=False,
                    abort_accepted_on_close=False,
                    **({'require_trial_binding': True} if trial else {}),
                )
            else:
                source = self._bound_client(binding).send_dispatch(dispatch, binding, message, attachments, trial)
            for item in source:
                item_type = item.get("type")
                if item_type == "accepted":
                    run_id = (
                        _safe_text(item.get("runId"), 256)
                        or dispatch["idempotency_key"]
                    )
                    dispatch = self.store.mark_host_dispatch_accepted(
                        dispatch["dispatch_id"],
                        claim_token=dispatch["claim_token"],
                        run_id=run_id,
                        status=_safe_text(item.get("status"), 80)
                        or "started",
                        recovered_from_run_id=_safe_text(item.get("recoveredFromRunId"), 256) or None,
                    )
                    accepted = True
                    self.performance.record(dispatch, "workspace.host.accepted")
                    recovery_attempts = dispatch["retry_count"] + max(
                        dispatch["attempt_count"] - 1,
                        0,
                    )
                    if recovery_attempts:
                        self._record_gateway_recovery(
                            account=account,
                            effective_key=dispatch["idempotency_key"],
                            attempt=recovery_attempts,
                            status="succeeded",
                        )
                    continue
                if shared and item_type == "progress":
                    if self._handle_shared_progress_item(
                        dispatch, account, run_id, accepted=accepted, item=item
                    ):
                        terminal = True
                        return
                    continue
                if shared and accepted and dispatch["instance_id"] == LEGACY_INSTANCE_ID:
                    if self._handle_legacy_shared_item(
                        dispatch, account, run_id, item_type=item_type, aborted=item.get("state") == "aborted"
                    ):
                        terminal = True
                        return
                    continue
                if shared and item_type == "chat" and item.get("state") not in {"final", "error", "aborted"}:
                    shared_delta_suppressed, shared_first_text_recorded = self._handle_shared_delta_item(
                        dispatch,
                        run_id,
                        accepted=accepted,
                        item=item,
                        suppressed=shared_delta_suppressed,
                        first_text_recorded=shared_first_text_recorded,
                    )
                    continue
                if shared and item_type != "chat":
                    continue
                if item_type == "progress":
                    if item.get("kind") == "tool":
                        self.performance.record(dispatch, "workspace.host.first_tool")
                    self.store.append_host_dispatch_stream_event(
                        dispatch["dispatch_id"],
                        claim_token=dispatch["claim_token"],
                        event_name="host_progress",
                        payload=item,
                        had_tool_activity=(item.get("kind") == "tool"),
                    )
                    continue
                if item_type != "chat":
                    continue
                state = item.get("state")
                if item.get("text"):
                    self.performance.record(dispatch, "workspace.host.first_text")
                if state not in {"final", "error", "aborted"}:
                    self.store.append_host_dispatch_stream_event(
                        dispatch["dispatch_id"],
                        claim_token=dispatch["claim_token"],
                        event_name="host_chat_delta",
                        payload=item,
                    )
                    continue
                self._finish_accepted_dispatch(
                    dispatch,
                    account,
                    item,
                )
                terminal = True
                return
            if accepted and not terminal:
                self._observe_accepted_dispatch(dispatch)
                return
            if not accepted:
                self._reconcile_host_acceptance(dispatch)
        except PermissionError:
            if accepted:
                self._finish_result_unknown(dispatch, account)
            else:
                self._finish_acceptance_unknown(dispatch, account)
        except GatewayRequestError as exc:
            _LOG.warning(
                "Workspace durable Gateway failure dispatch_id=%s run_id=%s "
                "code=%s stage=%s accepted=%s",
                dispatch["dispatch_id"],
                run_id,
                exc.code,
                _safe_text(exc.details.get("stage"), 80),
                accepted,
            )
            if accepted:
                self._observe_accepted_dispatch(dispatch)
            elif _is_safe_recoverable_pre_accept_error(exc):
                self._defer_dispatch(dispatch, exc.code)
            elif _may_have_reached_host(exc):
                dispatch = self.store.mark_host_dispatch_reconciling(
                    dispatch["dispatch_id"],
                    claim_token=dispatch["claim_token"],
                    error_code=exc.code,
                )
                self._reconcile_host_acceptance(dispatch)
            else:
                self._fail_dispatch_before_accept(
                    dispatch,
                    account,
                    code=exc.code,
                    text=_workspace_gateway_failure_text(exc),
                )
        finally:
            if shared and terminal:
                self._ephemeral_deltas.clear(dispatch["dispatch_id"])
            close = getattr(source, "close", None)
            if callable(close):
                close()

    def _host_readiness(self) -> dict:
        now = time.monotonic()
        with self._readiness_lock:
            if self._readiness_cache and now - self._readiness_cache[0] <= 2:
                return dict(self._readiness_cache[1])
        try:
            self._gateway().call("system.info", {}, timeout_seconds=5)
            result = {"available": True, "recoverable": False, "code": None}
        except GatewayRequestError as exc:
            result = {
                "available": False,
                "recoverable": exc.code in _HOST_TRANSPORT_ERROR_CODES,
                "code": exc.code,
            }
        with self._readiness_lock:
            self._readiness_cache = (time.monotonic(), dict(result))
        return result

    def _host_dispatch_payload(
        self,
        dispatch: dict,
        *, for_host: bool = False,
    ) -> tuple[str, list[dict]]:
        if dispatch["idempotency_key"].startswith("shared:"):
            from agentbridge.core.conversation_turns import web_text
            prompt = web_text(self.store, dispatch, service=self.service)
            if not prompt:
                raise PermissionError("共享会话已失效。")
            return prompt, []
        entry = self.service.tasks.get_timeline_message(
            user_subject=dispatch["user_subject"],
            message_key=dispatch["message_key"],
        )
        attachments = []
        for attachment_id in dispatch["attachment_refs"]:
            record = self.service.timeline_attachments.ready_payload(
                attachment_id
            )
            if (
                record["user_subject"] != dispatch["user_subject"]
                or record["message_key"] != dispatch["message_key"]
            ):
                raise PermissionError(
                    "host dispatch attachment belongs to another message"
                )
            attachments.append(
                {
                    "type": "image",
                    "mimeType": record["content_type"],
                    "fileName": record["filename"],
                    "content": base64.b64encode(record["body"]).decode("ascii"),
                }
            )
        text = str(entry["text"])
        choice = normalize_choice(entry["payload"].get("skillChoice"))
        if for_host and choice:
            verify_choice(self.service, dispatch["user_subject"], choice)
            text = host_message(choice, text)
        return text, attachments

    def _defer_dispatch(self, dispatch: dict, error_code: str) -> None:
        retry_count = max(int(dispatch.get("retry_count") or 0), 0)
        delay = _HOST_DISPATCH_RETRY_DELAYS[
            min(retry_count, len(_HOST_DISPATCH_RETRY_DELAYS) - 1)
        ]
        self.store.mark_host_dispatch_waiting(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
            error_code=error_code,
            delay_seconds=delay,
        )

    def _reconcile_host_acceptance(self, dispatch: dict) -> None:
        account = self._dispatch_account(dispatch)
        try:
            evidence = self._run_evidence(dispatch, dispatch["idempotency_key"])
        except AttributeError:
            self._finish_acceptance_unknown(dispatch, account)
            return
        except GatewayRequestError as exc:
            if exc.code in _HOST_TRANSPORT_ERROR_CODES:
                self._defer_acceptance_reconciliation(dispatch, account, exc.code)
            else:
                self._finish_acceptance_unknown(dispatch, account)
            return
        if evidence.get("prompt_observed"):
            run_id = (
                _safe_text(evidence.get("observed_run_id"), 256)
                or dispatch["idempotency_key"]
            )
            dispatch = self.store.mark_host_dispatch_accepted(
                dispatch["dispatch_id"],
                claim_token=dispatch["claim_token"],
                run_id=run_id,
                status="recovered",
            )
            if evidence.get("final_text"):
                self._finish_accepted_dispatch(
                    dispatch,
                    account,
                    {
                        "type": "chat",
                        "runId": run_id,
                        "state": "final",
                        "text": evidence["final_text"],
                        "recovered": True,
                    },
                )
            else:
                self._observe_accepted_dispatch(dispatch)
            return
        self._defer_acceptance_reconciliation(
            dispatch,
            account,
            "HOST_ACCEPTANCE_NOT_OBSERVED",
        )

    def _defer_acceptance_reconciliation(
        self,
        dispatch: dict,
        account: dict,
        error_code: str,
    ) -> None:
        self.store.defer_host_dispatch_reconciliation(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
            error_code=error_code,
            delay_seconds=2,
        )

    def _finish_acceptance_unknown(
        self,
        dispatch: dict,
        account: dict,
    ) -> None:
        text = "无法确认智能体是否已接收，已停止重发，请等待系统核对。"
        self.store.finish_host_dispatch(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
            state="acceptance_unknown",
            error_code="HOST_ACCEPTANCE_UNKNOWN",
            event={
                "type": "chat",
                "runId": dispatch["idempotency_key"],
                "state": "error",
                "text": text,
                "safeToRetry": False,
            },
        )

        self.performance.record(dispatch, "workspace.host.terminal", status="unknown", terminal=True)

    def _observe_accepted_dispatch(self, dispatch: dict) -> None:
        account = self._dispatch_account(dispatch)
        run_id = dispatch["accepted_run_id"] or dispatch["idempotency_key"]
        evidence = None
        if self._dispatch_stop.is_set():
            return
        if dispatch["instance_id"] == LEGACY_INSTANCE_ID and dispatch["idempotency_key"].startswith("shared:"):
            from agentbridge.core.conversation_turns import gateway_result
            final = gateway_result(self.store, dispatch, run_id, service=self.service)
            if final:
                self._finish_accepted_dispatch(dispatch, account, final)
            else:
                self.store.defer_host_dispatch_result(dispatch["dispatch_id"], claim_token=dispatch["claim_token"],
                                                       had_tool_activity=False)
            return
        try:
            evidence = self._run_evidence(dispatch, run_id)
        except PermissionError:
            self._finish_result_unknown(dispatch, account)
            return
        except (AttributeError, GatewayRequestError):
            pass
        if evidence and evidence.get("state") == "stopped":
            self._finish_accepted_dispatch(dispatch, account, {"type": "chat", "runId": run_id, "state": "aborted",
                "text": "已停止生成回复。可在原任务中查看业务状态。", "safeToRetry": False})
            return
        if evidence and evidence.get("state") == "failed":
            self._finish_accepted_dispatch(dispatch, account, {"type": "chat", "runId": run_id, "state": "error"})
            return
        if evidence and evidence.get("final_text") and evidence.get("state") != "unknown":
            self._finish_accepted_dispatch(
                dispatch, account,
                {"type": "chat", "runId": run_id, "state": "final",
                 "text": evidence["final_text"], "recovered": True},
            )
            return
        if not (evidence and evidence.get("state") == "unknown") and not self.store.host_dispatch_result_deadline_passed(dispatch):
            self.store.defer_host_dispatch_result(
                dispatch["dispatch_id"], claim_token=dispatch["claim_token"],
                had_tool_activity=bool(evidence and evidence.get("had_tool_activity")),
            )
            return
        # Saving a sample happens before the host finishes presenting it. Wait
        # for the real final text so history and the Workspace receipt agree.
        # Only use the saved sample after the normal recovery deadline expires.
        trial = self.store.skill_trial_for_dispatch(dispatch['dispatch_id'], user_subject=account['user_subject'],
                                                   account_id=account['account_id'])
        sample = self.service.skill_authoring.workspace_trial_receipt(account['user_subject'], trial) if trial else None
        if sample and sample['status'] == 'reported' and sample['output']:
            self._finish_accepted_dispatch(dispatch, account, {
                'type': 'chat', 'runId': run_id, 'state': 'final', 'text': sample['output'], 'recovered': True})
            return
        self._finish_result_unknown(dispatch, account, evidence)

    def _finish_result_unknown(self, dispatch: dict, account: dict, evidence: dict | None = None) -> None:
        self._ephemeral_deltas.clear(dispatch["dispatch_id"])
        run_id = dispatch["accepted_run_id"] or dispatch["idempotency_key"]
        text = (
            "请求已接收，但在结果恢复时限内未能确认最终结果。"
            "这不代表后台任务失败；请核对任务状态，系统不会自动重发。"
        )
        if evidence and evidence.get("state") == "unknown" and dispatch["agent_host"] == "pi":
            text = "Pi 已接收请求，原运行的最终结果未知。系统已停止重发，请在原任务中核对业务状态。"
        verified = self._verified_trial_event(dispatch, {'state': 'error', 'text': text})
        text = verified['text']
        trial_payload = {'skillTrial': verified['skillTrial']} if verified.get('skillTrial') else {}
        self.store.finish_host_dispatch(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
            state="result_unknown",
            error_code=self._unknown_code(dispatch, evidence),
            event={
                "type": "chat",
                "runId": run_id,
                "state": "error",
                "text": text,
                "safeToRetry": False,
                **trial_payload,
                "hadToolActivity": bool(
                    dispatch.get("had_tool_activity") or (evidence and evidence.get("had_tool_activity"))
                ),
            },
        )
        self.performance.record(dispatch, "workspace.host.terminal", status="unknown", terminal=True)

    def _unknown_code(self, dispatch, evidence):
        # A provider timeout may occur well before the central deadline. Preserve
        # only the category, never the diagnostic payload or a replay permit.
        diagnostic = (evidence or {}).get("diagnostic") or {}
        if (isinstance(diagnostic, dict) and diagnostic.get("failureCategory") == "timeout"
                and diagnostic.get("failureStage") in {"model_prepare", "model_request", "model_sent",
                    "model_headers", "model_first_packet", "model_after_tool", "model_error"}):
            return "HOST_MODEL_TIMEOUT"
        return ("HOST_RUN_RESULT_TIMEOUT" if self.store.host_dispatch_result_deadline_passed(dispatch)
                else "HOST_RUN_RESULT_UNAVAILABLE")

    def _verified_trial_event(self, dispatch: dict, item: dict) -> dict:
        # Even a host-supplied status object must never become a saved receipt.
        item = {key: value for key, value in item.items() if key != 'skillTrial'}
        trial = self.store.skill_trial_for_dispatch(dispatch['dispatch_id'], user_subject=dispatch['user_subject'],
                                                   account_id=dispatch['account_id'])
        if trial:
            sample = self.service.skill_authoring.workspace_trial_receipt(dispatch['user_subject'], trial)
            reported = bool(sample and sample['status'] == 'reported' and sample['output'])
            item['skillTrial'] = {
                'draft_id': trial['draft_id'], 'name': trial['name'],
                'revision': trial['expected_revision'], 'profile': trial['profile'],
                'dispatch_id': trial['dispatch_id'], 'test_id': sample['test_id'] if sample else None,
                'status': 'reported' if reported else 'not_reported',
            }
            # Preserve diagnostic/model text; only this separately verified
            # status can tell the client that the sample was saved.
            item['text'] = (_safe_text(item.get('text'), 200_000) or
                            (sample['output'] if reported else _terminal_chat_failure_text(item)))
            # The host history and Workspace timeline deduplicate by text.
            # Keep the existing text normalization; the verified
            # skillTrial card, not a suffix, communicates whether saving worked.
        return item

    def _finish_accepted_dispatch(
        self,
        dispatch: dict,
        account: dict,
        item: dict,
    ) -> None:
        self._ephemeral_deltas.clear(dispatch["dispatch_id"])
        # Only the central verifier below may issue a durable preview receipt.
        item = {key: value for key, value in item.items() if key != 'agentbridgeWorkLogPreview'}
        item = self._verified_trial_event(dispatch, item)
        trial_payload = {'skillTrial': item['skillTrial']} if item.get('skillTrial') else {}
        state = item.get("state")
        run_id = dispatch["accepted_run_id"] or dispatch["idempotency_key"]
        supplied_run = _safe_text(item.get("runId"), 256)
        if dispatch["accepted_run_id"] and supplied_run and supplied_run != run_id:
            raise GatewayRequestError("GATEWAY_RESPONSE_INVALID", "宿主终态不属于原运行。")
        if dispatch["idempotency_key"].startswith("shared:"):
            from agentbridge.core.conversation_turns import web_text
            text = web_text(self.store, dispatch, service=self.service, run=run_id)
            if state == "final" and text and text == item.get("text"):
                terminal_state = "completed"
            elif state == "aborted" and not text:
                terminal_state = "stopped"
                item = {"type": "chat", "state": "aborted", "safeToRetry": False}
                text = ""
            else:
                terminal_state = "failed"
                item = {"type": "chat", "state": "error"}
                text = ""
        elif state == "final":
            from agentbridge.workspace.skill_delivery import DELIVERY_MARKER, work_log_preview
            original_draft = work_log_preview(self.service, dispatch)
            text = original_draft if original_draft is not None else _safe_text(item.get("text"), WORKSPACE_RESPONSE_MAX_CHARACTERS)
            if original_draft is not None:
                item['agentbridgeWorkLogPreview'] = DELIVERY_MARKER
            if text:
                self._append_workspace_message(
                    account,
                    role="assistant",
                    text=text,
                    message_key=f"workspace:assistant:{run_id}",
                    payload=trial_payload,
                    required=True,
                )
            terminal_state = "completed"
        else:
            text = item['text'] if trial_payload else _terminal_chat_failure_text(item)
            terminal_state = "stopped" if state == "aborted" else "failed"
        self.store.finish_host_dispatch(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
            state=terminal_state,
            error_code="HOST_RUN_FAILED" if terminal_state == "failed" else None,
            event={**item, "runId": run_id, "text": text},
        )
        self.performance.record(dispatch, "workspace.host.terminal",
                                status="succeeded" if terminal_state == "completed" else terminal_state, terminal=True)

    def _fail_dispatch_before_accept(
        self,
        dispatch: dict,
        account: dict,
        *,
        code: str,
        text: str,
    ) -> None:
        self._ephemeral_deltas.clear(dispatch["dispatch_id"])
        self.store.finish_host_dispatch(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
            state="failed_before_accept",
            error_code=code,
            event={
                "type": "chat",
                "runId": dispatch["idempotency_key"],
                "state": "error",
                "text": text,
                "safeToRetry": True,
            },
        )

        self.performance.record(dispatch, "workspace.host.terminal", status="failed", terminal=True)

    def _finish_expired_dispatch(
        self,
        dispatch: dict,
        account: dict,
    ) -> None:
        self._ephemeral_deltas.clear(dispatch["dispatch_id"])
        queued_only = not dispatch["attempt_count"] and not dispatch["retry_count"] and not dispatch["last_error_code"]
        from agentbridge.workspace.workspace_dispatch_terminal import QUEUE_TIMEOUT_TEXT, TEXT
        text = QUEUE_TIMEOUT_TEXT if queued_only else TEXT["expired"]
        self.store.finish_host_dispatch(
            dispatch["dispatch_id"],
            claim_token=dispatch["claim_token"],
            state="expired",
            error_code="HOST_QUEUE_TIMEOUT" if queued_only else "HOST_ACCEPT_TIMEOUT",
            event={
                "type": "chat",
                "runId": dispatch["idempotency_key"],
                "state": "error",
                "text": text,
                "safeToRetry": True,
            },
        )

        self.performance.record(dispatch, "workspace.host.terminal", status="failed", terminal=True)

    def _finish_dispatch_internal_error(
        self,
        dispatch: dict,
        exc: Exception,
    ) -> None:
        try:
            current = self.store.get_host_dispatch(dispatch["dispatch_id"])
            if current["state"] in _HOST_DISPATCH_TERMINAL_STATES:
                return
            if not current.get("claim_token") or current["claim_token"] != dispatch.get("claim_token"):
                return
            if current["state"] == "accepted":
                self.store.defer_host_dispatch_result(
                    current["dispatch_id"], claim_token=current["claim_token"],
                )
                return
            account = self._dispatch_account(current)
            if current.get("request_sent_at"):
                self._finish_acceptance_unknown(current, account)
                return
            self._fail_dispatch_before_accept(
                current,
                account,
                code="HOST_DISPATCH_INTERNAL_ERROR",
                text="智能体请求协调失败，本次请求已安全停止。",
            )
        except Exception:
            _LOG.error(
                "Workspace durable dispatch could not record internal failure "
                "dispatch_id=%s original_error=%s",
                dispatch.get("dispatch_id"),
                exc.__class__.__name__,
            )

    def _stream_host_dispatch(
        self,
        *,
        user_subject: str,
        dispatch_id: str,
    ) -> Iterator[dict[str, Any]]:
        sequence = 0
        ephemeral_seq = 0
        dispatch = self.store.get_host_dispatch(dispatch_id, user_subject=user_subject)
        is_shared = dispatch.get("idempotency_key", "").startswith("shared:")

        def public_event(event):
            payload = {key: value for key, value in event['payload'].items() if key not in {'skillTrial', 'agentbridgeWorkLogPreview'}}
            if payload.get('type') == 'accepted' and dispatch["agent_host"] in {"pi", "nanobot", "openclaw"}:
                payload['canStopGeneration'] = True
            if payload.get('type') == 'chat' and payload.get('state') in {'final', 'error', 'aborted'}:
                if is_shared:
                    if payload.get("state") == "final":
                        from agentbridge.core.conversation_turns import web_text
                        text = web_text(self.store, dispatch, service=self.service, run=payload["runId"])
                        if text:
                            payload["text"] = text
                        else:
                            payload.update(state="error", text="会话已变更，请刷新后查看。")
                else:
                    payload = self._verified_trial_event(dispatch, payload)
            # Idempotent joins and continuations may outlive a default-host change.
            return {**payload, "dispatchId": dispatch_id, "hostType": dispatch["agent_host"],
                    "instanceId": dispatch["instance_id"]}

        while True:
            wake_version = current_version(self.store.db_path, user_subject=user_subject, topic="dispatch")
            events = self.store.list_host_dispatch_events(
                dispatch_id,
                after_sequence=sequence,
                limit=200,
            )
            for event in events:
                sequence = event["sequence"]
                yield public_event(event)
            dispatch = self.store.get_host_dispatch(
                dispatch_id,
                user_subject=user_subject,
            )
            if dispatch["state"] in _HOST_DISPATCH_TERMINAL_STATES:
                while True:
                    terminal_events = self.store.list_host_dispatch_events(
                        dispatch_id,
                        after_sequence=sequence,
                        limit=200,
                    )
                    if not terminal_events:
                        break
                    for event in terminal_events:
                        sequence = event["sequence"]
                        yield public_event(event)
                return
            if is_shared:
                delta = self._ephemeral_deltas.latest(dispatch_id, after_seq=ephemeral_seq)
                if delta is not None:
                    if not delta["reset"]:
                        from agentbridge.core.conversation_turns import gateway_result
                        outcome = gateway_result(self.store, dispatch, delta["run_id"], service=self.service)
                        if outcome is not None:
                            self._ephemeral_deltas.revoke(dispatch_id, db_path=self.store.db_path,
                                user_subject=user_subject, run_id=delta["run_id"])
                            delta = self._ephemeral_deltas.latest(dispatch_id, after_seq=ephemeral_seq)
                            if delta is None:
                                continue
                    ephemeral_seq = delta["seq"]
                    yield {
                        "type": "chat",
                        "runId": delta["run_id"],
                        "state": "delta",
                        "text": "" if delta["reset"] else delta["text"],
                        "provisional": True,
                        **({"provisionalReset": True} if delta["reset"] else {}),
                        "dispatchId": dispatch_id,
                        "hostType": dispatch["agent_host"],
                        "instanceId": dispatch["instance_id"],
                    }
            wait_for_change(
                self.store.db_path,
                user_subject=user_subject,
                topic="dispatch",
                after_version=wake_version,
                timeout=1.0,
            )

    def _record_gateway_recovery(
        self,
        *,
        account: dict,
        effective_key: str,
        attempt: int,
        status: str,
        error_code: str | None = None,
    ) -> None:
        try:
            action, reused = self.service.runtime_governance.start_recovery_action(
                action_type="workspace_host_pre_accept_recovery",
                target_type="workspace_account",
                target_id=str(account["account_id"]),
                actor="agentbridge",
                reason="Agent Host recovered before accepting the Workspace request.",
                idempotency_key=(
                    f"workspace:{account['account_id']}:{effective_key}:"
                    f"gateway-recovery:{max(attempt, 1)}"
                ),
                side_effect_boundary="B0_NO_EFFECT",
                before={"attempt": max(attempt - 1, 0)},
            )
            if reused and action["status"] != "running":
                return
            self.service.runtime_governance.finish_recovery_action(
                action["action_id"],
                status=status,
                after={"attempt": max(attempt, 1)},
                error_code=error_code,
            )
        except Exception as exc:
            _LOG.warning(
                "Workspace Gateway recovery ledger failed: error=%s",
                exc.__class__.__name__,
            )

    def send_chat(
        self,
        account: dict,
        *,
        message: str,
        idempotency_key: str | None = None,
        attachments: list[dict] | None = None,
        skill_trial: dict | None = None,
        skill_choice: dict | None = None,
        instance_id: str | None = None,
        expected_revision: int | None = None,
        conversation: dict | None = None,
        continuation_task_id: str | None = None,
    ) -> WorkspaceChatResult:
        run_id = ""
        status = "completed"
        for item in self.send_chat_stream(
            account,
            message=message,
            idempotency_key=idempotency_key,
            attachments=attachments,
            skill_trial=skill_trial,
            conversation=conversation,
            skill_choice=skill_choice,
            instance_id=instance_id, expected_revision=expected_revision, continuation_task_id=continuation_task_id,
        ):
            if item.get("type") != "accepted":
                continue
            run_id = _safe_text(item.get("runId"), 256)
            status = _safe_text(item.get("status"), 80) or "accepted"
        if not run_id:
            raise GatewayRequestError(
                "GATEWAY_RESPONSE_INVALID",
                "OpenClaw Gateway did not accept the Workspace run.",
            )
        return WorkspaceChatResult(run_id=run_id, status=status)

    def _append_workspace_message(
        self,
        account: dict,
        *,
        role: str,
        text: str,
        message_key: str,
        payload: dict[str, Any] | None = None,
        required: bool = False,
    ) -> None:
        endpoint_id = _safe_text(account.get("endpoint_id"), 128)
        if not endpoint_id:
            if required:
                raise RuntimeError("workspace endpoint is unavailable")
            return
        try:
            append = (self.service.tasks.append_workspace_response
                      if role == "assistant" and message_key.startswith("workspace:assistant:")
                      else self.service.tasks.append_timeline_message)
            append(
                user_subject=account["user_subject"],
                source_endpoint_id=endpoint_id,
                message_key=message_key,
                **({} if append == self.service.tasks.append_workspace_response else {"role": role}),
                text=text,
                payload=payload,
            )
        except (KeyError, RuntimeError, ValueError, sqlite3.Error):
            if required:
                raise
            # Chat remains available if the optional cross-end projection fails.
            return

    def _gateway(self) -> OpenClawGatewayClient:
        if self.gateway is None:
            raise GatewayRequestError(
                "GATEWAY_NOT_CONFIGURED",
                "OpenClaw Gateway is not configured.",
            )
        return self.gateway
