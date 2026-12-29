"""Pure data models, constants, and public projection/formatting helpers for Workspace."""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
import sqlite3
from typing import Any

from agentbridge.core import conversation_media_xlsx as xlsx
from agentbridge.core.task_plans import task_plan_response
from agentbridge.core.task_projections import workspace_batch_projection
from agentbridge.core.task_state_rules import ACTIVE_TASK_STATUSES
from agentbridge.core.tasks import WORKSPACE_RESPONSE_MAX_CHARACTERS
from agentbridge.core.timeline_attachments import public_attachment
from agentbridge.workspace.gateway import GatewayRequestError


MAX_CHAT_ATTACHMENTS = 4
MAX_CHAT_ATTACHMENT_BYTES = 6 * 1024 * 1024
MAX_CHAT_ATTACHMENTS_TOTAL_BYTES = 12 * 1024 * 1024
_CHAT_IMAGE_TYPES = {
    "image/jpeg": (b"\xff\xd8\xff", ".jpg"),
    "image/png": (b"\x89PNG\r\n\x1a\n", ".png"),
    "image/webp": (b"RIFF", ".webp"),
}
_HOST_DISPATCH_RETRY_DELAYS = (1.0, 2.0, 3.0, 5.0, 8.0, 10.0)
_HOST_TRANSPORT_ERROR_CODES = {
    "GATEWAY_CONNECTION_CLOSED",
    "GATEWAY_CONNECTION_FAILED",
    "GATEWAY_PROCESS_FAILED",
    "GATEWAY_TIMEOUT",
}
_HOST_SAFE_PRE_ACCEPT_STAGES = {"connect", "preflight_abort", "bind"}
_HOST_DISPATCH_TERMINAL_STATES = {
    "completed",
    "failed",
    "expired",
    "failed_before_accept",
    "acceptance_unknown",
    "result_unknown",
    "stopped",
    "canceled",
}


class WorkspaceArtifactError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class WorkspaceChatResult:
    run_id: str | None
    status: str


def _is_safe_recoverable_pre_accept_error(
    error: GatewayRequestError,
) -> bool:
    if error.code not in _HOST_TRANSPORT_ERROR_CODES:
        return False
    stage = _safe_text(error.details.get("stage"), 80)
    if stage:
        return stage in _HOST_SAFE_PRE_ACCEPT_STAGES
    return error.code in {"GATEWAY_CONNECTION_FAILED", "GATEWAY_PROCESS_FAILED"}

def _may_have_reached_host(error: GatewayRequestError) -> bool:
    stage = _safe_text(error.details.get("stage"), 80)
    if stage in _HOST_SAFE_PRE_ACCEPT_STAGES:
        return False
    if error.code == "PI_ADAPTER_VERSION_MISMATCH":
        return stage == "request"
    return error.code in {
        "GATEWAY_CONNECTION_CLOSED",
        "GATEWAY_RESPONSE_INVALID",
        "GATEWAY_TIMEOUT",
    }

