"""Bounded, read-only opinion projections using synthetic OA responses."""
import json
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from agentbridge.adapters.seeyon_central import (
    SeeyonCentralAdapter, SeeyonLoginRequired, SeeyonReadContractMismatch, SeeyonSessionCheckUnavailable,
)
from agentbridge.adapters.seeyon_home import parse_oa_detail
from agentbridge.adapters.seeyon_opinions_http import read_opinions_http
from agentbridge.adapters.seeyon_read_transport import OaIdentityMismatch, OaPageRequired
from tests.test_seeyon_pending_query import payload, rows
from tests.test_seeyon_portal_http import BASE, portal_html, projection, script

AFFAIR = "-9007199254740993"
SUMMARY = "9223372036854775805"
COMMENTS = BASE + "rest/collPC/findSummaryComments"
STAMP = "2026-12-20 12:34"
WEEKLY = "合成周报发送流程"
EFFICIENCY = "合成效能数据"
PAGE = f'<div class="opinion">乙 已阅 {STAMP}</div><p>页面材料</p>'


def summary(body="10", count=1):
    return (
        f'<input id="affairId" value="{AFFAIR}"><input name="summaryId" value="{SUMMARY}">'
        f'<input id="processId" value="-9007199254740995"><input id="bodyType" value="{body}">'
        f'<iframe id="zwIframe" src="/seeyon/content/content.do?method=index&amp;moduleId={SUMMARY}'
        f'&amp;affairId={AFFAIR}"></iframe><script>var replyCounts = "{count}";</script>'
    )


def row(key=1, **changes):
    return {**dict(id=key, moduleId=int(SUMMARY), canView=True, hidden=False, children=[], childrenCount=0,
                   attachList=[], ctype=0, content="", extAtt2I18n="", extAtt1I18n="同意", extAtt3I18n="",
                   escapedContent="", createName="甲", createDateStr=STAMP, other="不可公开"), **changes}


def comments(*items, **changes):
    return {"code": 0, "data": {**dict(currentHasNext="false", forwardHasNext="false",
                                       commentList=list(items), commentSenderList=None), **changes}}


class Reader:
    expected_principal_ref = "Alice"
    request_only = True
    request_checkpoint = {"cookies": [], "origins": []}

    def __init__(self, collection="done", title=EFFICIENCY, *, marker="AlreadyReadByCurrentUser"):
        self.collection, self.title, self.marker = collection, title, marker
        self.full_list = None
        origin = {"done": "listDone", "pending": "listPending", "sent": "listSent"}[collection]
        self.route = (f"collaboration/collaboration.do?method=summary&openFrom={origin}"
                      f"&affairId={AFFAIR}&showTab=true")
        self.summary = {"text": summary()}
        self.comments = {"json": comments(row())}
        self.details = []
        self.ensure_browser = Mock(side_effect=AssertionError("unexpected browser"))
        self.rendered_snapshot = Mock(side_effect=AssertionError("unexpected detail page"))

    def allow_page(self):
        self.ensure_browser = Mock(side_effect=lambda **kw: setattr(self, "request_only", False))
        self.rendered_snapshot = Mock(return_value={"url": BASE + self.route, "html": PAGE})

    def request(self, method, url, **options):
        assert url.startswith(BASE)
        query = parse_qs(urlsplit(url).query)
        response = {"status": 200, "url": url}
        if urlsplit(url).path == "/seeyon/rest/template/myTemplate":
            return {**response, "json": {"code": 0, "data": {"templates": []}}}
        if query.get("method") in (["main"], ["vPortalData"]):
            return {**response, "text": portal_html() if query["method"] == ["main"] else script()}
        if query.get("managerName") == ["sectionManager"]:
            pending = projection(total=2 if self.full_list else 1)
            first = pending["Data"]["rows"][0]["cells"][0]
            first.update(id=AFFAIR, linkURL="/" + self.route, cellContent=self.title)
            if self.marker is not None:
                first["className"] = self.marker
            return {**response, "json": pending}
        if query.get("managerName") == ["pendingManager"]:
            assert method == "POST" and self.full_list
            return {**response, "json": self.full_list}
        if query.get("managerName") == ["colManager"]:
            assert method == "POST"
            assert parse_qs(options["body"])["managerMethod"] == [f"get{self.collection.title()}List"]
            item = dict(affairId=AFFAIR, subject=self.title, category="协同", dealTime=STAMP,
                        startDate=STAMP, currentNodesInfo="审核", startMemberName="不可公开")
            return {**response, "json": dict(data=[item], size=50, page=1, total=1, pages=1)}
        self.details.append((method, url, options))
        if url == BASE + self.route:
            assert method == "GET"
            return {**response, **self.summary}
        assert method == "POST" and url == COMMENTS
        return {**response, **self.comments}

    def opinions(self, **arguments):
        adapter = SeeyonCentralAdapter(base_url=BASE)
        with adapter.capability_scope(self):
            return adapter.invoke_capability("oa.workflow.opinions.list", self, {
                "collection": self.collection, "affair_id": AFFAIR, **arguments,
            })


