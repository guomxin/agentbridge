"""The fixed manager and rendered reads share identity, coverage and pagination checks."""
from datetime import date
import json
import time
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from agentbridge.adapters.seeyon_central import (
    SeeyonCentralAdapter, SeeyonLoginRequired, SeeyonReadContractMismatch, SeeyonSessionCheckUnavailable,
)
from agentbridge.adapters.seeyon_history_report import public_history_row, read_report_page
from agentbridge.adapters.seeyon_read_transport import OaPageRequired
from agentbridge.adapters.seeyon_watch import read_workflow_state
from agentbridge.browser.read_budget import ReadBudgetExceeded, read_deadline_scope
from tests.test_seeyon_watch import FakeWorker, SOURCE, raw_row

BASE = "https://oa.example/seeyon/"
START = "2026-12-01"
DAY = "2026-12-26"
STAMP = DAY + " 12:00"
LONG_ID = "-9144556677889900112"
DONE = {"dumpData": "false", "deduplication": "false", "aiProcessing": "false"}


def rows(count, start=100):
    return [{**raw_row(), "affairId": str(i), "subject": f"受理  事项 {i}", "startDate": START + " 11:32",
             "dealTime": STAMP, "currentNodesInfo": "财务审核", "startMemberName": "隐藏字段", "private": "不可见"}
            for i in range(start, start + count)]


