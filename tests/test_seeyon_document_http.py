"""Isolated OA directory and browser event fixtures. No browser or OA account."""
from contextlib import contextmanager
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode

import pytest

from agentbridge.adapters import seeyon_documents as documents
from agentbridge.adapters.seeyon_document_http import (
    DocumentFolder, SeeyonDocumentAccessDenied, SeeyonDocumentContractMismatch,
    _list_page, observe_document_list, search_documents,
)
from agentbridge.adapters.seeyon_read_transport import OaPageRequired
from agentbridge.browser.read_budget import ReadBudgetExceeded, read_deadline_scope


BASE = "https://oa.example.test/seeyon/"
AJAX = BASE + "ajax.do?method=ajaxAction&managerName=docHierarchyManager&rnd=0.123"
LABELS = ["单位文档", "知识产权文档", "02集团-证书扫描件", "1-专利证书扫描件", "2-著作权证书扫描件"]
ACL = {"all": False, "list": True, "read": True, "add": False, "edit": False, "del": False,
       "lend": True, "openToZone": False, "print": True, "download": True}


def folder(number):
    return {"docResource": {"id": str(number), "docLibId": "999", "isFolder": True,
                            "parentFrId": str(min(3, number - 1)), "frName": LABELS[number - 1],
                            "frType": "41" if number == 1 else "31"}}


def file(name="测试证书.pdf", identifier="9007199254740993", parent="4", **flags):
    return {"docResource": {"id": identifier, "docLibId": "999", "parentFrId": parent,
                            "isFolder": False, "frName": name, "sourceId": "-9007199254740995",
                            "mimeTypeId": "22", "frSize": "1 MB", "secretLevel": None},
            "createDate": "2026-12-01", "vForDocDownload": "v1", "readAcl": True,
            "downloadAcl": True, "isUploadFile": True, **flags}


