"""Tracked HTTP data is for display only. Detail routing remains browser-owned."""

import json
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

from agentbridge.adapters.seeyon_central import (
    SeeyonCentralAdapter, SeeyonLoginRequired, SeeyonReadContractMismatch, SeeyonSessionCheckUnavailable,
)
from agentbridge.adapters.seeyon_read_transport import OaPageRequired
from agentbridge.adapters.seeyon_tracked_http import read_tracked_list_http


BASE = "https://oa.example/seeyon/"
TRACKED = BASE + "portalAffair/portalAffairController.do?method=moreTrack"
FIRST = "-9123456789123456789"


def record(identifier=FIRST):
    return {"id": identifier, "subject": "跟踪  事项 " + identifier, "categoryLabel": "协同", "state": 2,
            "currentNodesInfo": "部门审批", "createDate": "2026-12-26 12:12", "openFrom": "",
            "private": "隐藏字段", "link": "/collaboration/collaboration.do?method=summary"
            f"&openFrom=listPending&affairId={identifier}&showTab=true"}


def payload(**changes):
    return {"page": 1, "size": 50, "total": 1, "pages": 1, "data": [record()], **changes}


def document(data):
    return '<script>var section = {"moreList": ' + json.dumps(data, ensure_ascii=False) + '};</script>'


def reader(html, status=200):
    def request(method, url, **_):
        assert method == "GET"
        if urlsplit(url).path == "/seeyon/rest/template/myTemplate":
            return {"url": url, "status": 200, "json": {"code": 0, "data": {"templates": []}}}
        assert url == TRACKED
        return {"url": url, "status": status, "text": html}

    worker = Mock(request_only=True)
    worker.request.side_effect = request
    worker.goto.side_effect = AssertionError("The tracked listing must not open a detail")
    return worker


def tracked(worker, **arguments):
    return SeeyonCentralAdapter(base_url=BASE).invoke_capability("oa.workflow.tracked.list", worker, arguments)


def test_rejected_tracked_list_is_not_a_valid_empty_result():
    with pytest.raises(SeeyonReadContractMismatch):
        tracked(reader(document(payload(data=[], total=0, pages=0, success=False))))


def test_request_only_listing_preserves_order_and_public_fields_without_navigating():
    data = [record(), {**record("2"), "currentNodesInfo": None, "link": "/seeyon" + record("2")["link"]}]
    html = document(payload(total=2, data=data))
    worker = reader(html)
    result = tracked(worker)
    assert [urlsplit(c.args[1]).path for c in worker.request.call_args_list] == [
        "/seeyon/rest/template/myTemplate", "/seeyon/portalAffair/portalAffairController.do"]
    assert result["transport"] == "central_http_session" and result["source"] == "tracked_page_grid"
    assert [r["affair_id"] for r in result["items"]] == [FIRST, "2"]
    assert result["items"][0] == {"affair_id": FIRST, "title": "跟踪 事项 " + FIRST, "category": "协同(已发)",
                                  "status": "部门审批", "date": "2026-12-26 12:12"}
    assert result["items"][1]["status"] == ""
    assert result["coverage"]["status"] == "complete"
    assert tracked(reader(html), keyword="隐藏字段")["count"] == 0
    assert tracked(reader(html), limit=1)["coverage"]["status"] == "partial"
    private = read_tracked_list_http(reader(html), base_url=BASE)
    assert private["items"] == [dict(item, date_basis="collection_display_date") for item in result["items"]]
    assert tracked(reader(html), start_date="2026-12-27")["coverage"]["status"] == "complete"
    assert "listPending" not in repr(private)
    worker.goto.assert_not_called()


