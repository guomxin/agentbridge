"""Pure task ledger projections without reads, writes, clocks or authorization.

Callers supply already-authorized row snapshots. Explicit source/reference flags
retain the existing public versus internal payload boundaries.
"""
from __future__ import annotations

import json
from collections import Counter
from typing import Any, Mapping

from agentbridge.core.task_plans import json_hash, task_plan_response


def batch_task_summary(
    task: Mapping[str, Any], batch: Mapping[str, Any], current_item: Mapping[str, Any],
) -> dict:
    summary = json.loads(task["summary_json"] or "{}")
    summary["batch"] = {
        "batchId": batch["batch_id"],
        "systemId": batch["system_id"],
        "capability": batch["capability_name"],
        "state": batch["state"],
        "currentOrdinal": int(batch["current_ordinal"]),
        "totalCount": int(batch["total_count"]),
        "succeededCount": int(batch["succeeded_count"]),
        "failedCount": int(batch["failed_count"]),
        "skippedCount": int(batch["skipped_count"]),
        "failurePolicy": batch["failure_policy"],
        "currentItem": {
            "ordinal": int(current_item["ordinal"]),
            "state": current_item["state"],
            "display": json.loads(current_item["display_summary_json"] or "{}"),
        },
    }
    return summary


def stopped_batch_text(state, total, items):
    """Use recorded item states. failed_count includes every kind of stop."""
    if state not in {"failed", "partially_succeeded", "expired", "canceled", "outcome_unknown"}:
        return ""
    items = sorted(items, key=lambda item: item["ordinal"])
    counts = Counter(item["state"] for item in items)
    optional = {"expired": "已过期", "canceled": "已取消", "skipped": "已跳过", "superseded": "已被替换"}
    if (not items or len(items) != total or any(item["ordinal"] != i for i, item in enumerate(items, 1))
            or counts.keys() - {"succeeded", "queued", "failed", "outcome_unknown", *optional}
            or (state == "outcome_unknown") != bool(counts["outcome_unknown"])):
        return "批次已停止，逐项结果待核对"
    parts = [f"已核验成功 {counts['succeeded']} 项"]
    parts.extend(f"{label} {counts[key]} 项" for key, label in optional.items() if counts[key])
    parts.extend([f"失败 {counts['failed']} 项", f"结果未知 {counts['outcome_unknown']} 项",
                  f"未开始 {counts['queued']} 项"])
    return "，".join(parts)


def workspace_batch_projection(batch: Mapping[str, Any] | None) -> dict | None:
    """Business queue view of an owned snapshot; never copy execution inputs.

    Mirrors batch_response's public counters/items, with opaque row identity for
    stable rendering. Only the current item may link to its trusted interaction.
    Display fields are explicitly selected because the ledger's display_summary
    also carries internal capability contracts used by the executor.
    """
    if batch is None:
        return None
    current = int(batch["current_ordinal"])
    outcome = stopped_batch_text(batch["state"], batch["total_count"], batch.get("items") or [])
    return {
        **({"outcomeText": outcome} if outcome else {}),
        "batchId": batch["batch_id"],
        "parentTaskId": batch["parent_task_id"],
        "state": batch["state"],
        "version": int(batch["version"]),
        "currentOrdinal": current,
        "totalCount": int(batch["total_count"]),
        "succeededCount": int(batch["succeeded_count"]),
        "failedCount": int(batch["failed_count"]),
        "skippedCount": int(batch["skipped_count"]),
        "failurePolicy": batch["failure_policy"],
        "items": [
            {
                "itemId": item["item_id"],
                "ordinal": int(item["ordinal"]),
                "state": item["state"],
                "title": str((item.get("display_summary") or {}).get("title") or "OA 待办")[:500],
                "workflowLabel": _batch_workflow_label(item),
                "isCurrent": int(item["ordinal"]) == current,
                "display": {
                    key: value for key in ("title", "sender", "date", "category")
                    if isinstance(value := (item.get("display_summary") or {}).get(key), str)
                },
                "errorCode": item.get("error_code"),
                "interactionId": item.get("interaction_id")
                if int(item["ordinal"]) == current and batch["state"] in {"running", "waiting_user"}
                else None,
            }
            for item in batch.get("items") or []
        ],
    }


def _batch_workflow_label(item):
    from agentbridge.core.actionable_results import _LABELS
    return _LABELS.get((item.get("display_summary") or {}).get("profile"), "OA 待办")


