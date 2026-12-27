"""Yuque contract with isolated real grants and a mocked downstream boundary."""

import json
import os
from unittest.mock import patch

import pytest

from agentbridge.core import conversation_tool_yuque as yuque
from tests.authorization_fixtures import grant_permissions
from tests.support.native_tool_scenarios import OWNER, SEARCH, READ, workspace

CATALOG = "yuque_document_catalog"
BOOKS = "yuque_public_books_list"
STATUS = "yuque_session_status"
LOGIN = "yuque_session_login"


@pytest.fixture
def binding(tmp_path, monkeypatch):
    key_file = tmp_path / "session.key"
    key_file.write_bytes(os.urandom(32))
    key_file.chmod(0o600)
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(key_file))
    with workspace(tmp_path) as (service, _, endpoint, _, host, token):
        row = dict(subject=OWNER, endpoint=endpoint, run="isolated-run")

        def call(key, args):
            return yuque.execute(service, host, token, row, key, args, "request-id")

        yield service, token, call


def test_discovery_and_execution_obey_current_identity_and_grants(binding):
    service, token, call = binding
    definitions = {d["name"]: d["parameters"] for d in yuque.definitions(service, OWNER, token)}
    assert set(definitions) == {BOOKS, CATALOG, SEARCH, READ, LOGIN, STATUS}
    assert all(schema["additionalProperties"] is False for schema in definitions.values())
    assert definitions[SEARCH]["properties"]["limit"]["maximum"] == 50
    assert definitions[CATALOG]["properties"]["limit"]["maximum"] == 500
    assert definitions[READ]["properties"]["row_offset"]["minimum"] == 0
    assert yuque.definitions(service, "another", token) == []
    assert yuque.definitions(service, OWNER, "missing") == []
    grant_permissions(service.user_grants, OWNER, ["oa.workflow.read"])
    assert yuque.definitions(service, OWNER, token) == []
    with patch.object(service, "invoke") as invoke, patch.object(service, "session_status") as status:
        for key, args in ((SEARCH, {"query": "手册"}), (STATUS, {}), (LOGIN, {})):
            with pytest.raises(PermissionError):
                call(key, args)
        invoke.assert_not_called()
        status.assert_not_called()


def test_registered_schemas_reject_model_control_fields_and_invalid_bounds(binding):
    service, _, call = binding
    with patch.object(service, "invoke") as invoke:
        for key, args in (
            (BOOKS, {"idempotency_key": "model-chosen"}), (SEARCH, {"user_subject": OWNER, "query": "ok"}),
            (SEARCH, {"query": "  "}), (SEARCH, {"query": "x" * 501}), (SEARCH, {"query": "a", "page": True}),
            (SEARCH, {"query": "a", "limit": 51}), (READ, {"document": "a", "row_offset": -1}),
            (READ, {"document": "a", "max_chars": 50001}), (READ, {"document": "a", "max_rows": 1.5}),
            (READ, {}), (CATALOG, {"sort": "unsupported"}), (CATALOG, {"updated_before": "yesterday"}),
            (LOGIN, {"challenge_ttl_seconds": 100}), (STATUS, {"system_id": "oa"}),
        ):
            with pytest.raises(ValueError):
                call(key, args)
        with pytest.raises(PermissionError):
            call("yuque_document_update", {})
        invoke.assert_not_called()


def test_document_and_catalog_projection_retains_location_and_paging_without_private_metadata(binding):
    service, _, call = binding
    book = dict(id="B", name="安装", publicAreaLogin="PRIVATE", login="PRIVATE")
    doc = dict(id="D", title="控制器", book=book, author={"id": "PRIVATE"},
               sourceUrl="https://example.invalid/private?query=PRIVATE", snippet="PRIVATE")
    items = {"items": [doc], "page": 2, "hasMore": True, "count": 1, "publicArea": {"id": "PRIVATE"}}
    text = "章节" * 5000
    detail = dict(
        document=doc, content=text + "\n密码: PRIVATE\nCookie: PRIVATE\nhttps://example.invalid/?x=PRIVATE",
        structure={"outline": [{"level": 1, "text": "安装"}],
                   "sheets": [{"name": "A", "hasMore": True, "rowOffset": 10, "private": "PRIVATE"}]},
        truncated=True, rowOffset=10, maxRows=50,
    )
    with patch.object(service, "invoke", side_effect=[
        {"status": "succeeded", "result": result}
        for result in ({"items": [book]}, items, items, detail)
    ]) as invoke:
        books = call(BOOKS, {})
        catalog = call(CATALOG, {"updated_after": "2026-01-01", "page": 2, "sort": "title_asc"})
        search = call(SEARCH, {"query": "控制器", "page": 2})
        read = call(READ, {"document": "D", "book": "B", "row_offset": 10, "max_rows": 50})
        assert [c.kwargs["capability_name"] for c in invoke.call_args_list] == [
            "yuque.public_books.list", "yuque.document.catalog", "yuque.document.search", "yuque.document.read",
        ]
        assert all(c.kwargs["request_id"] == "request-id" and c.kwargs["user_subject"] == OWNER
                   and c.kwargs["host_run_id"] == "isolated-run" for c in invoke.call_args_list)
    assert "PRIVATE" not in json.dumps([books, catalog, search, read])
    assert books["result"]["items"] == [{"id": "B", "name": "安装"}]
    assert catalog["result"]["hasMore"] and search["result"]["page"] == 2
    result = read["result"]
    assert result["document"] == search["result"]["items"][0]
    assert result["content"].startswith(text) and result["truncated"]
    assert result["structure"]["outline"][0]["text"] == "安装"
    assert result["structure"]["sheets"][0] == {"name": "A", "rowOffset": 10, "hasMore": True}


