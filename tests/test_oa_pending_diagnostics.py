from datetime import datetime, timedelta, timezone
import json

from agentbridge.adapters.seeyon_central import build_central_capability_registry
from agentbridge.core.capability import CapabilityRegistry
import agentbridge.core.oa_pending_diagnostics as diagnostics
from agentbridge.core.operations import OperationStore

_PENDING = "oa.workflow.pending.list"


def _save(store, result, *, capability=_PENDING):
    operation, _ = store.create(user_subject="private-user", capability_name=capability,
                                capability_version="1", input_summary={})
    store.mark_succeeded(operation["operation_id"], result)
    return operation["operation_id"]


def _query(*rows):
    return {"collection": "pending", "count": len(rows), "total": 120,
            "coverage": {"status": "complete", "hasMore": False, "matchedCount": len(rows)},
            "items": list(rows)}


def _row(index, title="private-title", category="协同", **extra):
    return {"affair_id": f"private-id-{index}", "title": title, "category": category,
            "sender": "private-sender", **extra}


def test_aggregate_uses_only_closed_labels_and_distinguishes_actual_from_expected_node(tmp_path):
    store = OperationStore(tmp_path / "operations.sqlite3")
    procurement = _row(1, "【采购】private-template")
    _save(store, _query(
        procurement, _row(2, "补签申请单private-title", "公文"),
        _row(3, category="private-category", node_policy_name="private-node"),
        _row(4, "补签申请单private-title", "会议"),
        _row(5, "补签申请单private-title"), _row(6, "private-title", "collaboration"),
        _row(7, category=None), _row(8, title=[]),
        _row(9, "【用印】private-title", node_policy_name="知会"),
    ))
    _save(store, _query(procurement))
    _save(store, _query())
    with store._connect() as db:
        before = db.total_changes
        report = diagnostics.pending_coverage_report(db, build_central_capability_registry())
        assert db.total_changes == before
    assert "private" not in json.dumps(report, ensure_ascii=False)
    assert report["query_count"] == report["complete_count"] == 3
    assert report["observation_count"] == sum(row["count"] for row in report["rows"]) == 10
    assert report["unsupported_count"] == 5
    assert report["candidate_count"] == 3
    assert report["unknown_count"] == 2
    assert report["unknown_node_count"] == 9
    assert report["rows"][0] == {
        "template": "采购类", "observed_node": "未判定", "registered_node": "—",
        "outcome": "unsupported", "reason": "未匹配模板规则", "count": 2,
    }
    by_template = {row["template"]: row for row in report["rows"]}
    assert by_template["公文类"]["reason"] == "事项类别未接入"
    assert by_template["用印类"]["observed_node"] == "知会"
    assert by_template["会议回复"]["outcome"] == "candidate"
    assert by_template["补签审批"]["registered_node"] == "审批"
    assert by_template["补签审批"]["observed_node"] == "未判定"


def test_malformed_partial_oversized_and_ambiguous_results_do_not_pollute_denominator(tmp_path):
    store = OperationStore(tmp_path / "operations.sqlite3")
    good = _query(_row(1, "补签申请单"))
    for result in [
        good, {**good, "coverage": {"status": "partial"}},
        {**good, "count": False}, {**good, "matched_count": 2},
        {**good, "coverage": {"status": "complete", "hasMore": True}},
        _query(_row(1), _row(1)), _query({}), _query(*(_row(i) for i in range(101))),
        _query(_row(1, "a" * diagnostics._MAX_RESULT_BYTES)),
    ]:
        _save(store, result)
    broken = _save(store, good)
    with store._connect() as db:
        db.execute("UPDATE operations SET result_json='{' WHERE operation_id=?", (broken,))
        report = diagnostics.pending_coverage_report(db, CapabilityRegistry())
    assert report["query_count"] == 10
    assert report["complete_count"] == report["partial_count"] == 1
    assert report["invalid_count"] == 8
    assert report["observation_count"] == report["unknown_count"] == 1
    assert report["candidate_count"] == report["unsupported_count"] == 0


def test_recent_operations_and_query_caps_bound_the_24h_sample(tmp_path, monkeypatch):
    store = OperationStore(tmp_path / "operations.sqlite3")
    monkeypatch.setattr(diagnostics, "_OPERATION_LIMIT", 5)
    monkeypatch.setattr(diagnostics, "_QUERY_LIMIT", 2)
    query = _query(_row(1))
    _save(store, query)
    _save(store, query, capability="oa.workflow.sent.list")
    old = _save(store, query)
    future = _save(store, query)
    failed = _save(store, query)
    _save(store, _query())
    registry = build_central_capability_registry()
    with store._connect() as db:
        for key, delta in [(old, -25), (future, 1)]:
            stamp = datetime.now(timezone.utc) + timedelta(hours=delta)
            db.execute("UPDATE operations SET finished_at=? WHERE operation_id=?", (stamp.isoformat(), key))
        db.execute("UPDATE operations SET status='failed' WHERE operation_id=?", (failed,))
        report = diagnostics.pending_coverage_report(db, registry)
    assert report["query_count"] == 1
    assert report["rows"] == []
    for _ in range(3):
        _save(store, query)
    with store._connect() as db:
        report = diagnostics.pending_coverage_report(db, registry)
    assert report["query_count"] == report["observation_count"] == 2