def _validated_chat_attachments(values: list[dict] | None, *, shared=False, sheet=False, webp=False, text=None) -> list[dict]:
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > MAX_CHAT_ATTACHMENTS:
        raise ValueError("chat attachments must contain at most 4 images")
    from agentbridge.core import conversation_media as _media
    allow_text = webp if text is None else bool(text)
    normalized = []
    total_bytes = 0
    for index, value in enumerate(values):
        if not isinstance(value, dict):
            raise ValueError("chat attachment is invalid")
        mime_type = str(value.get("mimeType") or "").strip().lower()
        signature = _CHAT_IMAGE_TYPES.get(mime_type)
        is_text_doc = bool(shared and allow_text and mime_type in _media.TEXT_TYPES)
        if shared and mime_type=="application/pdf":
            signature=(b"%PDF-",".pdf")
        if shared and sheet and mime_type == xlsx.MIME:
            if (any(prior["mimeType"] == xlsx.MIME for prior in normalized) or not isinstance(value.get("fileName"), str)
                    or not value["fileName"].lower().endswith(".xlsx") or len(value["fileName"]) > 120
                    or "/" in value["fileName"] or "\\" in value["fileName"]
                    or not isinstance(value.get("content"), str)
                    or len(value["content"]) > 4 * ((xlsx.MAX_BYTES + 2) // 3)):
                raise ValueError("每次可上传一份不超过 256 KiB 的 .xlsx 文件。")
            signature = (xlsx.SIGNATURE, ".xlsx")
        elif is_text_doc:
            signature = (b"", sorted(_media.TEXT_TYPES[mime_type])[0])
        elif shared and mime_type not in {"image/png","image/jpeg","application/pdf"} and not (
                webp and mime_type == "image/webp"):
            raise ValueError("共享附件只支持 PNG、JPEG 或 PDF。")
        if signature is None:
            raise ValueError("chat attachment type is unsupported")
        content = str(value.get("content") or "").strip()
        if not content or content.startswith("data:"):
            raise ValueError("chat attachment content is invalid")
        try:
            body = base64.b64decode(content, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("chat attachment content is invalid") from exc
        if not body or len(body) > (xlsx.MAX_BYTES if mime_type == xlsx.MIME else MAX_CHAT_ATTACHMENT_BYTES):
            raise ValueError("chat attachment exceeds the per-image size limit")
        if is_text_doc:
            if (b"\x00" in body or body.startswith((b"%PDF-", b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"PK\x03\x04"))
                    or (body.startswith(b"RIFF") and len(body) >= 12 and body[8:12] == b"WEBP")):
                raise ValueError("chat attachment content does not match its document type")
            try:
                decoded_text = body.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("chat attachment content must be valid UTF-8 text") from exc
            if not decoded_text.strip():
                raise ValueError("chat attachment content is empty")
        else:
            if mime_type == "image/webp":
                magic_matches = (
                    body.startswith(signature[0])
                    and len(body) >= 12
                    and body[8:12] == b"WEBP"
                )
            else:
                magic_matches = body.startswith(signature[0])
            if not magic_matches:
                raise ValueError("chat attachment content does not match its image type")
        total_bytes += len(body)
        if total_bytes > MAX_CHAT_ATTACHMENTS_TOTAL_BYTES:
            raise ValueError("chat attachments exceed the total size limit")
        supplied_name = str(value.get("fileName") or "").replace("\\", "/")
        supplied_name = supplied_name.rsplit("/", 1)[-1].strip()
        if not supplied_name or any(ord(character) < 32 for character in supplied_name):
            supplied_name = f"image-{index + 1}{signature[1]}"
        normalized.append(
            {
                "type": "document" if (mime_type in ("application/pdf", xlsx.MIME) or is_text_doc) else "image",
                "mimeType": mime_type,
                "fileName": supplied_name[:120],
                "content": content,
            }
        )
    return normalized

def _workspace_gateway_failure_text(error: GatewayRequestError) -> str:
    code = str(error.code or "GATEWAY_REQUEST_FAILED")
    details = error.details if isinstance(error.details, dict) else {}
    if code in {"NANOBOT_CAPABILITY_UNAVAILABLE", "PI_CAPABILITY_UNAVAILABLE"}:
        return "此宿主尚未开放该输入能力，请检查实例支持的附件或技能试用范围。"
    if code == "WORKSPACE_RUN_IN_PROGRESS":
        return "\u4e0a\u4e00\u6761\u7f51\u9875\u4efb\u52a1\u4ecd\u5728\u5904\u7406\uff0c\u672c\u6b21\u8bf7\u6c42\u6ca1\u6709\u6392\u961f\u3002"
    if code == "GATEWAY_RUN_TIMEOUT_ABORTED":
        if details.get("hadToolActivity") is True:
            return "\u667a\u80fd\u4f53\u8fd0\u884c\u8d85\u65f6\uff0c\u5df2\u505c\u6b62\u540e\u7eed\u5904\u7406\uff1b\u5982\u6d89\u53ca\u5199\u64cd\u4f5c\uff0c\u8bf7\u5148\u6838\u5bf9\u4e1a\u52a1\u7cfb\u7edf\u7ed3\u679c\u3002"
        return "\u667a\u80fd\u4f53\u8fd0\u884c\u8d85\u65f6\uff0c\u5df2\u5b89\u5168\u4e2d\u6b62\uff1b\u672c\u6b21\u5c1a\u672a\u8c03\u7528\u4e1a\u52a1\u7cfb\u7edf\u3002"
    if code == "GATEWAY_RUN_TIMEOUT_ABORT_UNCONFIRMED":
        return "OpenClaw \u6682\u65f6\u65e0\u54cd\u5e94\uff0c\u672c\u6b21\u8bf7\u6c42\u5df2\u505c\u6b62\u7ee7\u7eed\u6392\u961f\uff1b\u5982\u6d89\u53ca\u5199\u64cd\u4f5c\uff0c\u8bf7\u5148\u6838\u5bf9\u4e1a\u52a1\u7cfb\u7edf\u7ed3\u679c\u3002"
    if code == "GATEWAY_SESSION_NOT_IDLE":
        return "\u4e0a\u4e00\u6761\u667a\u80fd\u4f53\u4efb\u52a1\u672a\u80fd\u53ca\u65f6\u7ed3\u675f\uff0c\u672c\u6b21\u8bf7\u6c42\u672a\u8fdb\u5165\u4e1a\u52a1\u7cfb\u7edf\u3002"
    if code == "GATEWAY_SESSION_STATE_UNAVAILABLE":
        return "\u6682\u65f6\u65e0\u6cd5\u786e\u8ba4\u667a\u80fd\u4f53\u4f1a\u8bdd\u662f\u5426\u7a7a\u95f2\uff0c\u672c\u6b21\u8bf7\u6c42\u672a\u8fdb\u5165\u4e1a\u52a1\u7cfb\u7edf\u3002"
    if code == "GATEWAY_START_STALLED_ABORTED":
        return "\u667a\u80fd\u4f53\u81ea\u52a8\u6062\u590d\u540e\u4ecd\u672a\u80fd\u542f\u52a8\uff0c\u5df2\u5b89\u5168\u4e2d\u6b62\uff1b\u672c\u6b21\u5c1a\u672a\u8c03\u7528\u4e1a\u52a1\u7cfb\u7edf\u3002"
    if code == "GATEWAY_START_STALLED_ABORT_UNCONFIRMED":
        return "\u667a\u80fd\u4f53\u542f\u52a8\u72b6\u6001\u65e0\u6cd5\u786e\u8ba4\uff0c\u5df2\u505c\u6b62\u81ea\u52a8\u6062\u590d\uff1b\u8bf7\u7a0d\u540e\u67e5\u8be2\u4efb\u52a1\u72b6\u6001\u3002"
    if code == "GATEWAY_START_RECOVERY_BLOCKED_TOOL_ACTIVITY":
        return "\u667a\u80fd\u4f53\u542f\u52a8\u5f02\u5e38\uff0c\u4f46\u68c0\u6d4b\u5230\u672c\u8f6e\u5df2\u5c1d\u8bd5\u8c03\u7528\u4e1a\u52a1\u5de5\u5177\uff1b\u5df2\u505c\u6b62\u81ea\u52a8\u91cd\u653e\uff0c\u8bf7\u5148\u6838\u5bf9\u4e1a\u52a1\u7cfb\u7edf\u72b6\u6001\u3002"
    if code == "GATEWAY_START_RECOVERY_EVIDENCE_UNAVAILABLE":
        return "\u667a\u80fd\u4f53\u542f\u52a8\u5f02\u5e38\uff0c\u4e14\u65e0\u6cd5\u786e\u8ba4\u672c\u8f6e\u662f\u5426\u5df2\u8c03\u7528\u4e1a\u52a1\u5de5\u5177\uff1b\u5df2\u505c\u6b62\u81ea\u52a8\u91cd\u653e\u3002"
    if code.startswith("GATEWAY_"):
        if details.get("hadToolActivity") is True:
            return (
                "OpenClaw \u5b9e\u65f6\u8fde\u63a5\u5df2\u4e2d\u65ad\uff1b\u672c\u6b21\u5df2\u8c03\u7528\u4e1a\u52a1\u80fd\u529b\uff0c"
                "\u4f46\u672a\u80fd\u53d6\u5f97\u6700\u7ec8\u7b54\u590d\u3002AgentBridge \u4e0d\u4f1a\u81ea\u52a8\u91cd\u653e\uff1b"
                "\u8bf7\u5237\u65b0\u67e5\u770b\u5df2\u843d\u76d8\u7ed3\u679c\uff0c\u6d89\u53ca\u5199\u64cd\u4f5c\u65f6\u8bf7\u5148\u6838\u5bf9\u4e1a\u52a1\u7cfb\u7edf\u3002"
            )
        return "OpenClaw \u6682\u65f6\u65e0\u54cd\u5e94\uff0c\u672c\u6b21\u8bf7\u6c42\u672a\u7ee7\u7eed\u8fdb\u5165\u4e1a\u52a1\u7cfb\u7edf\u3002"
    return f"\u667a\u80fd\u4f53\u672a\u80fd\u5b8c\u6210\u672c\u6b21\u8bf7\u6c42\uff08\u9519\u8bef\u7801\uff1a{code}\uff09\u3002"

def _terminal_chat_failure_text(item: dict[str, Any]) -> str:
    supplied = _safe_text(item.get("text"), 2_000)
    if supplied:
        return supplied
    if item.get("state") == "aborted":
        if item.get("hadToolActivity") is True:
            return "\u667a\u80fd\u4f53\u8fd0\u884c\u5df2\u505c\u6b62\uff1b\u4efb\u52a1\u5df2\u7ecf\u8c03\u7528\u4e1a\u52a1\u5de5\u5177\uff0c\u8bf7\u5148\u6838\u5bf9\u4e1a\u52a1\u7cfb\u7edf\u72b6\u6001\u3002"
        return "\u667a\u80fd\u4f53\u8fd0\u884c\u5df2\u505c\u6b62\uff0c\u5c1a\u672a\u8c03\u7528\u4e1a\u52a1\u5de5\u5177\uff0c\u53ef\u4ee5\u5b89\u5168\u5730\u91cd\u65b0\u53d1\u9001\u3002"
    return "\u667a\u80fd\u4f53\u672a\u80fd\u5b8c\u6210\u672c\u6b21\u8bf7\u6c42\u3002"

def _public_account(account: dict) -> dict:
    return {
        "accountId": account["account_id"],
        "username": account["username"],
        "state": account["state"],
        "lastLoginAt": account["last_login_at"],
    }

def _can_present_task_card(task: dict, card: dict, plan: dict | None, batch: dict | None) -> bool:
    """Only serial workflows have a single current card. Independent cards may coexist."""
    if task["status"] not in ACTIVE_TASK_STATUSES or card.get("state") != "pending":
        return False
    interaction_id = card["interactionId"]
    if plan:
        return (plan["state"] == "waiting_user" and task["current_interaction_id"] == interaction_id
                and any(step["step_key"] == plan["current_step_key"] and step["state"] == "waiting_user"
                        and step.get("interaction_id") == interaction_id for step in plan["steps"]))
    if batch:
        return (batch["state"] in {"running", "waiting_user"}
                and any(item["ordinal"] == batch["current_ordinal"] and item.get("interaction_id") == interaction_id
                        for item in batch["items"]))
    return True

def _public_task(task: dict) -> dict:
    names = (
        "task_id",
        "agent_host",
        "title",
        "status",
        "summary",
        "current_operation_id",
        "current_interaction_id",
        "version",
        "created_at",
        "updated_at",
        "finished_at",
    )
    result = {name: task.get(name) for name in names}
    summary = dict(task.get("summary") or {})
    recovery = summary.pop("oaPendingRecovery", None)
    if (isinstance(recovery, dict) and isinstance(recovery.get("originTaskId"), str)
            and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", recovery["originTaskId"])):
        summary["oaPendingRecovery"] = {"originalTaskId": recovery["originTaskId"]}
    command = summary.pop("command", None)
    if isinstance(command, dict):
        summary["preparation"] = {"state": command.get("state"),
            "selectedCount": len(command.get("selectedItems") or [])}
        if command.get("kind") in {"oa_pending_query", "oa_pending_prepare"}:
            summary["preparation"]["kind"] = command["kind"]
    result["summary"] = summary
    return result

_BUSINESS_READBACK_REASONS = frozenset({
    "read_budget_exceeded", "done_scan_unproven",
    "still_pending", "pending_response_invalid", "pending_coverage_incomplete",
    "pending_coverage_inconsistent", "done_response_invalid", "done_affair_not_found",
    "done_affair_ambiguous", "done_title_mismatch", "done_detail_affair_mismatch",
    "done_detail_identity_unavailable", "done_identity_mismatch", "frozen_identity_incomplete",
})

_BUSINESS_READINESS_REASONS = frozenset({
    "body_loading", "content_loading", "submit_entry_unavailable", "page_unavailable", "page_loading",
})

def _unconsumed_pending_attempt(operation: dict, confirmation: sqlite3.Row) -> bool:
    """Prove this failed attempt stayed before its exact authorization boundary."""
    from agentbridge.adapters.seeyon_pending_actions import PendingActionContractMismatch
    from agentbridge.core.write_catalog import _TRUSTED_WRITE_DEFINITIONS
    pending_commits = {item["commit_capability"] for item in _TRUSTED_WRITE_DEFINITIONS.values()
                       if item["contract_error"] is PendingActionContractMismatch}
    if (operation.get("status") != "failed" or operation.get("error_code") != "CAPABILITY_EXECUTION_FAILED"
            or operation.get("capability_name") not in pending_commits
            or confirmation["authorization_state"] != "approved"
            or confirmation["commit_operation_id"] is not None or confirmation["consumed_at"] is not None
            or confirmation["authorization_capability"] != operation.get("capability_name")
            or confirmation["authorization_version"] != operation.get("capability_version")):
        return False
    exact_input = json.dumps({"authorization_id": confirmation["authorization_id"]},
                             ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(exact_input.encode()).hexdigest() == operation.get("input_hash")

def _business_error_evidence(operation: dict) -> dict:
    """Read only a bounded trailing object emitted by the controlled executor.

    Historic OA errors combine prose and diagnostic JSON. Neither the prose nor
    arbitrary nested fields are public API; callers separately whitelist values.
    """
    if operation.get("error_code") not in {"RESULT_UNKNOWN", "OA_PENDING_ACTION_NOT_READY"}:
        return {}
    message = operation.get("error_message")
    if not isinstance(message, str) or len(message) > 65_536:
        return {}
    decoder = json.JSONDecoder()
    starts = [match.start() for match in re.finditer(r"\{", message)][:8]
    for start in starts:
        try:
            evidence, end = decoder.raw_decode(message, start)
        except (ValueError, RecursionError):
            continue
        if isinstance(evidence, dict) and not message[end:].strip():
            return evidence
    return {}

def _public_observation_time(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 40 or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:\+00:00|Z)", value):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
    except ValueError:
        return None

def _public_business_execution(operation: dict, task: dict) -> dict | None:
    from agentbridge.core.write_catalog import _TRUSTED_WRITE_DEFINITIONS
    commits = {definition["commit_capability"] for definition in _TRUSTED_WRITE_DEFINITIONS.values()}
    capability = operation.get("capability_name")
    if capability not in commits:
        return None
    status = operation.get("status")
    phase = {"running": "preparing_submission", "created": "preparing_submission",
        "unknown": "outcome_unknown", "succeeded": "verified", "failed": "failed"}.get(status)
    if operation.get("error_code") == "OA_PENDING_ACTION_NOT_READY" and status == "failed":
        phase = "not_submitted"
    if task.get("status") == "outcome_unknown":
        phase = "outcome_unknown"
    elif task.get("status") == "failed" and phase == "verified":
        phase = "failed"
    if phase is None:
        return None
    result = {"schemaVersion": "agentbridge.business-execution.v1", "phase": phase}
    updated_at = _public_observation_time(operation.get("updated_at"))
    if updated_at:
        result["updatedAt"] = updated_at
    evidence = operation.get("result") if status == "succeeded" else _business_error_evidence(operation)
    evidence = evidence if isinstance(evidence, dict) else {}
    execution = evidence.get("execution")
    execution = execution if isinstance(execution, dict) else {}
    readback = execution.get("readback", evidence.get("readback"))
    readback = readback if isinstance(readback, dict) else {}
    readiness = execution.get("readiness")
    readiness = readiness if isinstance(readiness, dict) else {}
    reason = readiness.get("reason") if phase == "not_submitted" else readback.get("reason")
    allowed = _BUSINESS_READINESS_REASONS if phase == "not_submitted" else _BUSINESS_READBACK_REASONS
    if isinstance(reason, str) and reason in allowed:
        result["reason"] = reason
    observed_at = _public_observation_time(readback.get("last_observed_at"))
    if observed_at:
        result["lastObservedAt"] = observed_at
    attempts = readback.get("attempts")
    if isinstance(attempts, int) and not isinstance(attempts, bool) and 0 <= attempts <= 1000:
        result["observationCount"] = attempts
    dispatch = execution.get("dispatch")
    dispatch = dispatch if isinstance(dispatch, dict) else {}
    if dispatch.get("state") in {"scheduled", "invoked", "not_invoked", "observation_unavailable"}:
        result["submissionState"] = dispatch["state"]
    # Querying current pending items is read-only and never changes the original
    # unknown result or proves success merely because the item is absent.
    if capability.startswith("oa.") and task.get("status") == "outcome_unknown":
        result["readOnlyQuery"] = "oa_pending"
    return result

def _public_event(event: dict) -> dict:
    names = (
        "event_id",
        "task_id",
        "event_type",
        "created_at",
    )
    return {name: event.get(name) for name in names}

def _public_artifact(artifact: dict) -> dict:
    state = artifact.get("state")
    return {
        "artifact_id": artifact.get("artifact_id"),
        "task_id": artifact.get("task_id"),
        "artifact_type": artifact.get("artifact_type"),
        "filename": artifact.get("filename"),
        "content_type": artifact.get("content_type"),
        "byte_size": artifact.get("byte_size"),
        "download_url": (
            artifact.get("download_url") if state == "ready" else None
        ),
        "state": state,
        "created_at": artifact.get("created_at"),
        "expires_at": artifact.get("expires_at"),
    }

def _timeline_attachments(entry: dict) -> list[dict]:
    payload = entry.get("payload")
    raw = payload.get("attachments") if isinstance(payload, dict) else None
    return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []

def _public_timeline_entry(
    entry: dict,
    *,
    source: dict | None,
    is_origin: bool,
) -> dict:
    client_type = str((source or {}).get("client_type") or "system")
    display_label = (source or {}).get("label") or {
        "web": "Agent Workspace",
        "webchat": "Agent Workspace",
        "telegram": "Telegram",
        "openclaw-weixin": "微信",
        "system": "AgentBridge",
    }.get(client_type, "已关联客户端")
    dedupe_key = str(entry.get("dedupe_key") or "")
    message_key = (
        dedupe_key.removeprefix("message:")
        if entry.get("entry_type") == "chat_message"
        and dedupe_key.startswith("message:")
        else None
    )
    payload = entry.get("payload") or {}
    event_type = payload.get("eventType") if isinstance(payload, dict) else None
    if entry.get("entry_type") == "task_event" and isinstance(event_type, str) and event_type.startswith("task.oa_recovery."):
        payload = {"eventType": event_type, "taskId": entry.get("task_id")}
    if entry.get("entry_type") == "task_event" and event_type == "task.business.progress":
        from agentbridge.core.business_execution_progress import PENDING_PHASES
        observation = payload.get("payload") or {}
        if not isinstance(observation, dict):
            observation = {}
        payload = {"eventType":event_type, "taskId":entry.get("task_id")}
        if observation.get("phase") in PENDING_PHASES:
            payload["phase"] = observation["phase"]
        for key in ("operationId", "requestId"):
            value = observation.get(key)
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", value):
                payload[key] = value
        observed = _public_observation_time(observation.get("observedAt"))
        if observed:
            payload["observedAt"] = observed
    return {
        "entry_id": entry["entry_id"],
        "sequence": entry["sequence"],
        "entry_type": entry["entry_type"],
        "message_key": message_key,
        "task_id": entry.get("task_id"),
        "role": entry.get("role"),
        "text": entry.get("text"),
        "payload": payload,
        "created_at": entry["created_at"],
        "source": {
            "client_type": client_type,
            "display_label": display_label,
            "is_origin": bool(is_origin),
        },
    }

def _public_endpoint(endpoint: dict) -> dict:
    client_type = str(endpoint.get("client_type") or "unknown")
    display_label = endpoint.get("label") or {
        "web": "Agent Workspace",
        "telegram": "Telegram",
        "openclaw-weixin": "微信",
    }.get(client_type, "已关联客户端")
    return {
        "endpoint_id": endpoint.get("endpoint_id"),
        "client_type": client_type,
        "display_label": display_label,
        "capabilities": list(endpoint.get("capabilities") or []),
        "state": endpoint.get("state"),
        "created_at": endpoint.get("created_at"),
        "updated_at": endpoint.get("updated_at"),
        "last_seen_at": endpoint.get("last_seen_at"),
    }

def _visible_messages(result: Any) -> list[dict]:
    if not isinstance(result, dict):
        return []
    values = result.get("messages")
    if not isinstance(values, list):
        return []
    messages: list[dict] = []
    for value in values[-200:]:
        if not isinstance(value, dict):
            continue
        role = str(value.get("role") or "").strip().lower()
        if role not in {"user", "assistant"}:
            continue
        text = _message_text(value.get("content"))
        if not text:
            continue
        messages.append(
            {
                "id": _safe_text(
                    value.get("id") or value.get("messageId"),
                    256,
                ),
                "role": role,
                "text": text,
                "timestamp": _safe_text(
                    _visible_timestamp(
                        value.get("timestamp")
                        or value.get("createdAt")
                        or value.get("created_at")
                    ),
                    80,
                ),
            }
        )
    return messages

def _visible_timestamp(value: Any) -> str | None:
    text = _safe_text(value, 80)
    if not text:
        return None
    if text.isdigit():
        numeric = int(text)
        if 1_000_000_000 <= numeric < 10_000_000_000:
            seconds = float(numeric)
        elif 1_000_000_000_000 <= numeric < 10_000_000_000_000:
            seconds = numeric / 1_000
        else:
            return text
        try:
            return datetime.fromtimestamp(
                seconds,
                tz=timezone.utc,
            ).isoformat(timespec="milliseconds")
        except (OverflowError, OSError, ValueError):
            return text
    return text

def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content[:WORKSPACE_RESPONSE_MAX_CHARACTERS]
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if item.get("type") in {"text", "input_text", "output_text"}:
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
        if sum(len(part) for part in parts) >= WORKSPACE_RESPONSE_MAX_CHARACTERS:
            break
    return "\n".join(parts)[:WORKSPACE_RESPONSE_MAX_CHARACTERS]

def _safe_text(value: object, maximum: int) -> str | None:
    if not isinstance(value, (str, int, float)):
        return None
    normalized = str(value).strip()
    return normalized[:maximum] if normalized else None