def test_b08_structured_doc_keeps_layout_and_omits_locations_and_clipped_ocr(binding):
    service, _, call = binding
    raw = dict(document={"id": "7"}, content="图片文字：预留 39 厘米", truncated=True, structure={
        "kind": "document", "linkCount": 1,
        "tables": [{"index": 1, "rowCount": 2, "columnCount": 3, "raw": "PRIVATE"}],
        "images": [{"index": 1, "width": 320, "height": 200, "ocrText": "预留 39 厘米", "url": "PRIVATE"},
                   {"index": 2, "ocrText": "PRIVATE"}],
        "attachments": [{"index": 1, "name": "安装图.pdf", "format": "pdf", "size": 32768,
                         "downloadSupported": True, "downloadUrl": "PRIVATE"}],
        "links": [{"label": "参考资料", "url": "PRIVATE"}],
    })
    with patch.object(service, "invoke", return_value=dict(status="succeeded", result=raw)):
        structure = call(READ, {"document": "7"})["result"]["structure"]
    assert structure["kind"] == "document" and structure["linkCount"] == 1
    assert structure["tables"] == [{"index": 1, "rowCount": 2, "columnCount": 3}]
    assert structure["images"] == [{"index": 1, "width": 320, "height": 200, "ocrText": "预留 39 厘米"}, {"index": 2}]
    assert structure["attachments"] == [{"index": 1, "name": "安装图.pdf", "format": "pdf", "size": 32768,
                                          "downloadSupported": False}]
    assert structure["links"] == [{"label": "参考资料"}]
    assert "PRIVATE" not in json.dumps(structure)


def test_b08_sheet_columns_retain_coverage_but_not_sensitive_values(binding):
    service, _, call = binding
    sheet = dict(name="表格", columns=["设备", "Cookie: PRIVATE", {"url": "PRIVATE"}],
                 columnCount=3, returnedColumns=2, columnsTruncated=True, redactedCells=1, rowOffset=4, hasMore=True)
    raw = dict(document={"id": "8"}, content="续表", structure={"kind": "sheet", "sheets": [sheet]})
    with patch.object(service, "invoke", return_value=dict(status="succeeded", result=raw)):
        structure = call(READ, {"document": "8", "row_offset": 4})["result"]["structure"]
    assert structure["sheets"] == [dict(sheet, columns=["设备", "[已隐藏]"])]


def test_login_and_failures_expose_no_trusted_channel_or_error_details(binding):
    service, _, call = binding
    with patch.object(service, "start_login") as start, patch.object(
            service, "session_status", return_value={"status": "active", "userSubject": "PRIVATE"}) as status:
        assert call(STATUS, {}) == {"status": "active"}
        status.assert_called_once_with(user_subject=OWNER, system_id="yuque")
        assert call(LOGIN, {}) == {"status": "login_required", "nextStep": "登录语雀"}
        start.assert_not_called()
    with patch.object(service, "invoke", side_effect=[
        {"status": "requires_user_action", "error": {"code": "LOGIN_REQUIRED"}, "interaction": "PRIVATE"},
        {"status": "failed", "error": {"message": "PRIVATE"}},
        {"status": "rejected", "error": {"code": "AUTHORIZATION_CHANGED"}},
        {"status": "succeeded", "result": {"searchScope": {"includesPrivateSpaces": True}}},
        {"status": "unknown", "nextAction": "PRIVATE"},
    ]):
        assert call(BOOKS, {}) == {"status": "login_required", "nextStep": "登录语雀"}
        assert call(BOOKS, {}) == {"status": "unavailable"}
        with pytest.raises(PermissionError):
            call(BOOKS, {})
        with pytest.raises(PermissionError):
            call(BOOKS, {})
        with pytest.raises(RuntimeError):
            call(BOOKS, {})


def test_authority_rotation_and_mid_read_revocation_discard_results(binding):
    service, _, call = binding
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="yuque", expected_principal_ref=OWNER)
    session_id = session["session_id"]
    service.sessions.activate(session_id, observed_principal_ref=OWNER)
    active = yuque.pin(service, OWNER)
    service.sessions.touch_activity(session_id)
    assert yuque.pin(service, OWNER) == active

    def expired(**kwargs):
        service.sessions.mark_expired(session_id, "test expiry")
        return {"status": "succeeded", "result": {"items": []}}

    def revoked(**kwargs):
        grant_permissions(service.user_grants, OWNER, [])
        return {"status": "succeeded", "result": {"items": []}}

    with patch.object(service, "invoke", side_effect=expired), pytest.raises(PermissionError):
        call(BOOKS, {})
    assert yuque.pin(service, OWNER) != active
    service.sessions.activate(session_id, observed_principal_ref=OWNER)
    assert yuque.pin(service, OWNER) != active
    with patch.object(service, "invoke", side_effect=revoked), pytest.raises(PermissionError):
        call(BOOKS, {})