@pytest.mark.parametrize("title", [EFFICIENCY, "合成普通协同"])
def test_done_projection_matches_rendered_decisions_and_keeps_exact_ids_without_browser(title):
    worker = Reader(title=title)
    worker.summary["text"] = summary(count=3)
    worker.comments["json"] = comments(row(), row(2), row(3, createName="乙", extAtt1I18n="已阅"))
    rendered = f'<div class="opinion">甲 同意 {STAMP}</div>' + PAGE
    assert worker.opinions() == {
        "schema_version": "agentbridge.oa_workflow_opinions.v1", "collection": "done",
        "source_item": dict(affair_id=AFFAIR, title=title, status="审核", date=STAMP, category="协同"),
        "available_count": 2, "has_more": False,
        "count": 2, "items": parse_oa_detail(rendered, base_url=BASE)["workflow"],
        "transport": "central_http_session",
    }
    assert [(m, url) for m, url, _ in worker.details] == [("GET", BASE + worker.route), ("POST", COMMENTS)]
    options = worker.details[1][2]
    assert options["headers"]["Content-Type"] == "application/json;charset=UTF-8"
    assert options["headers"]["X-Requested-With"] == "XMLHttpRequest"
    assert json.loads(options["body"]) == {
        "affairId": AFFAIR, "moduleId": SUMMARY, "forwardMember": "", "hideEmptyContent": "0",
        "isHistory": "false", "page": "1", "pageNo": "1", "pageSize": "500", "queryType": "0",
        "relatedToMe": "0", "replyCounts": "3", "searchByKey": "",
    }


def test_read_pending_weekly_skips_temporary_save_and_sender_note_before_applying_limit():
    worker = Reader("pending", WEEKLY)
    worker.summary["text"] = summary("20", 3)
    worker.comments["json"] = comments(
        row(extAtt1I18n="", extAtt3I18n="暂存待办"),
        row(2, extAtt1I18n="已阅", escapedContent="已阅"), row(3, createName="丙"),
        commentSenderList=[row(4, ctype=-1, extAtt1I18n="", escapedContent="发起人的额外说明")],
    )
    assert worker.opinions(limit=1) == {
        "schema_version": "agentbridge.oa_workflow_opinions.v1", "collection": "pending",
        "source_item": dict(affair_id=AFFAIR, title=WEEKLY, sender="合成申请人", date="2026-10-29 12:00",
                            category="协同", read=True),
        "available_count": 2, "has_more": True,
        "count": 1, "items": [dict(text=f"甲 已阅 {STAMP}", handler="甲", opinion="已阅", time=STAMP)],
        "transport": "central_http_session",
    }
    assert [url for _, url, _ in worker.details] == [BASE + worker.route, COMMENTS]


