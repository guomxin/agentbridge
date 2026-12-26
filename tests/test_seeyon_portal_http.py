"""Fixed portal reads, account checks, and all-pending scope and pagination."""
from copy import deepcopy
import json
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import Mock

import pytest

from agentbridge.adapters.seeyon_central import (
    SeeyonCentralAdapter, SeeyonLoginRequired, SeeyonReadContractMismatch, SeeyonSessionCheckUnavailable,
)
from agentbridge.adapters.seeyon_pending_query import read_pending_more
from agentbridge.adapters.seeyon_portal_http import read_pending_http, read_portal
from agentbridge.adapters.seeyon_read_transport import OaIdentityMismatch, OaPageRequired
from tests.test_seeyon_pending_query import BASE, PARAMS, payload, read_fixture, rows


def portal_html():
    query = urlencode(dict(method="vPortalData", showName="1", random="2026", portalId="23",
                           themeId="test", mls="test", fsid="17", fspath="test", fstype="1",
                           menuSource="0"))
    return f'<script src="/seeyon/main.do?{query}"></script>'


def board():
    panel = dict(id="345", ordinal="0", r_ordinal="0", sbd="pendingSection", fadd="false",
                 bgc="", rf="false", aiSort="1", aiSortValue="0", height="300")
    return dict(id="123456", style="standard", x="0", y="1", sbt="0", sst="1", b_t="",
                s_tbc="", s_tsc="", sections=[panel, dict(panel, ordinal="1", id="346")])


def script(name="Alice", *, panels=None, title=None):
    data = dict(spaceId="17", spaceType="personal", ownerId="12",
                portlets={"area": [board()] if panels is None else panels})
    return (
        f'vPortal.CurrentUser = {json.dumps(dict(name=name))};\n'
        f'vPortal.pageTitle = "OA, {title or name}, 您好";\n'
        f'vPortal.spacesSummary["17"] = {json.dumps(data)};\n'
    )


def projection(n=1, total=None, **options):
    query = dict(method="morePendingCenter", fragmentId="123456", ordinal="0", section="pendingSection",
                 spaceId="17", x="0", y="1",
                 currentPanel="all", bigTitleIndex="0", state="3", aiSortValue="0", rowStr=PARAMS["rowStr"])
    query.update(options)
    items = [{"cells": [
        {"id": x["id"], "linkURL": x["link"], "cellContent": x["subject"]},
        {"cellContent": x["createMemberName"]}, {"cellContent": x["receiveTime"]},
        {"cellContent": x["categoryLabel"]},
    ]} for x in rows(n)]
    return {"Data": {"rows": items, "pageNo": 0, "dataCount": total if total is not None else n,
                     "moreButton": {"link": "/collaboration/pending.do?" + urlencode(query)}}}


class Reader:
    expected_principal_ref = "Alice"
    request_only = True

    def __init__(self, *pages):
        self.pages = iter(pages)
        self.calls = []
        self.ensure_browser = Mock(side_effect=AssertionError("unexpected browser"))

    def request(self, method, url, **kw):
        route = urlsplit(url)
        assert route.netloc == "oa.example.test"
        self.calls.append((method, route.path, parse_qs(route.query), parse_qs(kw.get("body", ""))))
        reply = next(self.pages)
        if isinstance(reply, int):
            return {"status": reply, "url": url}
        return {"status": 200, "url": url, "json": reply if isinstance(reply, dict) else None,
                "text": reply if isinstance(reply, str) else ""}


def test_real_portal_shape_reuses_only_layout_and_probe_within_one_call():
    worker = Reader(portal_html(), script(), {"code": 0, "data": {"templates": []}},
                    projection(), projection(0))
    adapter = SeeyonCentralAdapter(base_url=BASE)
    with adapter.capability_scope(worker):
        assert adapter.probe_business_draft_session(worker)["observed_principal_ref"] == "Alice"
        first = adapter.list_workflows(worker, collection="pending")
        assert first["items"][0]["affair_id"] == "1"
        assert first["items"][0]["title"] == "合成待办 1"
        assert first["coverage"]["status"] == "complete"
        empty = adapter.list_workflows(worker, collection="pending")
        assert empty["count"] == 0 and empty["coverage"]["status"] == "complete"
    assert len(worker.calls) == 5
    args = json.loads(worker.calls[3][2]["arguments"][0])
    assert args["entityId"] == "123456" and args["panelId"] == "345"
    assert args["spaceId"] == "17" and args["ownerId"] == "12" and args["sectionBeanId"] == "pendingSection"
    assert worker.calls[3][2]["managerMethod"] == ["doProjection"]
    assert adapter._scope_for(worker) is None