def trusted_batch_projection(batch):
    """A content-free queue list shared by trusted forms, receipts and Telegram."""
    if batch is None:
        return None
    outcome = stopped_batch_text(batch["state"], batch["total_count"], batch.get("items") or [])
    return {"schemaVersion":"agentbridge.batch-view.v1", "batchId":batch["batch_id"],
        **({"outcomeText": outcome} if outcome else {}),
        "state":batch["state"], "version":batch["version"], "currentOrdinal":batch["current_ordinal"],
        "currentIndex":batch["current_ordinal"], "ordinal":batch["current_ordinal"],
        "completedCount":batch["succeeded_count"], "succeededCount":batch["succeeded_count"],
        "failedCount":batch["failed_count"], "skippedCount":batch["skipped_count"], "totalCount":batch["total_count"],
        "items":[{"ordinal":item["ordinal"], "title":str((item.get("display_summary") or {}).get("title") or "OA 待办")[:500],
            "workflowLabel":_batch_workflow_label(item), "state":item["state"], "isCurrent":item["ordinal"] == batch["current_ordinal"]}
            for item in batch.get("items") or []]}

def _endpoint_from_row(row: Mapping[str, Any]) -> dict:
    value = dict(row)
    value["capabilities"] = json.loads(value.pop("capabilities_json"))
    value["route"] = json.loads(value.pop("route_json"))
    return value


def _artifact_delivery_outcome(report):
    """Recover uncertain platform results in both current reports and older persisted summaries."""
    if (not isinstance(report, dict) or "unknownCount" in report
            or report.get("completionMeaning") != "endpoint_delivery_reported"):
        return report
    files = report.get("files") or []
    unknown = sum(isinstance(f, dict) and f.get("state") == "failed" and f.get("errorCode") == "TELEGRAM_DELIVERY_UNKNOWN"
                  for f in files)
    if not unknown:
        return report
    failed = sum(isinstance(f, dict) and f.get("state") == "failed" for f in files) - unknown
    attached = report.get("attachmentSentCount", 0)
    fallback = report.get("fallbackLinkSentCount", 0)
    parts = [f"{len(files)} 份文件已准备", f"{attached} 份已作为附件发送"]
    if fallback:
        parts.append(f"{fallback} 份已改发下载链接")
    if failed:
        parts.append(f"{failed} 份未能送达")
    parts.append(f"{unknown} 份送达结果未确认，不会自动重发")
    return {**report, "unknownCount": unknown, "failedCount": failed,
            "state": "partial" if attached or fallback or failed else "delivery_unknown", "userMessage": "，".join(parts)+"。"}


def _task_from_row(row: Mapping[str, Any]) -> dict:
    value = dict(row)
    value["summary"] = json.loads(value.pop("summary_json"))
    summary = value["summary"]
    if not isinstance(summary, dict):
        return value
    channels = summary.get("artifactDeliveryByChannel")
    if isinstance(channels, dict):
        converted = {k: _artifact_delivery_outcome(v) for k, v in channels.items()}
        if any(converted[k] is not v for k, v in channels.items()):
            summary["artifactDeliveryByChannel"] = converted
            summary["artifactDeliveryAggregate"] = _artifact_delivery_aggregate(converted)
    if "artifactDelivery" in summary:
        summary["artifactDelivery"] = _artifact_delivery_outcome(summary["artifactDelivery"])
    return value


def _batch_from_row(row: Mapping[str, Any]) -> dict:
    value = dict(row)
    value["selection_summary"] = json.loads(
        value.pop("selection_summary_json") or "{}"
    )
    return value


def _batch_item_from_row(
    row: Mapping[str, Any],
    *,
    include_resource_ref: bool,
) -> dict:
    value = dict(row)
    value["display_summary"] = json.loads(
        value.pop("display_summary_json") or "{}"
    )
    value["result_summary"] = json.loads(
        value.pop("result_summary_json") or "{}"
    )
    if not include_resource_ref:
        value.pop("resource_ref", None)
    return value