@pytest.mark.parametrize("state,sub,app,source", [
    (1, None, None, "待发"), (2, None, None, "已发"), (3, None, None, "待办"),
    (3, 13, 19, "在办"), (3, 13, 20, "在办"), (3, 13, 21, "在办"), (3, 13, 22, "待办"),
    (3, 12, 19, "待办"), (4, None, None, "已办"),
])
def test_category_matches_rendered_source_and_keyword_without_using_pending_link(state, sub, app, source):
    row = dict(record(), state=state, subState=sub, applicationCategoryKey=app)
    result = tracked(reader(document(payload(data=[row]))), keyword=source)
    assert result["items"][0]["category"] == f"协同({source})"


@pytest.mark.parametrize("pages", [0, 1])
def test_only_consistent_empty_metadata_proves_an_empty_list(pages):
    html = "<script>var moreList = " + json.dumps(payload(data=[], pages=pages, total=0)) + ";</script>"
    result = tracked(reader(html))
    assert result["items"] == [] and result["coverage"]["status"] == "complete"


def test_multiple_pages_do_not_claim_complete_coverage():
    html = document(payload(total=3, pages=2, size=2, data=[record(), record("2")]))
    result = tracked(reader(html))
    assert result["count"] == 2 and result["total"] == 3
    assert result["coverage"]["status"] == "partial" and result["coverage"]["hasMore"] is True


@pytest.mark.parametrize("html", [
    "<script>var moreList = notJson();</script>",
    "<div>moreList=" + json.dumps(payload()) + "</div>",
    document(payload()).replace("<script>", '<script src="other.js">'),
    document(payload()) * 2, document(payload()).replace('"page": 1', '"page": 2, "page": 1'),
    document(payload(page=True)), document(payload(page=2)), document(payload(total=False)),
    document(payload(total=0)), document(payload(data=[])), document(payload(pages=2)),
    document(payload(size=0)), document(payload(data=[record(), record()], total=2)),
    document(payload(data=[None])),
])
def test_invalid_or_ambiguous_data_requires_the_existing_controlled_page(html):
    with pytest.raises(OaPageRequired):
        tracked(reader(html))


@pytest.mark.parametrize("change", [
    {"subject": " "}, {"id": int(FIRST)}, {"id": ""}, {"categoryLabel": {}}, {"currentNodesInfo": []},
    {"state": True}, {"state": None}, {"state": 99}, {"state": 3, "subState": "13"},
    {"link": None}, {"link": "https://other.invalid" + record()["link"]},
    {"link": record()["link"] + "&affairId=123"}, {"link": record("12")["link"]},
    {"link": record()["link"].replace("listPending", "listDone")}, {"openFrom": "listSent"},
])
def test_unknown_or_conflicting_row_shapes_are_not_skipped(change):
    with pytest.raises(OaPageRequired):
        tracked(reader(document(payload(data=[{**record(), **change}]))))


@pytest.mark.parametrize("status,error", [(401, SeeyonLoginRequired), (403, SeeyonReadContractMismatch),
                                           (503, SeeyonSessionCheckUnavailable)])
def test_login_permission_and_transient_failures_are_not_treated_as_layout_changes(status, error):
    with pytest.raises(error):
        tracked(reader(document(payload()), status))


def test_detail_and_existing_browser_list_preserve_original_tracked_route():
    adapter = SeeyonCentralAdapter(base_url=BASE)
    worker = reader(document(payload()))
    worker.direct_reads = True
    worker.request_only = False
    item = {"affair_id": FIRST, "title": "标题", "href": BASE + "synthetic-listDone-detail"}
    adapter._read_tracked_page = Mock(return_value={"items": [item], "total": 1, "page": 1})
    adapter._render_workflow_source_detail = Mock(return_value={"text": "已办详情"})
    assert adapter.list_workflows(worker, collection="tracked")["items"][0]["title"] == "标题"
    detail = adapter.get_workflow_detail(worker, arguments={"collection": "tracked", "affair_id": FIRST})
    assert detail["detail"]["text"] == "已办详情"
    adapter._render_workflow_source_detail.assert_called_once_with(worker, item)
    assert adapter._read_tracked_page.call_count == 2
    assert all(call.args[1] != TRACKED for call in worker.request.call_args_list)
