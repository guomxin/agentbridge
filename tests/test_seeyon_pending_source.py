"""Pending action checks use the live list before the action document is opened."""
from unittest.mock import Mock, patch

import pytest

from agentbridge.adapters.seeyon_central import SeeyonCentralAdapter, SeeyonReadContractMismatch
from agentbridge.adapters.seeyon_missed_punch import (
    MissedPunchContractMismatch, preflight_missed_punch_approval,
)
from agentbridge.adapters.seeyon_pending_actions import (
    PENDING_ACTION_CAPABILITY_DEFINITIONS, PendingActionContractMismatch, preflight_pending_action,
)
from tests.test_seeyon_pending_actions import _inputs, _pending_case
from tests.test_seeyon_pending_query import BASE, adapter_fixture, payload, rows, scan
from tests.test_seeyon_portal_http import Reader, portal_html, projection, script


@pytest.mark.parametrize("profile", [
    "missed_punch", *(item["profile"] for item in PENDING_ACTION_CAPABILITY_DEFINITIONS),
])
def test_wrong_title_stops_every_profile_on_the_first_http_projection(profile):
    home = projection()
    home["Data"]["rows"][0]["cells"][0]["cellContent"] = "【HR】其他未登记业务"
    worker = Reader(portal_html(), script(), home)
    adapter = SeeyonCentralAdapter(base_url=BASE)
    adapter.list_templates = Mock()
    preflight, error = ((preflight_missed_punch_approval, MissedPunchContractMismatch)
                        if profile == "missed_punch" else (preflight_pending_action, PendingActionContractMismatch))
    with pytest.raises(error):
        preflight(adapter, worker, {"affair_id": "1"}, profile)
    assert len(worker.calls) == 3
    worker.ensure_browser.assert_not_called()


def test_duplicate_http_rows_are_not_replaced_with_browser_evidence():
    home = projection(2)
    home["Data"]["rows"][1] = home["Data"]["rows"][0]
    worker = Reader(portal_html(), script(), home)
    adapter = SeeyonCentralAdapter(base_url=BASE)
    adapter.list_templates = Mock()
    with pytest.raises(SeeyonReadContractMismatch):
        adapter.resolve_workflow_detail(worker, collection="pending", affair_id="1")
    worker.ensure_browser.assert_not_called()


@pytest.mark.parametrize("changed_anchor", [True, False])
def test_http_pagination_checks_the_anchor_even_when_all_rows_are_present(changed_anchor):
    first = payload(rows(50), total=51)
    anchor = payload(rows(50), total=51)
    if changed_anchor:
        anchor["data"][0]["subject"] = "Changed"
    worker = Reader(portal_html(), script(), projection(total=51), first,
                    payload(rows(1, start=51), total=51, page=2), anchor)
    adapter = SeeyonCentralAdapter(base_url=BASE)
    adapter.list_templates = Mock()
    adapter._render_workflow_source_detail = Mock(return_value={})
    if changed_anchor:
        with pytest.raises(SeeyonReadContractMismatch, match="pagination"):
            adapter.resolve_workflow_detail(worker, collection="pending", affair_id="51")
        adapter._render_workflow_source_detail.assert_not_called()
    else:
        source, _ = adapter.resolve_workflow_detail(worker, collection="pending", affair_id="51")
        assert source["affair_id"] == "51"
        adapter._render_workflow_source_detail.assert_called_once_with(worker, source)
    assert len(worker.calls) == 6
    worker.ensure_browser.assert_not_called()