@pytest.mark.parametrize("state,confirmed", [(1, True), (True, False), ("1", False), (0, False)])
def test_full_pending_list_requires_integer_read_state(state, confirmed):
    worker = Reader("pending", "合成普通协同")
    items = rows(2)
    items[0].update(id=AFFAIR, subject=worker.title, link="/" + worker.route, readState=state)
    worker.full_list = payload(items)
    if not confirmed:
        worker.allow_page()
    result = worker.opinions()
    assert result["transport"] == ("central_http_session" if confirmed else "central_browser_session")
    assert len(worker.details) == (2 if confirmed else 0)
    assert "_read_confirmed" not in result["source_item"]


@pytest.mark.parametrize("collection,title,marker", [
    ("pending", WEEKLY, "ReadDifferFromNotRead"), ("pending", WEEKLY, None),
    ("pending", WEEKLY, ""), ("pending", WEEKLY, "other"),
    ("pending", "补签申请单", "AlreadyReadByCurrentUser"), ("sent", EFFICIENCY, None),
])
def test_unread_or_unsupported_workflows_do_not_request_summary_or_comments(collection, title, marker):
    worker = Reader(collection, title, marker=marker)
    worker.allow_page()
    assert worker.opinions()["transport"] == "central_browser_session"
    worker.rendered_snapshot.assert_called_once()
    assert not worker.details


def test_unbound_session_cannot_use_direct_opinions():
    worker = Reader()
    worker.expected_principal_ref = None
    worker.allow_page()
    assert worker.opinions()["transport"] == "central_browser_session"
    assert not worker.details


@pytest.mark.parametrize("html,payload", [
    (summary(count=11), None), (summary(count=0), None), (summary("20"), None),
    (summary().replace("replyCounts", "unknown"), None),
    (summary(), {}), (summary(), comments()), (summary(), comments(row(), currentHasNext="true")),
    (summary(), comments(row(), forwardHasNext="true")), (summary(), comments(row(hidden=True))),
    (summary(), comments(row(canView=False))), (summary(), comments(row(children=[row(2)], childrenCount=1))),
    (summary(), comments(row(attachList=[{"name": "附件"}]))),
    (summary(), comments(row(extAtt1I18n="其他"))), (summary(), comments(row(escapedContent="额外说明"))),
    (summary(), comments(row(ctype=2))), (summary(), comments(row(createDateStr=STAMP + ":12"))),
    (summary(), comments(row(ctype=False))), (summary(), comments(row(childrenCount=0.0))),
    (summary(), comments(row(), commentSenderList=[
        row(2, ctype=-1, extAtt1I18n="", escapedContent=f"丙 同意 {STAMP}"),
    ])),
    (summary(), comments(row(extAtt1I18n="", extAtt3I18n="暂存待办"))),
    (summary(count=2), comments(row(), row())), (summary(count=2), comments(row(), row(2, hidden=True))),
])
def test_uncertain_or_partial_decisions_discard_entire_projection_and_render(html, payload):
    worker = Reader()
    worker.summary["text"], worker.comments["json"] = html, payload
    worker.allow_page()
    result = worker.opinions(limit=1)
    assert result["transport"] == "central_browser_session"
    assert result["items"] == [dict(text=f"乙 已阅 {STAMP}", handler="乙", opinion="已阅", time=STAMP)]
    assert len(worker.details) == (1 if payload is None else 2)
    worker.ensure_browser.assert_called_once_with(state=worker.request_checkpoint)
    worker.rendered_snapshot.assert_called_once()