def _artifact_from_row(
    row: Mapping[str, Any],
    *,
    include_source_ref: bool = False,
) -> dict:
    result = {
        "artifact_id": row["artifact_id"],
        "task_id": row["task_id"],
        "user_subject": row["user_subject"],
        "artifact_type": row["artifact_type"],
        "filename": row["filename"],
        "content_type": row["content_type"],
        "byte_size": int(row["byte_size"]),
        "download_url": row["download_url"],
        "state": row["state"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "expires_at": row["expires_at"],
    }
    if include_source_ref:
        result["source_ref"] = row["source_ref"]
    return result


def _event_from_row(row: Mapping[str, Any]) -> dict:
    value = dict(row)
    value["payload"] = json.loads(value.pop("payload_json"))
    return value


def _outbox_from_row(row: Mapping[str, Any]) -> dict:
    value = dict(row)
    value["payload"] = json.loads(value.pop("payload_json"))
    return value


def _timeline_from_row(row: Mapping[str, Any]) -> dict:
    value = dict(row)
    value["payload"] = json.loads(value.pop("payload_json"))
    return value


def _continuation_from_row(row: Mapping[str, Any]) -> dict:
    value = dict(row)
    value["candidate_task_ids"] = json.loads(
        value.pop("candidate_task_ids_json")
    )
    value["allow_new_operation"] = value["execution_mode"] in {
        "resume",
        "follow_up",
    }
    return value


def _artifact_delivery_aggregate(by_channel: dict[str, dict]) -> dict:
    artifacts: set[str] = set()
    parts: list[str] = []
    delivered_channels = 0
    failed_channels = 0
    unknown_channels = 0
    for channel, report in sorted(by_channel.items()):
        files = report.get("files") if isinstance(report, dict) else []
        for item in (files if isinstance(files, list) else []):
            artifact_id = item.get("artifactId") if isinstance(item, dict) else None
            if artifact_id:
                artifacts.add(str(artifact_id))
        attachment_count = max(0, int(report.get("attachmentSentCount") or 0))
        fallback_count = max(0, int(report.get("fallbackLinkSentCount") or 0))
        failed_count = max(0, int(report.get("failedCount") or 0))
        label = {
            "telegram": "Telegram",
            "openclaw-weixin": "微信",
            "weixin": "微信",
            "wechat": "微信",
            "web": "网页端",
            "webchat": "网页端",
            "agentbridge-workspace": "网页端",
        }.get(str(channel).casefold(), str(channel))
        channel_parts = []
        if attachment_count:
            channel_parts.append(f"{attachment_count} 份附件已送达")
        if fallback_count:
            channel_parts.append(
                f"{fallback_count} 个下载入口可用"
                if label == "网页端"
                else f"{fallback_count} 份已通过下载链接送达"
            )
        if failed_count:
            channel_parts.append(f"{failed_count} 份未送达")
        if report.get("unknownCount"):
            unknown_channels += 1
            channel_parts.append(f"{report['unknownCount']} 份送达结果未确认，不会自动重发")
        if channel_parts:
            parts.append(f"{label}：{'，'.join(channel_parts)}")
        if report.get("state") == "delivered":
            delivered_channels += 1
        elif failed_count or (not report.get("unknownCount") and report.get("state") in {"partial", "failed"}):
            failed_channels += 1
    prepared_count = len(artifacts)
    prefix = f"{prepared_count} 份文件已准备" if prepared_count else "文件已准备"
    return {
        "state": ("delivery_unknown" if unknown_channels and all(r.get("state") == "delivery_unknown" for r in by_channel.values())
                  else "partial" if failed_channels or unknown_channels else "delivered"),
        **({"unknownChannelCount": unknown_channels} if unknown_channels else {}),
        "completionMeaning": "cross_endpoint_delivery_reported",
        "preparedCount": prepared_count,
        "channelCount": len(by_channel),
        "deliveredChannelCount": delivered_channels,
        "failedChannelCount": failed_channels,
        "channels": by_channel,
        "userMessage": f"{prefix}；{'；'.join(parts)}。" if parts else f"{prefix}。",
    }



def build_plan_result_projection(
    *, projection_kind: str, step: dict[str, Any], operation_id: str, result: dict[str, Any],
) -> dict[str, Any]:
    projection: dict[str, Any] = {
        "schemaVersion": "agentbridge.plan-result-projection.v1",
        "visibility": "user_private",
        "kind": projection_kind,
        "stepKey": step["step_key"],
        "operationId": operation_id,
        "resultHash": json_hash(result),
        "sourceSteps": sorted(
            {
                reference["step"]
                for binding in (step.get("bindings") or {}).values()
                for reference in (
                    binding.get("items") or []
                    if binding.get("mode") == "many"
                    else [binding]
                )
            }
        ),
    }
    if projection_kind == "oa_history_report":
        from agentbridge.core.transforms import project_oa_history_report
        projection["result"] = project_oa_history_report(result)
    elif projection_kind == "private_draft":
        projection["result"] = {
            key: result.get(key)
            for key in (
                "draft",
                "empty",
                "source_incomplete",
                "source_count",
                "included_count",
                "excluded_count",
                "excluded_automatic_count",
                "excluded_duplicate_count",
                "source_summaries",
                "coverage",
            )
        }
        for key in ("automatic_basis", "excluded_overflow_count", "excluded_unavailable_count",
                    "excluded_unselected_count"):
            if key in result:
                projection["result"][key] = result[key]
    else:
        projection["result"] = {
            key: result.get(key)
            for key in (
                "items",
                "source_summaries",
                "coverage",
                "source_incomplete",
                "empty",
                "source_count",
                "item_count",
                "duplicate_count",
            )
        }
    return projection


def plan_result_response(plan: dict[str, Any]) -> dict[str, Any]:
    status = {
        "succeeded": "succeeded",
        "failed": "failed",
        "outcome_unknown": "outcome_unknown",
        "canceled": "canceled",
        "waiting_user": "requires_user_action",
    }.get(plan["state"], "running")
    projection = plan.get("result_projection") or {}
    if status == "succeeded" and projection.get("kind") == "oa_history_report":
        return _history_plan_reference_response(plan, projection)
    response = {
        "protocolVersion": "0.1",
        "status": status,
        "plan": task_plan_response(plan),
    }
    if status == "succeeded" and plan.get("result_projection"):
        response["nextAction"] = {
            "type": "report_plan_result",
            "source": "plan.emptyWorkLog.message" if response["plan"].get("emptyWorkLog") else "plan.resultProjection.result",
            "doNotQueryOperations": True,
        }
        projection = plan["result_projection"]
    if plan.get("terminal_reason") == "PLAN_SOURCE_INCOMPLETE":
        response["nextAction"] = {
            "type": "report_plan_failure", "doNotRetryAtomicTools": True,
            "businessWriteOccurred": False,
            "source": "plan.resultProjection.result.source_summaries",
        }
    return response


def _history_plan_reference_response(plan: dict[str, Any], projection: dict[str, Any]) -> dict[str, Any]:
    """Keep the full stored page out of the model's nested plan envelope.

    A replay reads the cached current page, then its next_cursor continues
    delivery. It never starts another query or skips an undelivered first page.
    The Workspace still reads the unchanged complete stored projection.
    """
    report = projection["result"]
    terminal = report["state"] in {"complete", "partial"}
    reference = {key: report[key] for key in
        ("query_id", "collection", "state", "replay_cursor", "next_cursor", "source_complete", "source_incomplete")}
    reference.update(read_only=True, delivery_complete=False, report_complete=False,
                     items_available_via="replay_cursor", completion_meaning="read_only_query_reference")
    projected = {key: projection[key] for key in ("schemaVersion", "visibility", "kind", "resultHash")}
    projected["result"] = reference
    compact_plan = {key: value for key, value in task_plan_response(plan).items()
                    if key in {"schemaVersion", "planId", "taskId", "revision", "state", "effectOutcome"}}
    compact_plan["resultProjection"] = projected
    cursor = report["replay_cursor"] if terminal else report["next_cursor"]
    response = {
        "protocolVersion": "0.1", "status": "succeeded", "plan": compact_plan,
        "completionMeaning": "read_only_query_reference",
        "queryComplete": report["source_complete"], "deliveryComplete": False,
        "deliveryMode": "via_replay_cursor",
        "nextAction": {
            "type": "read_saved_query_page" if terminal else "continue_read_only_query",
            "source": "plan.resultProjection.result", "doNotQueryOperations": True,
            "readOnly": True, "doNotClaimFullResult": True,
            "tool": "oa_workflow_history_next", "arguments": {"cursor": cursor},
            "instruction": "终态引用须先用 replay_cursor 读取当前保存页，再按该页 next_cursor 继续；活动查询用 next_cursor 推进。计划完成不代表结果已交付。",
        },
    }
    # Metadata is normally small. If an unusually verbose source fills its
    # 10k budget with metadata, defer whole metadata fields to the same receipt
    # instead of cutting strings, rows, or the final JSON transport envelope.
    metadata_keys = [key for key in ("selection", "temporal", "progress", "coverage", "total", "returned_count", "has_more", "delivery")
                     if key in report]
    reference["deferred_fields"] = ["items", *metadata_keys]
    for key in metadata_keys:
        reference[key] = report[key]
        if len(json.dumps(response, ensure_ascii=False, indent=2).encode("utf-16-le")) // 2 <= 12000:
            reference["deferred_fields"].remove(key)
        else:
            del reference[key]
    return response