@pytest.mark.parametrize("profile", ["efficiency_data", "missed_punch"])
@pytest.mark.parametrize("change", ["title", "sender", "date", "duplicate", "category", "anchor"])
@pytest.mark.parametrize("final", [False, True])
def test_commit_stops_before_render_or_final_snapshot(profile, change, final, monkeypatch):
    legacy, worker, prepare, commit, contract_error, _ = _pending_case(profile, monkeypatch)
    source, detail = legacy.resolve_workflow_detail(worker, collection="pending", affair_id="affair-1")
    plan = prepare(legacy, worker, _inputs())["plan"]
    original = {"items": [source], "count": 1, "total": 1}
    changed = dict(original, items=[dict(source)])
    if change == "duplicate":
        changed.update(count=2, total=2, items=[source, dict(source)])
    elif change == "anchor":
        changed["query_evidence"] = {"complete": False, "completionReason": "pending_query_changed_during_pagination"}
    elif change == "category":
        changed["items"][0]["category"] = "公文"
    else:
        changed["items"][0][change] += "变更"

    adapter = SeeyonCentralAdapter(base_url=BASE)
    adapter._fetch_workflow_collection = Mock(side_effect=[original, changed] if final else [changed])
    adapter._render_workflow_source_detail = Mock(return_value=detail)
    worker.current_snapshot = Mock(side_effect=AssertionError("stale target must not reach the form"))
    boundary = Mock()
    error = contract_error if change in {"title", "sender", "date"} else SeeyonReadContractMismatch
    with adapter.capability_scope(worker):
        adapter._scope_for(worker)["pending_route"] = BASE + "ajax.do"
        with pytest.raises(error):
            commit(adapter, worker, plan, enter_commit_boundary=boundary)
    assert adapter._fetch_workflow_collection.call_count == (2 if final else 1)
    assert adapter._render_workflow_source_detail.call_count == (1 if final else 0)
    worker.current_snapshot.assert_not_called()
    boundary.assert_not_called()
    assert worker.readback_opened == worker.readback_closed == final


@pytest.mark.parametrize("mutation", [
    {"total": 0}, {"count": 2}, {"total": False}, {"page": 3},
    {"query_evidence": {"complete": False, "completionReason": "pending_query_page_failed"}},
    {"query_evidence": {"complete": False, "completionReason": "pending_query_duplicate_rows"}},
    {"query_evidence": {"complete": True, "completionReason": "pending_source_exhausted", "sourceQueryTotal": 3}},
])
def test_contradictory_home_metadata_never_authorizes_a_visible_row(mutation):
    adapter, worker, _, home, _ = adapter_fixture(count=1, total=1)
    adapter._fetch_workflow_collection = Mock(return_value={**home, **mutation})
    adapter._render_workflow_source_detail = Mock()
    with pytest.raises(SeeyonReadContractMismatch):
        adapter.resolve_workflow_detail(worker, collection="pending", affair_id="1")
    adapter._render_workflow_source_detail.assert_not_called()


@pytest.mark.parametrize("category", [None, "", "协同", "Collaboration", "会议", "公文", 1])
def test_explicit_non_collaboration_categories_are_rejected_before_render(category):
    adapter, worker, _, home, _ = adapter_fixture(count=1, total=1)
    home["items"][0]["category"] = category
    adapter._fetch_workflow_collection = Mock(return_value=home)
    adapter._render_workflow_source_detail = Mock(return_value={})
    if category in (None, "", "协同", "Collaboration"):
        adapter.resolve_workflow_detail(worker, collection="pending", affair_id="1")
        adapter._render_workflow_source_detail.assert_called_once()
    else:
        with pytest.raises(SeeyonReadContractMismatch):
            adapter.resolve_workflow_detail(worker, collection="pending", affair_id="1")
        adapter._render_workflow_source_detail.assert_not_called()


def test_incomplete_browser_projection_cannot_hide_an_unreadable_row():
    adapter, worker, *_ = adapter_fixture()
    home = projection(2)
    home["Data"]["rows"][1]["cells"] = []
    worker.request.return_value["json"] = home
    adapter._render_workflow_source_detail = Mock()
    with pytest.raises(SeeyonReadContractMismatch, match="unreadable"):
        adapter.resolve_workflow_detail(worker, collection="pending", affair_id="1")
    adapter._render_workflow_source_detail.assert_not_called()
    worker.fork_page.assert_not_called()


