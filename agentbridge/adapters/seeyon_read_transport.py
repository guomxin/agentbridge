"""Fixed OA reads shared by the request and rendered-page adapters."""
from __future__ import annotations

from contextlib import nullcontext
import json
import time
from urllib.parse import urlencode, urljoin, urlparse

from agentbridge.browser.read_budget import check_read_deadline, remaining_seconds


class OaPageRequired(Exception):
    """The direct read needs the existing, controlled page contract."""


class OaIdentityMismatch(PermissionError):
    """The personal portal and the bound session identify different users."""

    @classmethod
    def caused(cls, error: BaseException) -> bool:
        """Follow explicit adapter and executor wrappers, never an unrelated context."""
        seen = set()
        while error is not None and id(error) not in seen:
            if isinstance(error, cls):
                return True
            seen.add(id(error))
            error = error.__cause__
        return False


def use_direct_reads(worker) -> bool:
    return (getattr(worker, "request_only", False) is True
            or getattr(worker, "direct_reads", False) is True)


def readback_context(worker):
    """Reserve an independent reader before commit without opening a blank tab."""
    from agentbridge.browser.central import CentralBrowserWorker, CentralReadbackWorker

    if isinstance(worker, CentralBrowserWorker) and worker.expected_principal_ref:
        return CentralReadbackWorker(worker)
    fork = getattr(worker, "fork_page", None)
    return fork() if callable(fork) else nullcontext(worker)


def fallback_to_page(worker) -> None:
    """Keep prior renewals, never the changes from an unusable response."""
    promote = getattr(worker, "ensure_browser", None)
    if not callable(promote):
        raise OaPageRequired("Controlled page unavailable")
    checkpoint = getattr(worker, "request_checkpoint", None)
    if isinstance(checkpoint, dict):
        promote(state=checkpoint)
    else:
        promote()


def rejected_payload(payload) -> bool:
    return isinstance(payload, dict) and bool(
        payload.get("success") is False or payload.get("error") or payload.get("exception")
        or str(payload.get("code", "")) in ("401", "403")
    )


def _read(worker, url, *, body=None):
    # Imported here because the adapter registers the individual readers.
    from agentbridge.adapters.seeyon_central import (
        SeeyonLoginRequired, SeeyonReadContractMismatch, SeeyonSessionCheckUnavailable,
        _looks_like_login_html, _looks_like_login_url,
    )
    check_read_deadline()
    if body is None:
        result = worker.request("GET", url, timeout_seconds=remaining_seconds(10))
    else:
        content_type = "application/x-www-form-urlencoded; charset=UTF-8"
        if isinstance(body, dict):
            body = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
            content_type = "application/json;charset=UTF-8"
        result = worker.request("POST", url, body=body, headers={
            "Content-Type": content_type,
            "X-Requested-With": "XMLHttpRequest",
        }, timeout_seconds=remaining_seconds(10))
    check_read_deadline()
    status = result.get("status")
    final = result.get("url") or ""
    if status == 403:
        raise SeeyonReadContractMismatch("OA denied this read")
    if status in (408, 425, 429) or not isinstance(status, int) or status >= 500:
        raise SeeyonSessionCheckUnavailable("OA read temporarily unavailable")
    if status == 401 or _looks_like_login_url(final):
        raise SeeyonLoginRequired("OA login required during a read", probe_status=status)
    if status in (301, 302, 303, 307, 308, 404, 405):
        raise OaPageRequired("OA read route requires the registered page")
    if status != 200 or urlparse(final)[:3] != urlparse(url)[:3]:
        raise SeeyonReadContractMismatch("OA read returned an unexpected route or status")
    if result.get("json") is None and _looks_like_login_html(result.get("text") or ""):
        raise SeeyonLoginRequired("OA login required during a read", probe_status=status)
    return result


def read_html(worker, url: str) -> str:
    text = _read(worker, url).get("text")
    if not isinstance(text, str) or not text.strip():
        raise OaPageRequired("Missing OA page data")
    return text


def read_manager_page(worker, *, base_url: str, manager: str, method: str, arguments: list) -> dict:
    if (manager, method) not in {
        ("colManager", "getDoneList"),
        ("colManager", "getSentList"),
        ("colManager", "getWaitSendList"),
        ("pendingManager", "getMoreList4SectionContion"),
    }:
        raise ValueError("Unknown OA list method")
    query = urlencode({"method": "ajaxAction", "managerName": manager, "rnd": str(time.time_ns() / 1e19)})
    body = urlencode({"managerMethod": method, "arguments": json.dumps(
        arguments, ensure_ascii=False, separators=(",", ":"))})
    try:
        result = _read(worker, urljoin(base_url, "ajax.do?" + query), body=body)
        payload = result.get("json")
        if rejected_payload(payload):
            from agentbridge.adapters.seeyon_central import SeeyonReadContractMismatch
            raise SeeyonReadContractMismatch("OA rejected a list read")
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise OaPageRequired("OA list response contract unavailable")
        return payload
    except Exception:
        # A later failed page may still produce a valid partial result. Do
        # not save changes made by that failed request with the result.
        discard = getattr(worker, "reject_last_response", None)
        if callable(discard):
            discard()
        raise