@pytest.mark.parametrize("bad", [
    portal_html().replace("/seeyon/", "https://other.example.test/seeyon/"),
    portal_html().replace("main.do", "other.do"),
    portal_html().replace("showName=", "extra="),
    portal_html().replace("showName=", "method=another&showName="),
    portal_html() * 2, "",
])
def test_only_the_observed_same_origin_portal_is_requested(bad):
    worker = Reader(bad)
    with pytest.raises(OaPageRequired):
        read_portal(worker, base_url=BASE)
    assert len(worker.calls) == 1


@pytest.mark.parametrize("body", [script("Bob"), script("Alice", title="Bob")])
def test_identity_mismatch_never_falls_back(body):
    worker = Reader(portal_html(), body)
    with pytest.raises(OaIdentityMismatch):
        SeeyonCentralAdapter(base_url=BASE).probe_business_draft_session(worker)
    worker.ensure_browser.assert_not_called()


@pytest.mark.parametrize("bad", [
    script(panels=[]), script(panels=[board(), board()]), script() * 2,
    script().replace("standard", "newLayout"), script().replace('"aiSort": "1"', '"aiSort": "0"'),
    script().replace("personal", "group"), script().replace('"spaceId": "17"', '"spaceId": "18"'),
])
def test_unconfirmed_layout_requires_rendered_discovery(bad):
    worker = Reader(portal_html(), bad)
    with pytest.raises(OaPageRequired):
        read_pending_http(worker, base_url=BASE)
    assert len(worker.calls) == 2


@pytest.mark.parametrize("options", [
    {"currentPanel": "other"}, {"state": "0"}, {"rowStr": "subject"},
    {"aiSortValue": "1"}, {"section": "tracked"},
    {"spaceId": "18"}, {"x": "1"}, {"y": "2"}, {"customFilter": "other"},
])
def test_other_query_scope_is_never_used(options):
    worker = Reader(projection(**options))
    with pytest.raises(OaPageRequired):
        read_pending_http(worker, base_url=BASE, portal=script())
    assert len(worker.calls) == 1


def test_two_pages_use_only_current_scope_and_recheck_anchor():
    first = payload(rows(50), total=51)
    worker = Reader(projection(total=51), first, payload(rows(1, start=51), total=51, page=2), first)
    result = read_pending_http(worker, base_url=BASE, portal=script())
    assert result["query_evidence"]["complete"] and result["count"] == 51
    for (verb, path, query, body), number in zip(worker.calls[1:], [1, 2, 1], strict=True):
        assert verb == "POST" and path == "/seeyon/ajax.do"
        assert query["managerName"] == ["pendingManager"]
        assert body["managerMethod"] == ["getMoreList4SectionContion"]
        assert json.loads(body["arguments"][0]) == [{"page": number, "size": 50}, PARAMS]


def test_changed_anchor_is_partial_and_does_not_switch_source():
    first = payload(rows(50), total=51)
    different = deepcopy(first)
    different["data"][0]["subject"] = "changed"
    worker = Reader(projection(total=51), first, payload(rows(1, start=51), total=51, page=2), different)
    result = read_pending_http(worker, base_url=BASE, portal=script())
    assert not result["query_evidence"]["complete"]
    assert result["query_evidence"]["completionReason"] == "pending_query_changed_during_pagination"


def test_changed_section_and_conflicting_more_response_fail_closed():
    with pytest.raises(SeeyonReadContractMismatch):
        read_pending_http(Reader(projection(fragmentId="100")), base_url=BASE, portal=script())
    with pytest.raises(SeeyonReadContractMismatch):
        read_pending_http(Reader(projection(total=2), payload(rows(2, start=2))), base_url=BASE, portal=script())


@pytest.mark.parametrize("failure", [
    {"error": "denied"}, {"success": False}, {"code": 403}, {"code": "401"}, {"exception": "rejected"},
])
@pytest.mark.parametrize("source", [{}, projection(0), projection(1)])
def test_rejected_projection_is_never_accepted_or_retried(failure, source):
    worker = Reader({"code": 0, "data": {"templates": []}}, portal_html(), script(), {**source, **failure})
    with pytest.raises(SeeyonReadContractMismatch):
        SeeyonCentralAdapter(base_url=BASE).list_workflows(worker, collection="pending")
    assert len(worker.calls) == 4
    worker.ensure_browser.assert_not_called()


def test_nested_rejection_precedes_empty_projection():
    result = projection(0)
    result["Data"]["error"] = "denied"
    with pytest.raises(SeeyonReadContractMismatch):
        read_pending_http(Reader(result), base_url=BASE, portal=script())


@pytest.mark.parametrize("change", [
    {"rows": None}, {"rows": {}}, {"rows": [None]}, {"rows": [{}]},
    *({"rows": [{"cells": cells}]} for cells in (None, {}, [], [None], [{}], [{"id": "1"}, "bad"])),
    {"dataCount": 0},
])
def test_bad_projection_row_shape_cannot_be_empty_success(change):
    result = projection()
    result["Data"].update(change)
    with pytest.raises(OaPageRequired):
        read_pending_http(Reader(result), base_url=BASE, portal=script())