@pytest.mark.parametrize("mode", ["expanded", "unexpanded", "changed_prefix", "changed_total", "invalid_page"])
def test_browser_fallback_distinguishes_visible_home_row_from_failed_pagination(mode):
    from agentbridge.adapters.seeyon_pending_query import PendingQueryContractMismatch

    adapter, worker, _, home, _ = adapter_fixture(count=1, total=2)
    expanded, _ = scan(payload(rows(3 if mode == "changed_total" else 2)))
    if mode == "changed_prefix":
        expanded["items"].reverse()
    if mode == "invalid_page":
        expanded, _ = scan({**payload(rows(2)), "page": 2})
    more = Mock(return_value=expanded)
    if mode == "unexpanded":
        more.side_effect = PendingQueryContractMismatch("No grid route")
    adapter._render_workflow_source_detail = Mock(return_value={"detail": True})
    with patch("agentbridge.adapters.seeyon_central.parse_pending_projection", return_value=home), \
            patch("agentbridge.adapters.seeyon_pending_query.read_pending_more", more):
        if mode in {"expanded", "unexpanded"}:
            source, _ = adapter.resolve_workflow_detail(worker, collection="pending", affair_id="1")
            assert source is (home if mode == "unexpanded" else expanded)["items"][0]
            adapter._render_workflow_source_detail.assert_called_once_with(worker, source)
        else:
            with pytest.raises(SeeyonReadContractMismatch):
                adapter.resolve_workflow_detail(worker, collection="pending", affair_id="1")
            adapter._render_workflow_source_detail.assert_not_called()
    worker.request.assert_called_once()
    more.assert_called_once()


def test_public_pending_list_still_returns_visible_partial_rows():
    adapter, worker, _, home, _ = adapter_fixture(count=1, total=2)
    home["query_evidence"] = {"complete": False, "completionReason": "pending_query_row_invalid"}
    adapter._fetch_workflow_collection = Mock(return_value=home)
    result = adapter.list_workflows(worker, collection="pending")
    assert result["items"][0]["affair_id"] == "1"
    assert result["coverage"]["status"] == "partial"


@pytest.mark.parametrize("profile,wrong_body", [
    ("standard_collaboration", "20"), ("efficiency_data", "20"), ("weekly_report", "10"),
    ("quarterly_performance", "10"), ("intellectual_property_reward", "10"),
])
def test_body_conflict_stops_before_promoting_the_bound_worker(profile, wrong_body):
    from tests.support.full_business_acceptance import oa_case

    home = projection()
    home["Data"]["rows"][0]["cells"][0].update(
        cellContent=oa_case(profile, "1")["source"]["title"], bodyType=wrong_body)
    worker = Reader(portal_html(), script(), home)
    adapter = SeeyonCentralAdapter(base_url=BASE)
    adapter.list_templates = Mock()
    with pytest.raises(PendingActionContractMismatch, match="body type"):
        preflight_pending_action(adapter, worker, {"affair_id": "1"}, profile)
    worker.ensure_browser.assert_not_called()
    assert len(worker.calls) == 3


@pytest.mark.parametrize("change", [
    {"templateId": "-12"}, {"objectId": "11"}, {"processId": "-31"}, {"policyName": "知会"}, {},
])
def test_expanded_pending_checks_existing_evidence_before_opening_form(change):
    from agentbridge.adapters.seeyon_pending_actions import resolve_pending_action_detail

    expanded = rows(2)
    target = expanded[-1]
    target.update(subject="合成效能数据", templateId="null", objectId="-11", processId="31",
                  bodyType="10", policyName="审批")
    target.update(change)
    worker = Reader(portal_html(), script(), projection(total=2), payload(expanded))
    adapter = SeeyonCentralAdapter(base_url=BASE)
    adapter.list_templates = Mock()
    adapter._render_workflow_source_detail = Mock(return_value={"detail": True})
    frozen = {"title": target["subject"], "sender": target["createMemberName"], "date": target["receiveTime"],
              "summary_id": "-11", "process_id": "31", "node_policy_name": "审批"}

    def resolve():
        return resolve_pending_action_detail(
            adapter, worker, affair_id="2", title_rule={"kind": "contains", "value": "效能数据"},
            contract_error=PendingActionContractMismatch, frozen_target=frozen, profile_key="efficiency_data",
        )

    if change:
        with pytest.raises(PendingActionContractMismatch):
            resolve()
        adapter._render_workflow_source_detail.assert_not_called()
    else:
        source, detail = resolve()
        adapter._render_workflow_source_detail.assert_called_once_with(worker, source)
        assert detail["detail"]
        public = adapter._workflow_list_result({"items": [source]}, "pending", 1)
        assert all(not key.startswith("_") for key in public["items"][0])
    assert len(worker.calls) == 4
    worker.ensure_browser.assert_not_called()