@pytest.mark.parametrize("where,override,error", [
    ("summary", {"status": 403}, SeeyonReadContractMismatch),
    ("summary", {"url": BASE + "collaboration/collaboration.do?method=summary"}, SeeyonReadContractMismatch),
    ("summary", {"text": summary().replace(AFFAIR, "-9007199254740992")}, SeeyonReadContractMismatch),
    ("summary", {"text": summary() + '<input id="affairId" value="123">'}, SeeyonReadContractMismatch),
    ("summary", {"text": summary().replace("moduleId=" + SUMMARY, "moduleId=1")}, SeeyonReadContractMismatch),
    ("comments", {"status": 403}, SeeyonReadContractMismatch),
    ("comments", {"status": 401}, SeeyonLoginRequired),
    ("comments", {"status": 503}, SeeyonSessionCheckUnavailable),
    ("comments", {"url": COMMENTS + "?other=1"}, SeeyonReadContractMismatch),
    ("comments", {"json": {"code": 403}}, SeeyonReadContractMismatch),
    ("comments", {"json": {**comments(row()), "code": False}}, SeeyonReadContractMismatch),
    ("comments", {"json": comments(row(), success=False)}, SeeyonReadContractMismatch),
    ("comments", {"json": comments(row(moduleId=int(SUMMARY) + 1))}, SeeyonReadContractMismatch),
])
def test_rejections_identity_conflicts_and_transient_failures_never_promote_or_retry(where, override, error):
    worker = Reader()
    getattr(worker, where).update(override)
    with pytest.raises(error):
        worker.opinions()
    assert len(worker.details) == (1 if where == "summary" else 2)


def test_account_and_collection_membership_are_required_before_summary():
    worker = Reader("pending", WEEKLY)
    worker.expected_principal_ref = "Bob"
    with pytest.raises(OaIdentityMismatch):
        worker.opinions()
    worker.expected_principal_ref = "Alice"
    with pytest.raises(SeeyonReadContractMismatch):
        worker.opinions(affair_id="-9007199254740992")
    assert not worker.details


def test_duplicate_current_rows_do_not_select_a_workflow():
    adapter = SeeyonCentralAdapter(base_url=BASE)
    worker = Reader()
    source = dict(affair_id=AFFAIR, title=EFFICIENCY, href=BASE + worker.route)
    adapter._fetch_workflow_collection = Mock(return_value={"items": [source, source.copy()]})
    with pytest.raises(SeeyonReadContractMismatch):
        adapter.list_workflow_opinions(worker, arguments={"collection": "done", "affair_id": AFFAIR})
    assert not worker.details


@pytest.mark.parametrize("old,new", [
    ("oa.example.test", "other.example.test"), (AFFAIR, "-9007199254740992"),
    ("listDone", "listPending"), ("showTab=true", "showTab=true&affairId=" + AFFAIR),
    ("summary", "view"), ("showTab=true", "showTab=true#extra"),
])
def test_unregistered_or_ambiguous_routes_never_issue_a_request(old, new):
    worker = Reader()
    source = dict(title=EFFICIENCY, category="协同", affair_id=AFFAIR, href=(BASE + worker.route).replace(old, new))
    with pytest.raises(OaPageRequired):
        read_opinions_http(worker, base_url=BASE, collection="done", source=source)
    assert not worker.details


@pytest.mark.parametrize("approval", [True, False])
def test_approval_materials_and_full_detail_keep_rendered_source(approval):
    worker = Reader("pending", WEEKLY)
    worker.allow_page()
    adapter = SeeyonCentralAdapter(base_url=BASE)
    args = {"collection": "pending", "affair_id": AFFAIR}
    with adapter.capability_scope(worker):
        if approval:
            source, detail = adapter.resolve_workflow_detail(worker, **args)
            assert source["affair_id"] == AFFAIR
            assert detail["_trusted_materials"]["opinions"] == [{"text": f"乙 已阅 {STAMP}"}]
            assert "页面材料" in detail["_trusted_materials"]["text"]
        else:
            result = adapter.invoke_capability("oa.workflow.detail.get", worker, args)
            assert "页面材料" in result["detail"]["text"]
            assert result["transport"] == "central_browser_session"
    worker.rendered_snapshot.assert_called_once()
    assert not worker.details