def page(rows, *, number=1, total=None):
    total = len(rows) if total is None else total
    return {"page": number, "size": 50, "total": total, "pages": (total + 49) // 50, "data": rows}


def test_rejected_document_page_is_never_an_empty_folder():
    with pytest.raises(SeeyonDocumentAccessDenied):
        _list_page(dict(page([]), success=False), size=50)


class FixtureWorker:
    request_only = True

    def __init__(self):
        self.calls = []
        self.children = {"1": [folder(2)], "2": [folder(3)], "3": [folder(4), folder(5)]}
        self.permissions = {}
        self.results = {"4": [file()], "5": []}

    def request(self, method, url, *, headers, body, timeout_seconds):
        assert method == "POST" and url.startswith(AJAX.split("rnd=")[0])
        form = parse_qs(body)
        operation = form["managerMethod"][0]
        args = json.loads(form["arguments"][0])
        self.calls.append((operation, args))
        if operation == "getTreeNodesForDocIndex":
            assert args == [{"id": "30000", "isLibRoot": "true"}]
            result = [folder(1)]
        elif operation == "getRightNewAclInfo":
            resource = args[0]["resId"]
            doc = folder(int(resource))["docResource"]
            assert args == [{"resId": resource, "docLibId": "999", "frType": doc["frType"],
                             "projectTypeId": "null", "docLibType": "2", "isShareAndBorrowRoot": "false"}]
            result = {"parent": doc, "docLibId": "999", "entranceType": 5, "projectTypeId": "0",
                      **{key + "Acl": value and resource != "1" for key, value in ACL.items()},
                      **self.permissions.get(resource, {})}
        else:
            assert operation == "getRightNewListData"
            paging, params = args
            assert paging["size"] == 50
            resource = params["resId"]
            for key, value in ACL.items():
                assert params[key] == str(value and resource != "1").lower()
            if resource in self.children:
                assert params["isSearch"] == "false" and params["searchType"] == ""
                assert not any(key.startswith("searchValue") for key in params)
                data = self.children[resource]
            else:
                assert (params["isSearch"], params["searchType"], params["searchCondition"],
                        params["searchValue2"]) == ("true", "1", "frName", "")
                data = self.results[resource]
            number = paging["page"]
            result = page(data[(number - 1) * 50:number * 50], number=number, total=len(data))
        return {"url": url, "status": 200, "json": result}

    def search(self, **arguments):
        return documents.search_certificate_documents(self, base_url=BASE, arguments=arguments or {"name": "测试证书"})


def test_direct_hierarchy_shares_only_current_path_and_keeps_permissions_and_long_ids():
    worker = FixtureWorker()
    worker.results["4"].extend([file(identifier="17", downloadAcl=False),
                                 file(identifier="18", isUploadFile=False), file(identifier="19", readAcl=False)])
    result = worker.search()
    assert result["count"] == 1 and result["inaccessible_count"] == 3
    reference = result["items"][0]["_download_reference"]
    assert reference["resource_id"] == "9007199254740993" and reference["source_id"] == "-9007199254740995"
    assert reference["create_date"] == "2026-12-01" and reference["version"] == "v1"
    assert len(worker.calls) == 11
    worker.results["4"] = []
    assert worker.search()["unmatched_queries"] == ["测试证书"]
    assert len(worker.calls) == 22


def test_versioned_terms_page_with_the_same_filter_and_skip_patents():
    worker = FixtureWorker()
    worker.results["5"] = [file("系统甲V1.0.pdf", str(n), "5") for n in range(1, 51)]
    worker.results["5"].append(file("系统甲V2.0.pdf", "51", "5"))
    result = worker.search(names=["系统甲V1.0", "系统甲V2.0"])
    assert result["matched_queries"] == ["系统甲V1.0", "系统甲V2.0"]
    assert [args[-1]["searchValue1"] for _, args in worker.calls if "searchValue1" in args[-1]] == ["系统甲"] * 2
    assert [args[0]["resId"] for operation, args in worker.calls if operation == "getRightNewAclInfo"] == ["1", "2", "3", "5"]


@pytest.mark.parametrize("change", [
    lambda worker: worker.permissions.update({"2": {"listAcl": False}}),
    lambda worker: worker.permissions.update({"4": {"readAcl": False}}),
    lambda worker: worker.permissions.update({"4": {"docLibId": "42"}}),
    lambda worker: worker.permissions.update({"4": {"parent": folder(5)["docResource"]}}),
    lambda worker: worker.children["2"][0]["docResource"].update(parentFrId="1"),
    lambda worker: worker.children["3"].append({"docResource": {**folder(4)["docResource"], "id": "44"}}),
    lambda worker: worker.results["4"][0]["docResource"].update(parentFrId="5"),
    lambda worker: worker.results["4"][0]["docResource"].update(docLibId="42"),
])
def test_changed_binding_and_denial_are_not_page_fallbacks(change):
    worker = FixtureWorker()
    change(worker)
    with pytest.raises(SeeyonDocumentAccessDenied):
        worker.search()


def test_changed_acl_contract_and_expired_budget():
    worker = FixtureWorker()
    with pytest.raises(ReadBudgetExceeded), read_deadline_scope(0):
        worker.search()
    assert not worker.calls
    worker.permissions["3"] = {"listAcl": "false"}
    with pytest.raises(OaPageRequired):
        worker.search()


@pytest.mark.parametrize("bad", ["duplicate", "page", "total", "oversize"])
def test_incomplete_pages_never_become_empty_results_or_downloads(bad):
    worker = FixtureWorker()
    worker.results["4"] = [file(identifier=str(n)) for n in range(1, 52)]
    original = worker.request

    def change(*args, **kwargs):
        result = original(*args, **kwargs)
        payload = result["json"]
        if isinstance(payload, dict) and payload.get("page") == 2:
            if bad == "duplicate":
                payload["data"][0]["docResource"]["id"] = "1"
            elif bad == "oversize":
                payload.update(total=1001, pages=21)
            else:
                payload[bad] += 1
        return result

    worker.request = change
    with pytest.raises(SeeyonDocumentContractMismatch):
        worker.search()


class DocumentPage:
    """Deliver an arbitrary mix of fresh and late request events around a UI click."""
    def __init__(self):
        self.frame = Mock(url=BASE + "doc.do?method=docIndex", page=self)
        self.frame.locator.return_value.first.click.side_effect = self.click
        self.pending = None
        self.stale = self.request([file()])
        self.rows = []

    def request(self, rows, *, term="测试证书", parent="4", endpoint=AJAX, frame=None, number=1):
        params = {"entranceType": "5", "isShareAndBorrowRoot": "false", "resId": parent,
                  "frType": "31", "projectTypeId": "0", "isSearch": "true", "searchType": "1",
                  "searchCondition": "frName", "searchValue1": term, "searchValue2": "",
                  **{name: str(value).lower() for name, value in ACL.items()}}
        if term is None:
            params.update(isSearch="false", searchType="", searchValue1="")
        form = urlencode({"managerMethod": "getRightNewListData",
                          "arguments": json.dumps([{"page": number, "size": 50}, params])})
        request = Mock(method="POST", url=endpoint, frame=frame or self.frame, post_data=form)
        request.response.return_value = Mock(url=endpoint, status=200)
        request.response.return_value.body.return_value = json.dumps(page(rows)).encode()
        return request

    def on(self, event, listener):
        assert event == "request" and self.pending is None
        self.pending = listener

    def remove_listener(self, event, listener):
        assert event == "request" and listener is self.pending
        self.pending = None

    @contextmanager
    def expect_event(self, event, *, predicate, timeout):
        assert event == "requestfinished" and 0 < timeout <= 15000
        self.accept = predicate
        self.finished = SimpleNamespace(value=None)
        yield self.finished
        if not self.finished.value:
            from playwright.sync_api import TimeoutError
            raise TimeoutError("synthetic timeout")

    def click(self, **kwargs):
        assert not self.accept(self.stale)
        for stale in (self.request([], parent="5"), self.request([], term="旧检索"),
                      self.request([], endpoint=AJAX.replace("oa.", "foreign.")),
                      self.request([], frame=Mock(url=self.frame.url)), self.request([], number=2)):
            self.pending(stale)
            assert not self.accept(stale)
        if self.rows is not None:
            current = self.request(self.rows)
            self.pending(current)
            assert self.accept(current)
            self.finished.value = self.stale = current


def test_browser_fallback_pairs_the_exact_fresh_request_including_empty_or_repeated_results():
    page_fixture = DocumentPage()

    def open_folder():
        request = page_fixture.request([file()], term=None)
        page_fixture.pending(request)
        assert page_fixture.accept(request)
        page_fixture.finished.value = request

    folder, _ = observe_document_list(page_fixture, BASE, open_folder)
    assert folder.resource_id == "4"
    for page_fixture.rows in ([file()], [], [], [file()]):
        result = search_documents(object(), folder, "测试证书")
        assert len(result) == len(page_fixture.rows)
        assert page_fixture.pending is None
    page_fixture.rows = None
    with pytest.raises(SeeyonDocumentContractMismatch, match="did not complete"):
        search_documents(object(), folder, "测试证书")
    assert page_fixture.pending is None
    page_fixture.frame.evaluate.assert_not_called()


def test_download_rechecks_the_exact_folder_and_never_audits_an_empty_or_revoked_result():
    reference = FixtureWorker().search()["items"][0]["_download_reference"]
    page_fixture = DocumentPage()
    folder = DocumentFolder(BASE, "4", "31", page_fixture.frame)
    original = page_fixture.request
    page_fixture.request = lambda rows, **kwargs: original(rows, **{"term": "测试证书.pdf", **kwargs})
    worker = Mock()
    with patch.object(documents, "_open_certificate_category", return_value=folder):
        for page_fixture.rows in ([], [file(downloadAcl=False)], [file(vForDocDownload="changed")]):
            with pytest.raises(SeeyonDocumentAccessDenied):
                documents.fetch_certificate_document(worker, base_url=BASE, reference=reference)
    page_fixture.frame.evaluate.assert_not_called()
    worker.request_bytes.assert_not_called()


def test_browser_download_verifies_security_then_audits_once_before_fetch():
    reference = FixtureWorker().search()["items"][0]["_download_reference"]
    page_fixture = DocumentPage()
    page_fixture.rows = [file()]
    folder = DocumentFolder(BASE, "4", "31", page_fixture.frame)
    original = page_fixture.request
    page_fixture.request = lambda rows, **kwargs: original(rows, **{"term": "测试证书.pdf", **kwargs})
    page_fixture.frame.evaluate.side_effect = [{"available": True}, True, ""]
    worker = Mock()
    worker.request_bytes.return_value = {"status": 200, "content_type": "application/pdf", "body": b"%PDF-fixture"}
    with patch.object(documents, "_open_certificate_category", return_value=folder):
        result = documents.fetch_certificate_document(worker, base_url=BASE, reference=reference)
    assert result["body"] == b"%PDF-fixture"
    checks = page_fixture.frame.evaluate.call_args_list
    assert len(checks) == 3 and "checkUserSecretLevel" in checks[0].args[0]
    assert "ajaxRecordOptionLog" in checks[1].args[0]
    assert checks[0].args[1] == checks[1].args[1] == reference["resource_id"]
    worker.request_bytes.assert_called_once()