def payload(items, total=None, page=1):
    total = len(items) if total is None else total
    return dict(data=items, size=50, page=page, total=total, pages=(total + 49) // 50)


def reader(*replies, request_only=True):
    worker = FakeWorker()
    worker.request_only = request_only
    worker.direct_reads = True
    worker.calls = []
    pending = iter(replies)

    def request(method, url, **options):
        if method == "GET":
            assert urlsplit(url).path == "/seeyon/rest/template/myTemplate"
            return {"url": url, "status": 200, "json": {"code": 0, "data": {"templates": []}}}
        assert method == "POST"
        assert url.startswith(BASE + "ajax.do?")
        assert parse_qs(urlsplit(url).query)["managerName"] == ["colManager"]
        assert options["headers"]["X-Requested-With"] == "XMLHttpRequest"
        assert 0 < options["timeout_seconds"] <= 8
        fields = parse_qs(options["body"])
        worker.calls.append((fields["managerMethod"][0], *json.loads(fields["arguments"][0])))
        response = next(pending)
        if isinstance(response, Exception):
            raise response
        status = response if isinstance(response, int) else 200
        return {"url": url, "status": status, "json": response}

    worker.request = request
    return worker


@pytest.mark.parametrize("collection,method,filters,stamp", [
    ("sent", "getSentList", {"dumpData": "false"}, START + " 11:32"),
    ("done", "getDoneList", DONE, STAMP),
])
def test_first_page_has_exact_public_projection_and_does_not_scan_the_source(collection, method, filters, stamp):
    data = rows(50)
    data[0]["affairId"] = LONG_ID
    worker = reader(payload(data, total=51))
    adapter = SeeyonCentralAdapter(base_url=BASE)
    result = adapter.list_workflows(worker, collection=collection)
    assert worker.calls == [(method, {"page": 1, "size": 50}, filters)]
    assert not worker.routes and not worker.scripts
    assert result["total"] == 51 and result["count"] == 50
    assert result["coverage"]["status"] == "partial"
    assert result["items"][0] == {"affair_id": LONG_ID, "title": "受理 事项 100",
                                  "date": stamp, "status": "财务审核", "category": ""}
    result = adapter.list_workflows(reader(payload(data)), collection=collection, arguments={"keyword": "隐藏字段"})
    assert result["count"] == 0 and result["coverage"]["status"] == "complete"


@pytest.mark.parametrize("collection,field,day", [("sent", "createDate", START), ("done", "dealDate", DAY)])
def test_bounded_date_scan_checks_each_page_and_never_changes_the_basis(collection, field, day):
    adapter = SeeyonCentralAdapter(base_url=BASE)
    worker = reader(payload(rows(50), 51), payload(rows(1, 150), 51, 2))
    result = adapter.list_workflows(worker, collection=collection, arguments={"start_date": day, "limit": 1000})
    assert result["coverage"]["status"] == "complete" and result["count"] == 51
    assert [call[1]["page"] for call in worker.calls] == [1, 2]
    assert all(call[2][field] == day + "#" for call in worker.calls)
    missing = rows(1)
    missing[0].pop("dealTime" if collection == "done" else "startDate")
    result = adapter.list_workflows(reader(payload(missing)), collection=collection, arguments={"end_date": day})
    assert result["coverage"]["completionReason"] == "server_query_date_unproven"


@pytest.mark.parametrize("anchor,valid", [
    (payload(rows(50), 51), True),
    (payload(rows(50, 200), 51), False),
    (payload(rows(50), 51, page=True), False),
])
def test_exact_done_target_requires_matching_first_page_anchor(anchor, valid):
    first = payload(rows(50), 51)
    worker = reader(first, payload([raw_row()], 51, 2), anchor)
    result = SeeyonCentralAdapter(base_url=BASE).read_pending_done(worker, target=SOURCE)
    assert result["query_evidence"]["targetPresenceValidated"] is valid
    assert [call[1]["page"] for call in worker.calls] == [1, 2, 1]
    assert all(call[2] == DONE for call in worker.calls)
    assert not worker.routes


@pytest.mark.parametrize("response,reason", [
    (404, "server_query_page_failed"), (payload(rows(1), 51, 2), "server_query_duplicate_rows"),
    (payload(rows(1, 200), 52, 2), "server_query_changed_during_pagination"),
    (payload([{**rows(1)[0], "affairId": 123}], 51, 2), "server_query_row_invalid"),
])
def test_late_page_failure_cannot_restart_a_browser_scan(response, reason):
    worker = reader(payload(rows(50), 51), response)
    result = SeeyonCentralAdapter(base_url=BASE)._read_history_page(worker, "done", start_date=date.fromisoformat(DAY))
    assert len(result["items"]) == 50 and result["query_evidence"]["complete"] is False
    assert result["query_evidence"]["completionReason"] == reason
    assert not worker.routes


@pytest.mark.parametrize("failure,error", [(401, SeeyonLoginRequired), (403, SeeyonReadContractMismatch),
    ({"success": False, "data": []}, SeeyonReadContractMismatch), (503, SeeyonSessionCheckUnavailable)])
def test_rejected_pages_propagate_without_fallback_even_after_success(failure, error):
    for replies in ([failure], [payload(rows(50), 51), failure]):
        worker = reader(*replies, request_only=False)
        with pytest.raises(error):
            SeeyonCentralAdapter(base_url=BASE)._read_history_page(worker, "done", target_affair_id="10")
        assert not worker.routes


def test_first_page_unsupported_uses_only_the_registered_browser_route():
    adapter = SeeyonCentralAdapter(base_url=BASE)
    with pytest.raises(OaPageRequired):
        adapter._read_history_page(reader(404), "done")
    worker = reader(405)
    worker.ensure_browser = Mock()
    worker.page.evaluate = Mock(return_value={"total": 0, "page": 1, "items": []})
    assert adapter._read_history_page(worker, "done")["items"] == []
    worker.ensure_browser.assert_called_once()
    assert worker.routes == [BASE + "collaboration/collaboration.do?method=listDone"]


def test_history_report_preserves_private_source_and_only_uses_server_supported_date_filters():
    adapter = SeeyonCentralAdapter(base_url=BASE)
    raw = {**rows(1)[0], "affairId": LONG_ID}
    temporal = {"dateBasis": "initiated_at", "absoluteRange": {"start": START, "end": DAY}}
    for collection in ("done", "sent"):
        worker = reader(payload([raw]), 404)
        result = read_report_page(adapter, worker, collection, 1, temporal)
        expected = public_history_row(raw, collection)
        expected["observed_at"] = result["items"][0]["observed_at"]
        assert result["items"] == [expected]
        assert result["server_filter_applied"] is (collection == "sent")
        assert worker.calls[0][2] == (DONE if collection == "done" else {
            "dumpData": "false", "createDate": START + "#" + DAY})
        with pytest.raises(SeeyonReadContractMismatch):
            read_report_page(adapter, worker, collection, 1, temporal)
        assert not worker.routes
    worker = reader(404, request_only=False)
    for _ in range(2):
        assert read_report_page(adapter, worker, "sent", 1, temporal)["items"][0]["affair_id"] == "10"
    assert len(worker.calls) == 1 and len(worker.routes) == 1


def test_watch_proves_list_visibility_over_http_but_keeps_the_authoritative_summary_and_diagram():
    first = payload(rows(50), 51)
    worker = reader(first, payload([raw_row()], 51, 2), first, request_only=False)
    result = read_workflow_state(SeeyonCentralAdapter(base_url=BASE), worker, source=SOURCE, collection="done")
    assert [call[1]["page"] for call in worker.calls] == [1, 2, 1]
    assert len(worker.routes) == 1 and "method=summary" in worker.routes[0]
    assert worker.identity_reads == 2 and result["workflow_state"] == "in_progress"


def test_inherited_deadline_caps_http_and_never_retries_with_page_navigation():
    worker = reader(payload([]))
    adapter = SeeyonCentralAdapter(base_url=BASE)
    with read_deadline_scope(time.monotonic() + 1), pytest.raises(ReadBudgetExceeded):
        worker.request = Mock(side_effect=ReadBudgetExceeded("expired"))
        adapter._read_history_page(worker, "done")
    assert worker.request.call_args.kwargs["timeout_seconds"] <= 1 and not worker.routes
