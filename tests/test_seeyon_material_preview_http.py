"""Synthetic attachment previews across HTTP-to-page promotion."""
from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from agentbridge.adapters.seeyon_central import (
    SeeyonCentralAdapter, SeeyonLoginRequired, SeeyonReadContractMismatch,
)
from agentbridge.adapters.seeyon_material_preview import (
    MaterialPreviewError, fetch_current_material, material_references,
)
from agentbridge.adapters.seeyon_read_transport import OaIdentityMismatch
from tests.test_material_previews import BASE, IMAGE, PNG
from tests.test_seeyon_pending_query import payload, rows
from tests.test_seeyon_portal_http import Reader, portal_html, projection, script


TEMPLATES = {"code": 0, "data": {"templates": []}}
HTML = f'<p><img src="{IMAGE}" alt="图示"></p>'
EXPECTED = material_references(rendered_html=HTML, base_url=BASE)[0]["public"]


def preview(*after, first=None):
    adapter = SeeyonCentralAdapter(base_url=BASE)
    worker = Reader(portal_html(), script(), TEMPLATES, first or projection(), *after)
    worker.ensure_browser.side_effect = lambda: setattr(worker, "request_only", False)
    worker.rendered_snapshot = Mock(return_value={"html": HTML})
    worker.goto = Mock(side_effect=AssertionError("unexpected home navigation"))
    worker.fork_page = Mock(side_effect=AssertionError("unexpected fallback"))
    worker.request_bytes = Mock(side_effect=lambda method, url, **kwargs: {
        "status": 200, "url": url, "content_type": "image/png", "body": PNG,
    })

    def fetch():
        with adapter.capability_scope(worker):
            assert adapter.probe_business_draft_session(worker)["observed_principal_ref"] == "Alice"
            return fetch_current_material(adapter, worker, affair_id="1", expected=EXPECTED)
    return adapter, worker, fetch


def test_http_recheck_keeps_both_fresh_details_and_avoids_home_navigation():
    _, worker, fetch = preview(portal_html(), script(), projection())
    assert fetch() == {"body": PNG, "contentType": "image/png"}
    assert [call[1] for call in worker.calls[4:]] == ["/seeyon/main.do", "/seeyon/main.do", "/seeyon/ajax.do"]
    worker.ensure_browser.assert_called_once()
    assert worker.rendered_snapshot.call_count == 2
    worker.request_bytes.assert_called_once()
    worker.goto.assert_not_called()
    worker.fork_page.assert_not_called()


def test_conflicting_initial_projection_stops_before_browser_or_download():
    home = projection(2)
    home["Data"]["rows"][1] = home["Data"]["rows"][0]
    _, worker, fetch = preview(first=home)
    with pytest.raises(SeeyonReadContractMismatch):
        fetch()
    worker.ensure_browser.assert_not_called()
    worker.request_bytes.assert_not_called()


@pytest.mark.parametrize("after,error", [
    ((portal_html(), script(name="Bob")), OaIdentityMismatch),
    ((portal_html(), script(), 401), SeeyonLoginRequired),
    ((portal_html(), script(), 403), SeeyonReadContractMismatch),
    ((portal_html(), script(), {"success": False, **projection()}), SeeyonReadContractMismatch),
    ((portal_html(), script(), projection(0)), MaterialPreviewError),
    ((portal_html(), script(), projection(total=51), payload(rows(50), total=51),
      payload(rows(1, start=51), total=51, page=2), payload(rows(50, start=2), total=51)),
     SeeyonReadContractMismatch),
])
def test_conflicting_or_incomplete_evidence_never_returns_download_or_falls_back(after, error):
    _, worker, fetch = preview(*after)
    with pytest.raises(error):
        fetch()
    worker.rendered_snapshot.assert_called_once()
    worker.request_bytes.assert_called_once()
    worker.fork_page.assert_not_called()


def test_post_download_reference_must_still_be_exposed_by_new_server_document():
    _, worker, fetch = preview(portal_html(), script(), projection())
    worker.rendered_snapshot.side_effect = [{"html": HTML}, {"html": HTML.replace("123", "999")}]
    with pytest.raises(MaterialPreviewError) as caught:
        fetch()
    assert caught.value.code == "MATERIAL_SOURCE_CHANGED"
    assert worker.rendered_snapshot.call_count == 2
    worker.request_bytes.assert_called_once()


def test_local_account_binding_cannot_be_removed_during_download():
    _, worker, fetch = preview()
    download = worker.request_bytes.side_effect

    def replace(*args, **kwargs):
        worker.expected_principal_ref = None
        return download(*args, **kwargs)
    worker.request_bytes.side_effect = replace
    with pytest.raises(OaIdentityMismatch):
        fetch()
    assert len(worker.calls) == 4
    worker.fork_page.assert_not_called()


@pytest.mark.parametrize("account,error", [
    ("Alice", None), ("Bob", OaIdentityMismatch), ("", MaterialPreviewError),
])
def test_unsupported_portal_falls_back_to_an_isolated_verified_page(account, error):
    adapter, worker, fetch = preview("<html>unsupported portal</html>")
    reader = Reader(TEMPLATES, projection())
    reader.request_only = False
    reader.goto = Mock()
    reader.page_title = f"OA, {account}, 您好" if account else "OA"
    adapter._discover_pending_section_url = Mock(return_value=BASE + "ajax.do")
    closed = Mock()

    @contextmanager
    def fork():
        try:
            yield reader
        finally:
            closed()

    worker.fork_page.side_effect = fork
    if error:
        with pytest.raises(error):
            fetch()
        adapter._discover_pending_section_url.assert_not_called()
        worker.rendered_snapshot.assert_called_once()
    else:
        assert fetch()["body"] == PNG
        adapter._discover_pending_section_url.assert_called_once_with(reader)
        assert worker.rendered_snapshot.call_count == 2
    closed.assert_called_once()
    reader.goto.assert_called_once()
    worker.goto.assert_not_called()
    worker.request_bytes.assert_called_once()


def test_unbound_preview_uses_original_browser_route():
    adapter, worker, fetch = preview(projection())
    worker.expected_principal_ref = None
    adapter._discover_pending_section_url = Mock(return_value=BASE + "ajax.do")
    assert fetch()["body"] == PNG
    adapter._discover_pending_section_url.assert_called_once_with(worker)
    assert worker.rendered_snapshot.call_count == 2
