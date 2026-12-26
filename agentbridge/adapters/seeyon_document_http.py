"""Fixed Seeyon document-list contract shared by lookup and download revalidation."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import time
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from agentbridge.adapters.base import AdapterLoginRequired
from agentbridge.adapters.seeyon_read_transport import OaPageRequired, _read, rejected_payload
from agentbridge.browser.read_budget import check_read_deadline, remaining_ms


class SeeyonDocumentContractMismatch(RuntimeError):
    pass


class SeeyonDocumentAccessDenied(RuntimeError):
    pass


_ACL_KEYS = ("all", "list", "read", "add", "edit", "del", "lend", "openToZone", "print", "download")
_ID = re.compile(r"-?[0-9]{1,20}")
_PAGE_SIZE = 50
_MAX_PAGES = 20


@dataclass(frozen=True)
class DocumentFolder:
    base_url: str
    resource_id: str
    fr_type: str
    frame: object | None = None
    library_id: str | None = None
    permissions: dict | None = None


def _request(worker, base_url, method, args):
    if method not in {"getTreeNodesForDocIndex", "getRightNewAclInfo", "getRightNewListData"}:
        raise ValueError("Unknown OA document read")
    route = urlencode({"method": "ajaxAction", "managerName": "docHierarchyManager",
                       "rnd": str(time.time_ns() / 1e19)})
    body = urlencode({"managerMethod": method, "arguments": json.dumps(
        args, ensure_ascii=False, separators=(",", ":"))})
    result = _read(worker, urljoin(base_url, "ajax.do?" + route), body=body).get("json")
    if rejected_payload(result):
        raise SeeyonDocumentAccessDenied("OA rejected the document read")
    if not isinstance(result, list if method == "getTreeNodesForDocIndex" else dict):
        raise OaPageRequired("OA document read requires the document center")
    return result


def _folder(worker, base_url, rows, label, *, parent=None):
    matches = []
    for row in rows:
        doc = row.get("docResource") if isinstance(row, dict) else None
        if isinstance(doc, dict) and doc.get("frName") == label and doc.get("isFolder") is True:
            matches.append(doc)
    if len(matches) != 1:
        raise SeeyonDocumentAccessDenied("OA certificate folder is absent or ambiguous")
    doc = matches[0]
    resource, library, kind = doc.get("id"), doc.get("docLibId"), doc.get("frType")
    if (not isinstance(resource, str) or not _ID.fullmatch(resource)
            or not isinstance(library, str) or not _ID.fullmatch(library)
            or kind != ("31" if parent else "41")):
        raise OaPageRequired("OA document folder contract changed")
    if parent and (doc.get("parentFrId") != parent.resource_id or library != parent.library_id):
        raise SeeyonDocumentAccessDenied("OA certificate directory binding changed")
    acl = _request(worker, base_url, "getRightNewAclInfo", [{
        "frType": kind, "resId": resource, "docLibId": library, "docLibType": "2",
        "isShareAndBorrowRoot": "false", "projectTypeId": "null",
    }])
    binding = acl.get("parent")
    if (not isinstance(binding, dict) or binding.get("id") != resource or binding.get("frName") != label
            or acl.get("docLibId") != library or binding.get("docLibId", library) != library):
        raise SeeyonDocumentAccessDenied("OA document permissions refer to a different directory")
    if (acl.get("entranceType") != 5 or acl.get("projectTypeId") != "0"
            or any(type(acl.get(key + "Acl")) is not bool for key in _ACL_KEYS)):
        raise OaPageRequired("OA document permission contract changed")
    # The unit library is a virtual root with no content access of its own.
    if parent and not (acl["listAcl"] and acl["readAcl"]):
        raise SeeyonDocumentAccessDenied("OA certificate folder is not readable")
    permissions = {key: str(acl[key + "Acl"]).lower() for key in _ACL_KEYS}
    return DocumentFolder(base_url, resource, kind, library_id=library, permissions=permissions)


def certificate_folders(worker, base_url, *, path, labels):
    """Resolve the fixed path once for this search using only live directory permissions."""
    roots = _request(worker, base_url, "getTreeNodesForDocIndex", [{"id": "30000", "isLibRoot": "true"}])
    folder = _folder(worker, base_url, roots, path[0])
    for label in path[1:]:
        folder = _folder(worker, base_url, _pages(worker, folder), label, parent=folder)
    children = _pages(worker, folder)
    return {label: _folder(worker, base_url, children, label, parent=folder) for label in labels}


def _pages(worker, folder, query=None, *, first=None):
    selectors = {"entranceType": "5", "isShareAndBorrowRoot": "false", "frType": folder.fr_type,
                 "resId": folder.resource_id, **(folder.permissions or {}), "projectTypeId": "0",
                 "isSearch": "false", "searchType": ""}
    if query is not None:
        selectors.update(isSearch="true", searchCondition="frName", searchValue1=query,
                         searchValue2="", searchType="1")
    rows, seen = [], set()
    total = None
    for number in range(1, _MAX_PAGES + 1):
        if number == 1 and first is not None:
            payload = first
        else:
            payload = _request(worker, folder.base_url, "getRightNewListData",
                               [{"page": number, "size": _PAGE_SIZE}, selectors])
        data = _list_page(payload, size=_PAGE_SIZE, page=number)
        if (total is not None and total != payload["total"]) or payload["pages"] > _MAX_PAGES:
            raise SeeyonDocumentContractMismatch("OA document search changed or exceeded its page limit")
        total = payload["total"]
        for row in data:
            doc = row.get("docResource") if isinstance(row, dict) else None
            if not isinstance(doc, dict):
                raise SeeyonDocumentContractMismatch("OA document row changed")
            identifier = str(doc.get("id") or "")
            if not _ID.fullmatch(identifier) or identifier in seen:
                raise SeeyonDocumentContractMismatch("OA document row identity changed")
            seen.add(identifier)
            if query is not None and (doc.get("parentFrId") != folder.resource_id
                    or (folder.library_id is not None and doc.get("docLibId") != folder.library_id)):
                raise SeeyonDocumentAccessDenied("OA document row belongs to another directory")
            rows.append(row)
        if number >= payload["pages"]:
            return rows
    raise SeeyonDocumentContractMismatch("OA certificate search was incomplete")


def _is_same_origin(url, base_url):
    parsed, expected = urlsplit(url), urlsplit(base_url)
    return (parsed.scheme, parsed.netloc) == (expected.scheme, expected.netloc)


def _list_request(request, base_url, folder, query):
    """Identify a fresh, first-page list request without accepting a different folder or term."""
    if request.method != "POST" or not _is_same_origin(request.url, base_url):
        return None
    url = urlsplit(request.url)
    if url.path != urlsplit(urljoin(base_url, "ajax.do")).path:
        return None
    route = parse_qs(url.query, keep_blank_values=True)
    if route.get("method") != ["ajaxAction"] or route.get("managerName") != ["docHierarchyManager"]:
        return None
    form = parse_qs(request.post_data or "", keep_blank_values=True)
    if form.get("managerMethod") != ["getRightNewListData"] or len(form.get("arguments", [])) != 1:
        return None
    args = json.loads(form["arguments"][0])
    if (not isinstance(args, list) or len(args) != 2 or not all(isinstance(arg, dict) for arg in args)):
        return None
    page, filters = args
    if (type(page.get("page")) is not int or page["page"] != 1
            or type(page.get("size")) is not int or page["size"] != _PAGE_SIZE):
        return None
    frame = request.frame
    if not _is_same_origin(frame.url, base_url):
        return None
    resource_id, fr_type = str(filters.get("resId", "")), str(filters.get("frType", ""))
    if (not _ID.fullmatch(resource_id) or fr_type != "31" or filters.get("entranceType") != "5"
            or filters.get("projectTypeId") != "0" or filters.get("isShareAndBorrowRoot") != "false"
            or any(filters.get(key) not in ("true", "false") for key in _ACL_KEYS)):
        return None
    if folder is None:
        if filters.get("isSearch") not in (None, False, "false") or filters.get("searchValue1"):
            return None
    elif (frame is not folder.frame or resource_id != folder.resource_id or fr_type != folder.fr_type
          or filters.get("isSearch") != "true" or filters.get("searchCondition") != "frName"
          or filters.get("searchValue1") != query or filters.get("searchValue2") != ""
          or filters.get("searchType") != "1"):
        return None
    return DocumentFolder(base_url, resource_id, fr_type, frame, permissions={key: filters[key] for key in _ACL_KEYS})


def _list_page(payload, *, size, page=1):
    if rejected_payload(payload):
        raise SeeyonDocumentAccessDenied("OA rejected the document list")
    if (not isinstance(payload, dict) or not isinstance(payload.get("data"), list)
            or any(type(payload.get(key)) is not int for key in ("total", "pages", "page", "size"))):
        raise SeeyonDocumentContractMismatch("OA document list returned invalid data")
    total, pages, data = payload["total"], payload["pages"], payload["data"]
    if (payload["page"] != page or payload["size"] != size or total < 0
            or (total and (pages != (total + size - 1) // size or page > pages))
            or (not total and (pages not in (0, 1) or page != 1))
            or len(data) != min(size, max(0, total - (page - 1) * size))):
        raise SeeyonDocumentContractMismatch("OA document list pagination changed")
    return data


def _granted(value):
    return value is True or value == "true" or type(value) is int and value == 1


def _document_rows(data):
    """Keep long IDs intact and mirror the original visible-file projection."""
    rows = []
    for item in data:
        doc = item["docResource"]
        if type(doc.get("isFolder")) is not bool:
            raise SeeyonDocumentContractMismatch("OA document file type changed")
        if doc["isFolder"]:
            continue
        rows.append({
            "resource_id": str(doc.get("id") or item.get("id") or ""),
            "source_id": str(doc.get("sourceId") or ""),
            "filename": str(doc.get("frName") or item.get("frName") or "").strip(),
            "display_size": str(item.get("frSize") or doc.get("frSize") or "").strip(),
            "create_date": str(item.get("createDate") or doc.get("createTime") or ""),
            "version": str(item.get("vForDocDownload") or doc.get("vForDocDownload") or ""),
            "mime_type_id": str(doc.get("mimeTypeId") or item.get("mimeTypeId") or ""),
            "secret_level": str(doc.get("secretLevel") or ""),
            "read_acl": _granted(item.get("readAcl")),
            "download_acl": _granted(item.get("downloadAcl")),
            "is_upload_file": _granted(item.get("isUploadFile")),
        })
    return rows


def observe_document_list(context, base_url, trigger, *, folder=None, query=None, deadline=None):
    """Pair the current click with both request events, including for repeated terms.

    A response listener alone can accept a delayed response from an earlier click.
    Wait for completion too, so the same deadline covers reading the response body.
    """
    from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout

    current = {}

    def started(request):
        try:
            match = _list_request(request, base_url, folder, query)
        except (Error, TypeError, ValueError):
            return
        if match is not None:
            current[request] = match

    context.on("request", started)
    try:
        with context.expect_event("requestfinished", predicate=lambda request: request in current,
                                  timeout=remaining_ms(15000, deadline=deadline)) as finished:
            trigger()
    except PlaywrightTimeout:
        check_read_deadline(deadline=deadline)
        raise SeeyonDocumentContractMismatch("OA document list request did not complete in time") from None
    finally:
        context.remove_listener("request", started)
    check_read_deadline(deadline=deadline)
    request = finished.value
    if len(current) != 1:
        raise SeeyonDocumentContractMismatch("OA document list request was ambiguous")
    observed = current[request]
    response = request.response()
    if response is None or response.url != request.url:
        raise SeeyonDocumentContractMismatch("OA document list response did not match the request")
    if response.status == 401:
        raise AdapterLoginRequired("the central OA session expired during document search")
    if response.status != 200:
        raise SeeyonDocumentContractMismatch("OA document list request failed")
    try:
        payload = json.loads(response.body())
    except (Error, ValueError):
        raise SeeyonDocumentContractMismatch("OA document list returned an invalid response") from None
    _list_page(payload, size=_PAGE_SIZE)
    if observed.permissions["list"] != "true" or observed.permissions["read"] != "true":
        raise SeeyonDocumentAccessDenied("OA certificate folder is not readable")
    return observed, payload


def search_documents(worker, folder, query):
    first = None
    if folder.frame is not None:
        frame = folder.frame
        if not _is_same_origin(frame.url, folder.base_url):
            raise SeeyonDocumentContractMismatch("OA certificate folder origin changed")
        frame.locator("#frName").first.fill(query, timeout=remaining_ms(5000))
        button = frame.locator("a.syIcon.sy-search.seary-bar-btn").first
        folder, first = observe_document_list(
            frame.page, folder.base_url, lambda: button.click(timeout=remaining_ms(5000)),
            folder=folder, query=query,
        )
    return _document_rows(_pages(worker, folder, query, first=first))
