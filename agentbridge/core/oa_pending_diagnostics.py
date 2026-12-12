"""Read-only, bounded OA routing diagnostics. Never prepare items or inspect grants."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import sqlite3

from agentbridge.adapters.seeyon_pending_actions import _PROFILES
from agentbridge.adapters.seeyon_pending_batch import (
    PendingBatchSelectionError, _supports_pending_category, select_pending_batch_items,
)
from agentbridge.core.actionable_results import _LABELS
from agentbridge.core.capability import CapabilityRegistry


_OPERATION_LIMIT = 2048
_QUERY_LIMIT = 64
_MAX_RESULT_BYTES = 256 * 1024
# Never use parts of free text, IDs or exception messages as aggregate keys.
_FAMILIES = {
    "【HR】": "人力资源类", "【绩效】": "绩效类", "【报销】": "报销类",
    "【采购】": "采购类", "【用印】": "用印类", "【知识产权】": "知识产权类",
}
_REGISTERED_NODES = {
    key: "、".join(sorted(profile["node_policy_names"])) for key, profile in _PROFILES.items()
}
_REGISTERED_NODES.update(missed_punch="审批", meeting_reply="会议回复")
_NODE_NAMES = {name for profile in _PROFILES.values() for name in profile["node_policy_names"]}


def _classify(item: dict, registry: CapabilityRegistry) -> tuple[str, str, str, str]:
    category, title = item.get("category"), item.get("title")
    if not isinstance(category, str) or not category.strip():
        return "未判定", "—", "unknown", "缺少有效事项类别"
    if not _supports_pending_category(item):
        family = {"公文": "公文类", "公告": "公告类"}.get(category.strip(), "其他类别")
        return family, "—", "unsupported", "事项类别未接入"
    if not isinstance(title, str) or not title.strip():
        return "未判定", "—", "unknown", "缺少有效标题"
    # Run the same first-pass selector as the result card, one item at a time.
    source = {"coverage": {"status": "complete"}, "items": [
        {"affair_id": "sample", "category": category, "title": title}
    ]}
    try:
        selected = select_pending_batch_items(source, {}, registry)
    except PendingBatchSelectionError as exc:
        if exc.code == "BATCH_UNSUPPORTED_ITEMS":
            family = next((value for key, value in _FAMILIES.items() if title.startswith(key)), "未识别模板")
            return family, "—", "unsupported", "未匹配模板规则"
        return "未判定", "—", "unknown", "无法筛选"
    except (KeyError, UnicodeError):
        return "未判定", "—", "unknown", "无法核对登记信息"
    profile = selected[0]["display_summary"]["profile"]
    if profile not in _LABELS or profile not in _REGISTERED_NODES:
        return "未判定", "—", "unknown", "缺少登记信息"
    return _LABELS[profile], _REGISTERED_NODES[profile], "candidate", "命中初筛规则"


def _snapshot(raw: bytes | None) -> tuple[str, list]:
    try:
        result = json.loads(raw) if raw else None
    except (ValueError, RecursionError):
        return "invalid", []
    if not isinstance(result, dict) or result.get("collection", "pending") != "pending":
        return "invalid", []
    coverage, items = result.get("coverage"), result.get("items")
    if not isinstance(coverage, dict):
        return "invalid", []
    if coverage.get("status") == "partial":
        return "partial", []
    if (coverage.get("status") != "complete" or coverage.get("hasMore", False) is not False
            or not isinstance(items, list) or len(items) > 100):
        return "invalid", []
    for obj, field in ((result, "count"), (result, "matched_count"), (coverage, "matchedCount")):
        if field in obj and (type(obj[field]) is not int or obj[field] != len(items)):
            return "invalid", []
    seen = set()
    for item in items:
        key = item.get("affair_id") if isinstance(item, dict) else None
        if not isinstance(key, str) or not key.strip() or len(key) > 256 or key in seen:
            return "invalid", []
        seen.add(key)
    return "complete", items


def pending_coverage_report(db: sqlite3.Connection, registry: CapabilityRegistry) -> dict:
    """Count appearances in complete query results, not distinct affairs or manual handoffs."""
    now = datetime.now(timezone.utc)
    queries = db.execute(
        """SELECT CASE WHEN length(CAST(result_json AS BLOB)) <= ? THEN CAST(result_json AS BLOB) END
           FROM operations
           WHERE rowid >= (SELECT min(rowid) FROM (SELECT rowid FROM operations ORDER BY rowid DESC LIMIT ?))
             AND capability_name = 'oa.workflow.pending.list' AND status = 'succeeded'
             AND finished_at BETWEEN ? AND ?
           ORDER BY rowid DESC LIMIT ?""",
        (_MAX_RESULT_BYTES, _OPERATION_LIMIT, (now - timedelta(hours=24)).isoformat(), now.isoformat(), _QUERY_LIMIT),
    )
    snapshots, outcomes, groups = Counter(), Counter(), Counter()
    unknown_nodes = 0
    for (raw,) in queries:
        state, items = _snapshot(raw)
        snapshots[state] += 1
        for item in items:
            family, registered, outcome, reason = _classify(item, registry)
            # Public list projections normally omit the actual policy. A routing
            # candidate is never evidence that the current node was verified.
            node = item.get("node_policy_name")
            if not isinstance(node, str) or node not in _NODE_NAMES:
                node = "未判定"
                unknown_nodes += 1
            outcomes[outcome] += 1
            groups[(outcome, family, registered, node, reason)] += 1
    priority = {"unsupported": 0, "unknown": 1, "candidate": 2}
    return {
        "window_hours": 24, "operation_limit": _OPERATION_LIMIT, "query_limit": _QUERY_LIMIT,
        "query_count": sum(snapshots.values()), "complete_count": snapshots["complete"],
        "partial_count": snapshots["partial"], "invalid_count": snapshots["invalid"],
        "observation_count": sum(outcomes.values()), "candidate_count": outcomes["candidate"],
        "unsupported_count": outcomes["unsupported"], "unknown_count": outcomes["unknown"],
        "unknown_node_count": unknown_nodes,
        "rows": [
            {"template": family, "registered_node": registered, "observed_node": node,
             "outcome": outcome, "reason": reason, "count": count}
            for (outcome, family, registered, node, reason), count in sorted(
                groups.items(), key=lambda pair: (priority[pair[0][0]], -pair[1], pair[0])
            )
        ],
    }
