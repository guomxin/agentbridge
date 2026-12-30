"""Workspace application facade composing auth, projections, business actions, and dispatch."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import re
import sqlite3
import threading
import time
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from agentbridge.core.central_service import CentralCapabilityService
from agentbridge.core.session_secrets import SessionSecretError
from agentbridge.core.user_grants import UserGrantConflict
from agentbridge.workspace.business_actions import WorkspaceBusinessActionsMixin
from agentbridge.workspace.dispatch_pipeline import SharedStopNotifications, WorkspaceDispatchMixin
from agentbridge.workspace.ephemeral_deltas import _EphemeralDeltaHub
from agentbridge.workspace.formatting import (
    MAX_CHAT_ATTACHMENTS,
    MAX_CHAT_ATTACHMENT_BYTES,
    MAX_CHAT_ATTACHMENTS_TOTAL_BYTES,
    WorkspaceArtifactError,
    WorkspaceChatResult,
    _BUSINESS_READBACK_REASONS,
    _BUSINESS_READINESS_REASONS,
    _CHAT_IMAGE_TYPES,
    _HOST_DISPATCH_RETRY_DELAYS,
    _HOST_DISPATCH_TERMINAL_STATES,
    _HOST_SAFE_PRE_ACCEPT_STAGES,
    _HOST_TRANSPORT_ERROR_CODES,
    _business_error_evidence,
    _can_present_task_card,
    _is_safe_recoverable_pre_accept_error,
    _may_have_reached_host,
    _message_text,
    _public_account,
    _public_artifact,
    _public_business_execution,
    _public_endpoint,
    _public_event,
    _public_observation_time,
    _public_task,
    _public_timeline_entry,
    _safe_text,
    _terminal_chat_failure_text,
    _timeline_attachments,
    _unconsumed_pending_attempt,
    _validated_chat_attachments,
    _visible_messages,
    _visible_timestamp,
    _workspace_gateway_failure_text,
)
from agentbridge.workspace.gateway import GatewayRequestError, OpenClawGatewayClient
from agentbridge.workspace.host_instances import LEGACY_INSTANCE_ID
from agentbridge.workspace.performance import WorkspacePerformance
from agentbridge.workspace.projections import WorkspaceProjectionsMixin
from agentbridge.workspace.stores import WorkspaceConflictError


_LOG = logging.getLogger(__name__)


class WorkspaceApplication(
    WorkspaceBusinessActionsMixin,
    WorkspaceProjectionsMixin,
    WorkspaceDispatchMixin,
):
    def __init__(
        self,
        *,
        service: CentralCapabilityService,
        gateway: OpenClawGatewayClient | None = None,
        host_routes: dict | None = None,
    ) -> None:
        self.service = service
        self.store = service.workspace
        self.host_routes = dict(host_routes or {})
        self.gateway = gateway
        self.performance = WorkspacePerformance(service.runtime_governance)
        self._client_diag_lock = threading.Lock()
        self._client_diag_counts: dict[tuple[str, str], int] = {}
        self._client_diag_recent: list[dict[str, Any]] = []
        self._client_diag_total = 0
        self._comparison_lock = threading.Lock()
        self._comparing: set[str] = set()
        self._dispatch_instance_id = f"workspace-{uuid4()}"
        self._dispatch_stop = threading.Event()
        self._stop_notifications = SharedStopNotifications()
        self._dispatch_workers_lock = threading.Lock()
        self._dispatch_workers: dict[tuple[str, str], threading.Thread] = {}
        self._preparation_workers: dict[str, threading.Thread] = {}
        self._preparation_queue: dict[str, tuple[dict, dict]] = {}
        self._readiness_lock = threading.Lock()
        self._readiness_cache: tuple[float, dict] | None = None
        self._ephemeral_deltas = _EphemeralDeltaHub()
        # The authenticated MCP handler and Workspace share this process.
        self.store.provisional_deltas = self._ephemeral_deltas
        if gateway is not None or self.host_routes:
            for account_id, instance_id in self.store.recover_host_dispatches():
                self._ensure_dispatch_worker(account_id, instance_id)

    def observability_diagnostics(self) -> dict[str, Any]:
        return {
            "lock_drops": self.performance.diagnostics(),
            "client_diagnostics": self.client_diagnostics_summary(),
        }

    def client_diagnostics_summary(self) -> dict[str, Any]:
        with self._client_diag_lock:
            by_event: dict[str, dict[str, int]] = {}
            for (event_name, reason), count in sorted(self._client_diag_counts.items()):
                by_event.setdefault(event_name, {})[reason] = count
            return {
                "total": self._client_diag_total,
                "by_event": by_event,
                "recent": list(self._client_diag_recent[-20:]),
            }

    def record_client_diagnostic(self, account: dict, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("无效的诊断数据。")
        allowed_keys = {"event", "reason", "durationMs", "requestId", "host"}
        if set(payload) - allowed_keys:
            raise ValueError("诊断数据包含未允许的字段。")
        allowed_events = {
            "send_blocked",
            "present_ack_timeout",
            "stream_incomplete",
            "head_sync_lag",
            "receipt_disposed",
        }
        event_name = payload.get("event")
        reason = payload.get("reason")
        if event_name not in allowed_events:
            raise ValueError("不支持的诊断事件。")
        if not isinstance(reason, str) or not re.fullmatch(r"[a-z0-9_:-]{1,64}", reason):
            raise ValueError("无效的诊断原因。")
        host = payload.get("host", "")
        if not isinstance(host, str) or host not in {"", "openclaw", "nanobot", "pi"}:
            raise ValueError("无效的宿主标识。")
        duration_ms = payload.get("durationMs")
        if duration_ms is not None and (
            type(duration_ms) is not int or not 0 <= duration_ms <= 600000
        ):
            raise ValueError("无效的耗时数值。")
        request_id = payload.get("requestId")
        if request_id is not None and (
            not isinstance(request_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_:-]{8,128}", request_id)
        ):
            raise ValueError("无效的请求标识。")
        entry: dict[str, Any] = {
            "observedAt": datetime.now(timezone.utc).isoformat(),
            "event": event_name,
            "reason": reason,
            "host": host or None,
        }
        if duration_ms is not None:
            entry["durationMs"] = duration_ms
        if request_id is not None:
            entry["requestId"] = request_id
        with self._client_diag_lock:
            self._client_diag_total += 1
            key = (event_name, reason)
            self._client_diag_counts[key] = self._client_diag_counts.get(key, 0) + 1
            self._client_diag_recent.append(entry)
            if len(self._client_diag_recent) > 256:
                del self._client_diag_recent[:-256]
        if event_name in {"present_ack_timeout", "stream_incomplete", "receipt_disposed"}:
            try:
                self.service.runtime_governance.record_signal(
                    signal_type=f"client.{event_name}",
                    source="workspace.client_diagnostics",
                    status="warning",
                    user_subject=account.get("user_subject"),
                    host_type=host or None,
                    value={"reason": reason, **({"durationMs": duration_ms} if duration_ms is not None else {})},
                )
            except Exception:
                pass
        return {"recorded": True}

    @property
    def hosts(self):
        return self.store.hosts

    def start_workbench(self):
        if self.gateway is not None or self.host_routes:
            self.service.skill_authoring.workbench.start(
                self._skill_completion, self._capture_skill_method, bound_completion=self._bound_skill_completion)

    def _skill_completion(self, system: str, prompt: str) -> dict:
        return self._gateway().call('agentbridge.skills.complete', {'system': system, 'prompt': prompt}, timeout_seconds=100)

    def _bound_skill_completion(self, owner, recorded, system, prompt):
        from agentbridge.workspace.skill_model_route import checked_binding
        from agentbridge.core.skill_job_origin import public_model_origin
        binding = checked_binding(self.store, owner, recorded)
        telegram_origin = recorded.get("telegram_origin") if recorded else None
        if telegram_origin:
            host = telegram_origin.get("host", "pi")
            self.service.require_host_registration(
                user_subject=owner, agent_host=host, host_instance_id=telegram_origin["instance"],
                host_version=telegram_origin["version"], minimum_level="L3" if host in {"nanobot", "pi"} else "L1",
            )
        result = (self._skill_completion(system, prompt) if binding is None or binding["instance_id"] == LEGACY_INSTANCE_ID
                  else self._bound_client(binding).skill_completion(binding, system, prompt))
        if telegram_origin:
            checked_binding(self.store, owner, recorded)
        return {**result, "model_origin": public_model_origin(recorded)} if recorded else result

    def skill_authoring_catalog(self):
        from agentbridge.core.skill_catalog import authoring_catalog
        return authoring_catalog(self.service)

    def _capture_skill_method(self, capture):
        from agentbridge.core import skill_turn_sources

        owner, did = capture["owner_subject"], capture["dispatch_id"]
        workbench = self.service.skill_authoring.workbench
        try:
            dispatch = self.store.get_host_dispatch(did, user_subject=owner)
            if self.store.skill_trial_for_dispatch(did, user_subject=owner):
                return "skipped"
            account = self.store.get_account(dispatch["account_id"])
            if account["user_subject"] != owner:
                return "skipped"
            automatic = re.compile(r'(创建|做个|发布|审批|评测|试用|沉淀).{0,10}(助手|skill|草稿)|草稿', re.I)
            if dispatch["idempotency_key"].startswith("shared:"):
                # A pre-upgrade capture is not a new opt-in interaction.
                if capture.get("assistant_text"):
                    return "skipped"
                with self.store._connect() as db:
                    db.execute("BEGIN")
                    if not workbench._auto_allowed(db, owner, "workspace:" + account["account_id"]):
                        return "skipped"
                    turn = db.execute("""SELECT id, conversation, epoch FROM conversation_turns
                        WHERE dispatch=? AND subject=? AND state='answered'""", (did, owner)).fetchone()
                    if not turn:
                        return "skipped"
                    ref, rows = skill_turn_sources.reference(db, self.service, owner, turn["conversation"],
                        turn["epoch"], dispatch["instance_id"], [turn["id"]])
                if automatic.search(rows[0]["question"]):
                    return "skipped"
                workbench.generate_shared(owner, conversation=ref, request_key="workspace:" + did, dispatch=dispatch)
            else:
                material, attachments = self._host_dispatch_payload(dispatch)
                if attachments or automatic.search(material):
                    return "skipped"
                workbench.generate_from_dispatch(owner,
                    material=('用户：' + material + '\n助手：' + capture['assistant_text'])[:16000],
                    account_id=dispatch['account_id'], dispatch_id=did)
            return "processed"
        except (PermissionError, KeyError):
            return "skipped"
        except (ValueError, UserGrantConflict):
            return "failed"

    def start_enrollment(self) -> dict:
        return self.store.start_link()

    def enrollment_status(self, enrollment_token: str) -> dict | None:
        return self.store.link_status(enrollment_token)

    def complete_enrollment(
        self,
        *,
        enrollment_token: str,
        username: str,
        password: str,
    ) -> dict:
        account = self.store.create_account(
            enrollment_token=enrollment_token,
            username=username,
            password=password,
        )
        # Native-only assignments can activate with the OpenClaw runtime absent.
        if any(item["instance_id"] == LEGACY_INSTANCE_ID
               for item in self.hosts.choices(account["account_id"])["items"]):
            account = self.service.register_workspace_endpoint(account_id=account["account_id"])["account"]
        self._bind_enrolled_hosts(account)
        session = self.store.create_session(account["account_id"])
        return {
            "account": _public_account(account),
            "session": session,
        }

    def _bind_enrolled_hosts(self, account: dict) -> None:
        if not self.host_routes:
            return
        from agentbridge.admin.stores import AdminAuditStore
        from agentbridge.workspace.host_provision import WorkspaceHostProvision
        WorkspaceHostProvision(self.service, AdminAuditStore(self.service.db_path),
                               self.gateway).bind_enrolled_account(account)

    def login(self, *, username: str, password: str) -> dict | None:
        account = self.store.authenticate(
            username=username,
            password=password,
        )
        if account is None:
            return None
        if self.host_routes:
            try:
                self._bind_enrolled_hosts(account)
            except (PermissionError, ValueError):
                # Existing accounts retain access when an administrator must repair a new instance.
                _LOG.warning("Workspace enrollment binding needs administrator review")
        account = self.store.record_login(account["account_id"])
        session = self.store.create_session(account["account_id"])
        return {
            "account": _public_account(account),
            "session": session,
        }

    def session(
        self,
        session_token: str | None,
        *,
        csrf_token: str | None = None,
        touch: bool = True,
    ) -> dict | None:
        account = self.store.verify_session(
            session_token,
            csrf_token=csrf_token,
            touch=touch,
        )
        if account is not None and touch and account.get("endpoint_id"):
            try:
                self.service.tasks.touch_endpoint(
                    endpoint_id=account["endpoint_id"],
                    user_subject=account["user_subject"],
                )
            except (KeyError, RuntimeError, ValueError, sqlite3.Error):
                # Session verification remains available during optional
                # Task Hub projection failures.
                pass
        return account

    @staticmethod
    def public_account(account: dict | None) -> dict | None:
        return _public_account(account) if account else None

    def logout(self, session_token: str | None) -> None:
        self.store.revoke_session(session_token)

    def list_endpoints(self, account: dict) -> list[dict]:
        return [
            _public_endpoint(endpoint)
            for endpoint in self.service.tasks.list_endpoints(
                user_subject=account["user_subject"],
                active_only=False,
                limit=100,
            )
        ]

    def telegram_hosts(self, account: dict) -> dict:
        from agentbridge.workspace.nanobot_gateway import pi_telegram_sender, route_specs_for
        if not self.host_routes:
            return {}
        result = {}
        for item in self.hosts.choices(account["account_id"])["items"]:
            if not item["selectable"] or item["host_type"] not in {"nanobot", "pi"}:
                continue
            with self.store._connect() as db:
                db.execute("BEGIN")
                host = self.hosts.resolve(db, account["account_id"], instance_id=item["instance_id"], existing=True)
            spec = route_specs_for(host["host_type"]).get(host["route_ref"]) or {}
            public = spec.get("telegram")
            if (spec.get("instanceId") != item["instance_id"] or host["route_ref"] not in self.host_routes
                    or not isinstance(public, dict)):
                continue
            if host["host_type"] == "pi" and (not pi_telegram_sender(spec, account["user_subject"])
                    or (spec.get("subjects") or {}).get(account["user_subject"]) != host["credential_ref"]):
                continue
            username = public.get("username")
            bot_id = str(public.get("botId", ""))
            if isinstance(username, str) and re.fullmatch(r"[A-Za-z0-9_]{5,32}", username) and re.fullmatch(r"[1-9][0-9]{1,19}", bot_id):
                result[item["instance_id"]] = {"display_name": item["display_name"], "username": username, "bot_id": bot_id}
        return result

    def telegram_links(self, account: dict) -> list[dict]:
        items = []
        hosts = self.telegram_hosts(account)
        if hosts:
            from agentbridge.workspace.telegram_pilot_links import TelegramPilotLinks
            links = TelegramPilotLinks(self.service)
            for instance_id, bot in hosts.items():
                items.append({"instance_id": instance_id, "display_name": bot["display_name"], "username": bot["username"],
                              **links.status(account["account_id"], instance_id, bot["bot_id"])})
        return items

    def telegram_link_action(self, account: dict, action: str, body: dict) -> dict:
        from agentbridge.workspace.telegram_pilot_links import TelegramPilotLinks
        fields = {"instance_id", "challenge_id", "confirmation_code"} if action == "confirm" else {"instance_id"}
        if set(body) != fields or not isinstance(body["instance_id"], str):
            raise ValueError("Telegram 绑定请求字段无效。")
        instance_id = body["instance_id"]
        bot = self.telegram_hosts(account).get(instance_id)
        if not bot:
            raise PermissionError("该实例未开放 Telegram。")
        links = TelegramPilotLinks(self.service)
        identity = (account["account_id"], instance_id, bot["bot_id"])
        if action == "confirm":
            return links.confirm(*identity, body["challenge_id"], body["confirmation_code"])
        if action in {"begin", "migrate"}:
            return links.begin(*identity, migrate=action == "migrate")
        if action == "revoke":
            return links.revoke(*identity)
        raise ValueError("未知的 Telegram 绑定操作。")

    def credential_health(self, account: dict) -> dict:
        from agentbridge.workspace.credential_health import credential_health
        try:
            host = self.store.view_host(account)
        except PermissionError:
            return {"state": "unknown", "blocked": False}
        return credential_health(self.service, account["user_subject"], host_type=host["host_type"],
                                 instance_id=None if host["instance_id"] == LEGACY_INSTANCE_ID else host["instance_id"])

    def gateway_status(self, account: dict | None = None) -> dict:
        if account is not None:
            try:
                binding = self.store.view_host(account)
            except PermissionError:
                return {"available": False, "code": "HOST_SELECTION_UNAVAILABLE"}
            if binding["instance_id"] != LEGACY_INSTANCE_ID:
                try:
                    status = self._bound_client(binding).readiness()
                except GatewayRequestError as exc:
                    status = {"available": False, "code": exc.code}
                return {**status, "instanceId": binding["instance_id"]}
        if self.gateway is None:
            return {
                "available": False,
                "code": "GATEWAY_NOT_CONFIGURED",
            }
        try:
            result = self.gateway.call(
                "system.info",
                {},
                timeout_seconds=8,
            )
        except GatewayRequestError as exc:
            return {
                "available": False,
                "code": exc.code,
            }
        return {
            "available": True,
            "version": _safe_text(
                result.get("version") if isinstance(result, dict) else None,
                80,
            ),
        }

    def close(self) -> None:
        self.service.skill_authoring.workbench.close()
        self._dispatch_stop.set()
        self._stop_notifications.close()
        with self._dispatch_workers_lock:
            self._preparation_queue.clear()
            workers = [*self._dispatch_workers.values(), *self._preparation_workers.values()]
        for worker in workers:
            worker.join(timeout=2)
        from agentbridge.core.sqlite_pool import close_pooled_connections

        db_path = getattr(self.service, "db_path", None)
        if db_path is not None:
            close_pooled_connections(db_path)