@pytest.mark.parametrize("change", [
    {"dataCount": None, "dataNum": 0}, {"dataCount": -1}, {"dataCount": False},
    {"dataCount": 1}, {"dataCount": "0"}, {"pageNo": None}, {"pageNo": False},
    {"pageNo": 1}, {"pageNo": "0"}, {"rows": None}, {"moreButton": {}},
])
def test_empty_pending_requires_confirmed_scope_and_exact_zero(change):
    result = projection(0)
    result["Data"].update(change)
    with pytest.raises(OaPageRequired):
        read_pending_http(Reader(result), base_url=BASE, portal=script())


@pytest.mark.parametrize("change", [
    {"id": 1}, {"id": None}, {"id": "99"}, {"cellContent": {}}, {"cellContent": " <b></b> "},
    {"cellContent": "&nbsp;"},
    {"linkURL": {}}, {"linkURL": ""}, {"linkURL": "https://["},
    {"linkURL": "javascript:void(0)"}, {"linkURL": "https://other.example.test" + rows(1)[0]["link"]},
    {"linkURL": rows(1)[0]["link"].replace("listPending", "listDone")},
    {"linkURL": rows(1)[0]["link"].replace("summary", "other")},
    {"linkURL": rows(1)[0]["link"] + "&affairId=1"}, {"linkURL": rows(1)[0]["link"] + "#fragment"},
])
def test_projection_rejects_invalid_titles_and_unbound_links(change):
    result = projection()
    result["Data"]["rows"][0]["cells"][0].update(change)
    with pytest.raises(OaPageRequired):
        read_pending_http(Reader(result), base_url=BASE, portal=script())


def test_projection_rejects_duplicate_rows_and_keeps_meeting_affair_identity():
    result = projection(2)
    result["Data"]["rows"][1] = deepcopy(result["Data"]["rows"][0])
    with pytest.raises(OaPageRequired):
        read_pending_http(Reader(result), base_url=BASE, portal=script())
    cells = result["Data"]["rows"][1]["cells"]
    cells[0].update(id="2", linkURL="/meeting.do?method=view&amp;meetingId=700")
    cells[3]["cellContent"] = "会议"
    parsed = read_pending_http(Reader(result), base_url=BASE, portal=script())
    assert parsed["items"][1]["affair_id"] == "2"
    assert parsed["items"][1]["href"] == BASE + "meeting.do?method=view&meetingId=700"
    cells[0]["linkURL"] += "&other=?affairId=3"
    with pytest.raises(OaPageRequired):
        read_pending_http(Reader(result), base_url=BASE, portal=script())


@pytest.mark.parametrize("index", [0, 1, 2])
@pytest.mark.parametrize(("failure", "error"), [
    (403, SeeyonReadContractMismatch), (401, SeeyonLoginRequired), (503, SeeyonSessionCheckUnavailable),
    ({"code": "403"}, SeeyonReadContractMismatch), ({"success": False}, SeeyonReadContractMismatch),
])
def test_pagination_failure_cannot_be_disguised_as_success_or_partial(index, failure, error):
    first = payload(rows(50), total=51)
    pages = [first, payload(rows(1, start=51), total=51, page=2), first]
    pages[index] = {**pages[index], **failure} if isinstance(failure, dict) else failure
    worker = Reader(projection(total=51), *pages)
    with pytest.raises(error):
        read_pending_http(worker, base_url=BASE, portal=script())
    assert len(worker.calls) == index + 2
    worker.ensure_browser.assert_not_called()


@pytest.mark.parametrize("index", [0, 1, 2])
def test_pagination_route_discovery_only_before_first_successful_page(index):
    first = payload(rows(50), total=51)
    pages = [first, payload(rows(1, start=51), total=51, page=2), first]
    pages[index] = 404
    worker = Reader(projection(total=51), *pages)
    if index == 0:
        with pytest.raises(OaPageRequired):
            read_pending_http(worker, base_url=BASE, portal=script())
    else:
        result = read_pending_http(worker, base_url=BASE, portal=script())
        assert result["count"] == (50 if index == 1 else 51)
        assert result["query_evidence"]["complete"] is False
        assert result["query_evidence"]["completionReason"] == "pending_query_page_failed"
    assert len(worker.calls) == index + 2


def test_rendered_manager_rejection_propagates_even_on_anchor():
    worker, frame, source = read_fixture()
    context = {"managerName": "pendingManager", "managerMethod": "getMoreList4SectionContion",
               "params": PARAMS}
    first = payload(rows(50), total=51)
    frame.evaluate.side_effect = [context, first, payload(rows(1, start=51), total=51, page=2),
                                  dict(first, code=403)]
    with pytest.raises(SeeyonReadContractMismatch):
        read_pending_more(worker, base_url=BASE, projection=source)
