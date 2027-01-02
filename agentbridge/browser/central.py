from __future__ import annotations

from contextlib import suppress
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from agentbridge.adapters.timing import stage, timed
from agentbridge.browser.navigation import is_navigation_race
from agentbridge.browser.session_http import BrowserSessionHttp
from agentbridge.browser.read_budget import (
    check_read_deadline, current_read_deadline, remaining_seconds, remaining_ms,
)


class CentralProfileInUseError(RuntimeError):
    pass


class CentralProfileUnavailableError(RuntimeError):
    pass


_SYNC_PROFILE_COOKIES = "sync_profile_cookies"


class CentralBrowserWorker:
    def __init__(
        self,
        *,
        profile_path: Path | str,
        allowed_origins: set[str],
        headless: bool = True,
        executable_path: str | None = None,
        playwright_starter: Callable[[], Any] | None = None,
        request_only: bool = False,
    ) -> None:
        self.profile_path = Path(profile_path)
        self.allowed_origins = {_normalize_origin(origin) for origin in allowed_origins}
        self.headless = headless
        self.executable_path = executable_path
        self._playwright_starter = playwright_starter or _start_playwright
        self._controller = None
        self._context = None
        self.request_only = request_only
        self.direct_reads = False
        self.expected_principal_ref: str | None = None
        self.readback_identity_probe: Callable[[], None] | None = None
        self._api_request = None
        self._api_used = False
        self._request_rejected = False
        self.request_checkpoint = None
        self._http_state: dict[str, Any] = {}
        self._lease = _ProfileLease(self.profile_path / ".agentbridge-browser-lease.json")

    def __enter__(self) -> CentralBrowserWorker:
        return self.start()

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        self.close()

    def start(self) -> CentralBrowserWorker:
        if self._lease.acquired:
            return self
        try:
            self.profile_path.mkdir(parents=True, exist_ok=True)
            self.profile_path.chmod(0o700)
            self._lease.acquire()
        except OSError as exc:
            raise CentralProfileUnavailableError(
                "central browser profile is not writable or cannot be restricted to the service account"
            ) from exc
        try:
            check_read_deadline()
            if self.request_only:
                # Select the isolated transport after validating the restored state.
                return self
            self._launch_browser()
        except Exception:
            # close() clears partial state and releases the lease even if stop fails.
            # Keep the original launch/deadline failure for the caller.
            with suppress(Exception):
                self.close()
            raise
        return self

    def _launch_browser(self):
        if self._controller is None:
            self._controller = self._playwright_starter()
            check_read_deadline()
        launch_options: dict[str, Any] = {"headless": self.headless}
        if current_read_deadline() is not None:
            launch_options["timeout"] = remaining_ms(30000)
        if self.executable_path:
            launch_options["executable_path"] = self.executable_path
        self._context = self._controller.chromium.launch_persistent_context(
            str(self.profile_path), **launch_options,
        )
        check_read_deadline()

    def ensure_browser(self, *, state: dict | None = None) -> None:
        """Promote a mixed read under the same lease, retaining accepted session updates."""
        if self._context is not None:
            return
        if self._api_request is None:
            raise RuntimeError("a restored request context is required")
        if state is not None:
            # Falling back to a checkpoint invalidates the last response, even
            # if the deadline expires before Chromium can start.
            self._request_rejected = True
        check_read_deadline()
        if state is None:
            state = self.capture_session_state()
        previous_http = self._http_state
        previous_controller = self._controller
        try:
            self._launch_browser()
            self.request_only = False
            self.restore_session_state(state)
        except Exception:
            # A history read can catch a timeout and still save the session.
            # Never let it capture a partially restored persistent profile.
            self.request_only = True
            self._http_state = previous_http
            context, self._context = self._context, None
            if context is not None:
                with suppress(Exception):
                    context.close()
            if previous_controller is None and self._controller is not None:
                controller, self._controller = self._controller, None
                with suppress(Exception):
                    controller.stop()
            raise
        api_request, self._api_request = self._api_request, None
        self._request_rejected = False
        self.request_checkpoint = None
        api_request.dispose()

    def close(self) -> None:
        self.readback_identity_probe = None
        context, self._context = self._context, None
        api_request, self._api_request = self._api_request, None
        self._api_used = False
        self._request_rejected = False
        self.request_checkpoint = None
        controller, self._controller = self._controller, None
        try:
            if api_request is not None:
                api_request.dispose()
            elif context is not None:
                context.close()
        finally:
            try:
                if controller is not None:
                    controller.stop()
            finally:
                self._lease.release()

    def _request_client(self, url: str):
        self._validate_url(url)
        if self._api_request is not None:
            if self._request_rejected:
                raise RuntimeError("cannot reuse a rejected request session")
            # Preserve earlier renewals even if a later list page or binary
            # request clears the session. The first checkpoint is the restore.
            check_read_deadline()
            if self._api_used:
                self.request_checkpoint = self.capture_session_state()
            self._api_used = True
            return self._api_request
        self._require_started()
        return self._context.request

    def reject_last_response(self) -> None:
        """A partial read may be returned, but only persist the last accepted state."""
        if self._api_request is not None:
            self._request_rejected = True

    def recover_readback_session(self) -> None:
        """Restore only for a registered post-write observation, never retry a request."""
        if not self._request_rejected or not isinstance(self._api_request, BrowserSessionHttp):
            return
        check_read_deadline()
        checkpoint = self.request_checkpoint
        probe = self.readback_identity_probe
        if (not self._lease.acquired or not self.request_only or not callable(probe)
                or not checkpoint or not self.expected_principal_ref
                or not BrowserSessionHttp.compatible(self.allowed_origins, checkpoint["cookies"])):
            raise RuntimeError("No trusted request state for independent readback")
        # A failed response could have replaced the profile's credentials. A
        # fresh jar starts at the last accepted state, under the original lease.
        new = BrowserSessionHttp(self.allowed_origins, checkpoint["cookies"])
        self._api_request.dispose()
        self._api_request = new
        self._http_state = deepcopy(checkpoint["http"])
        self._api_used = self._request_rejected = False
        try:
            probe()
        except BaseException:
            # Discard even intermediate renewals from an unproven identity.
            self.request_checkpoint = checkpoint
            self._request_rejected = True
            raise

    def _native_read(self, method, url, **options):
        try:
            return self._api_request.read(method, url, **options)
        except Exception:
            # Headers may rotate credentials before the body fails to arrive.
            self.reject_last_response()
            raise

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: Any = None,
        timeout_seconds: float = 30,
    ) -> dict:
        client = self._request_client(url)
        if isinstance(client, BrowserSessionHttp):
            return self._native_read(method, url, headers=headers, body=body, timeout_seconds=timeout_seconds)
        started_at = time.monotonic()
        options: dict[str, Any] = {
            "method": method.upper(),
            "headers": headers or {},
            "timeout": remaining_seconds(max(timeout_seconds, 0.1)) * 1000,
            "max_redirects": 0,
        }
        if body is not None:
            options["data"] = body
        response = client.fetch(url, **options)
        try:
            check_read_deadline()
            self._validate_url(response.url)
            response_headers = response.headers
            if callable(response_headers):
                response_headers = response_headers()
            content_type = str((response_headers or {}).get("content-type") or "")
            text = response.text()
            check_read_deadline()
            payload = None
            if "json" in content_type.lower() or text.lstrip().startswith(("{", "[")):
                try:
                    payload = json.loads(text)
                except (TypeError, json.JSONDecodeError):
                    payload = None
            return {
                "status": response.status,
                "url": response.url,
                "content_type": content_type,
                "json": payload,
                "text": text,
                "elapsed_ms": max(0, round((time.monotonic() - started_at) * 1000)),
            }
        finally:
            dispose = getattr(response, "dispose", None)
            if callable(dispose):
                dispose()

    def request_bytes(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: Any = None,
        timeout_seconds: float = 30,
        max_response_bytes: int | None = None,
        deadline: float | None = None,
    ) -> dict:
        client = self._request_client(url)
        if isinstance(client, BrowserSessionHttp):
            return self._native_read(method, url, headers=headers, body=body, timeout_seconds=timeout_seconds,
                                     raw=True, max_response_bytes=max_response_bytes, deadline=deadline)
        if max_response_bytes is not None:
            from agentbridge.browser.bounded_download import bounded_browser_download
            if self.request_only:
                self.ensure_browser()
            return bounded_browser_download(self, method, url, headers=headers, body=body,
                timeout_seconds=timeout_seconds, max_response_bytes=max_response_bytes, deadline=deadline)
        started_at = time.monotonic()
        options: dict[str, Any] = {
            "method": method.upper(),
            "headers": headers or {},
            "timeout": remaining_seconds(max(timeout_seconds, 0.1)) * 1000,
            "max_redirects": 0,
        }
        if body is not None:
            options["data"] = body
        response = client.fetch(url, **options)
        try:
            check_read_deadline()
            self._validate_url(response.url)
            response_headers = response.headers
            if callable(response_headers):
                response_headers = response_headers()
            normalized_headers = {
                str(name).lower(): str(value)
                for name, value in (response_headers or {}).items()
            }
            return {
                "status": response.status,
                "url": response.url,
                "content_type": normalized_headers.get("content-type", ""),
                "content_length": normalized_headers.get("content-length"),
                "location": normalized_headers.get("location"),
                "body": response.body(),
                "elapsed_ms": max(
                    0,
                    round((time.monotonic() - started_at) * 1000),
                ),
            }
        finally:
            dispose = getattr(response, "dispose", None)
            if callable(dispose):
                dispose()

    def goto(self, url: str, *, timeout_seconds: float = 30):
        self._require_started()
        self._validate_url(url)
        page = self.page
        page.goto(url, wait_until="domcontentloaded", timeout=remaining_seconds(max(timeout_seconds, 0.1)) * 1000)
        check_read_deadline()
        self._validate_url(page.url)
        return page

    def fork_page(self) -> CentralBrowserPageWorker:
        """Create an isolated page that shares this worker's authenticated context."""
        return CentralBrowserPageWorker(self, self._new_page())

    def _new_page(self):
        self._require_started()
        check_read_deadline()
        page = self._context.new_page()
        try:
            check_read_deadline()
        except Exception:
            page.close()
            raise
        return page

    def resource_urls(self) -> list[str]:
        self._require_started()
        values = self.page.evaluate(
            "() => performance.getEntriesByType('resource').map((entry) => entry.name)"
        )
        if not isinstance(values, list):
            return []
        urls = []
        seen = set()
        for value in values:
            if not isinstance(value, str) or value in seen:
                continue
            try:
                self._validate_url(value)
            except ValueError:
                continue
            seen.add(value)
            urls.append(value)
        return urls

    def rendered_snapshot(
        self,
        url: str,
        *,
        settle_ms: int = 1500,
        include_frames: bool = True,
        timeout_seconds: float = 30,
        readiness: dict | None = None,
    ) -> dict:
        timeout_seconds = remaining_seconds(timeout_seconds)
        deadline = time.monotonic() + timeout_seconds if readiness is not None else None
        if readiness is not None:
            with stage("oa.detail_navigation"):
                page = self.goto(url, timeout_seconds=timeout_seconds)
            return _wait_for_detail_snapshot(
                page, self._validate_url, readiness,
                include_frames=include_frames, timeout_seconds=deadline - time.monotonic(),
            )
        page = self.goto(url, timeout_seconds=timeout_seconds)
        if settle_ms > 0:
            page.wait_for_timeout(remaining_ms(settle_ms))
            check_read_deadline()
        snapshot = {
            "url": page.url,
            "title": page.title(),
            "html": page.content(),
            "frames": [],
        }
        if not include_frames:
            return snapshot
        main_frame = getattr(page, "main_frame", None)
        for frame in list(getattr(page, "frames", []) or []):
            if frame is main_frame:
                continue
            frame_url = str(getattr(frame, "url", "") or "")
            if frame_url and frame_url != "about:blank":
                try:
                    self._validate_url(frame_url)
                except ValueError:
                    continue
            try:
                frame_html = frame.content()
            except Exception:
                continue
            if frame_html:
                snapshot["frames"].append({"url": frame_url, "html": frame_html})
        return snapshot

    @property
    def page(self):
        self._require_started()
        if self._context.pages:
            return self._context.pages[0]
        return self._context.new_page()

    def current_snapshot(self, *, readiness: dict, include_frames: bool = True, timeout_seconds: float = 10) -> dict:
        """Apply the same material policy to the current page without navigating."""
        self._require_started()
        return _wait_for_detail_snapshot(self.page, self._validate_url, readiness,
                                         include_frames=include_frames, timeout_seconds=timeout_seconds)

    @property
    def page_title(self) -> str:
        return self.page.title()

    @property
    def page_url(self) -> str:
        return self.page.url

    def capture_session_state(self) -> dict:
        if self._api_request is not None:
            if self._request_rejected:
                return deepcopy(self.request_checkpoint)
            cookies = self._api_request.storage_state()["cookies"]
        else:
            self._require_started()
            cookies = self._context.cookies()
        if any(not self._cookie_is_allowed(cookie) for cookie in cookies):
            raise ValueError("central browser produced a disallowed cookie")
        http_state = deepcopy(self._http_state)
        if self._api_request is not None:
            # A response may have removed a persistent cookie. The next browser
            # must not merge that older copy back into the encrypted session.
            http_state[_SYNC_PROFILE_COOKIES] = True
        return {"cookies": cookies, "http": http_state}

    @staticmethod
    def supports_request_state(state: dict) -> bool:
        # Standalone Playwright requests cannot enforce partitioned cookies or
        # resolve URL-only cookies like a persistent browser context can.
        cookies = state.get("cookies")
        required = {"name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite"}
        return bool(cookies) and all(
            isinstance(cookie, dict) and required <= cookie.keys()
            and "partitionKey" not in cookie and "url" not in cookie
            for cookie in cookies
        )

    def restore_session_state(self, state: dict) -> None:
        check_read_deadline()
        if self.request_only:
            if not self._lease.acquired or self._api_request is not None:
                raise RuntimeError("request context requires a newly started worker")
        else:
            self._require_started()
        cookies = state.get("cookies") if isinstance(state, dict) else None
        if not isinstance(cookies, list):
            raise ValueError("central browser session state must contain cookies")
        for cookie in cookies:
            if not isinstance(cookie, dict) or not self._cookie_is_allowed(cookie):
                raise ValueError("central browser session state contains a disallowed cookie")
        http_state = state.get("http", {})
        if not isinstance(http_state, dict):
            raise ValueError("central browser session state contains invalid HTTP state")
        self._http_state = deepcopy(http_state)
        if self.request_only:
            if not self.supports_request_state(state):
                raise ValueError("incompatible browser state for request context")
            if BrowserSessionHttp.compatible(self.allowed_origins, cookies):
                self._api_request = BrowserSessionHttp(self.allowed_origins, cookies)
            else:
                # Preserve Playwright's cookie semantics for other supported
                # profiles. Only the original profile may render a page.
                if self._controller is None:
                    self._controller = self._playwright_starter()
                    check_read_deadline()
                self._api_request = self._controller.request.new_context(
                    storage_state={"cookies": cookies, "origins": []}, max_redirects=0,
                )
            self.request_checkpoint = deepcopy(state)
        else:
            if self._http_state.pop(_SYNC_PROFILE_COOKIES, False):
                self._context.clear_cookies()
            if cookies:
                self._context.add_cookies(cookies)
        check_read_deadline()

    def clear_session_state(self) -> None:
        self._require_started()
        self._context.clear_cookies()
        self._http_state = {}

    def get_http_state(self) -> dict:
        return deepcopy(self._http_state)

    def set_http_state(self, state: dict) -> None:
        if not isinstance(state, dict):
            raise TypeError("HTTP session state must be an object")
        self._http_state = deepcopy(state)

    def _require_started(self) -> None:
        if self._context is None:
            if self.request_only:
                raise RuntimeError("request-only worker has no browser page")
            raise RuntimeError("central browser worker is not started")

    def _validate_url(self, url: str) -> None:
        origin = _origin_from_url(url)
        if origin not in self.allowed_origins:
            raise ValueError(f"request origin is not allowed: {origin}")

    def _cookie_is_allowed(self, cookie: dict) -> bool:
        cookie_url = cookie.get("url")
        if isinstance(cookie_url, str) and cookie_url:
            try:
                return _origin_from_url(cookie_url) in self.allowed_origins
            except ValueError:
                return False
        domain = str(cookie.get("domain") or "").lstrip(".").lower()
        if not domain:
            return False
        allowed_hosts = {urlparse(origin).hostname or "" for origin in self.allowed_origins}
        return any(host == domain or host.endswith(f".{domain}") for host in allowed_hosts)


class AttachedCentralBrowserWorker:
    """Attach to a directly launched Chromium instance for session verification."""

    def __init__(
        self,
        *,
        cdp_endpoint: str,
        allowed_origins: set[str],
        playwright_starter: Callable[[], Any] | None = None,
    ) -> None:
        parsed = urlparse(cdp_endpoint)
        if (
            parsed.scheme != "http"
            or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}
            or not parsed.port
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("CDP endpoint must be an explicit loopback HTTP endpoint")
        self.cdp_endpoint = cdp_endpoint.rstrip("/")
        self.allowed_origins = {
            _normalize_origin(origin) for origin in allowed_origins
        }
        self._playwright_starter = playwright_starter or _start_playwright
        self._controller = None
        self._browser = None
        self._context = None
        self._http_state: dict[str, Any] = {}

    def __enter__(self) -> AttachedCentralBrowserWorker:
        return self.start()

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        self.close()

    def start(self) -> AttachedCentralBrowserWorker:
        if self._context is not None:
            return self
        try:
            check_read_deadline()
            self._controller = self._playwright_starter()
            check_read_deadline()
            self._browser = self._controller.chromium.connect_over_cdp(
                self.cdp_endpoint,
                **({"timeout": remaining_ms(30000)} if current_read_deadline() is not None else {}),
            )
            check_read_deadline()
            contexts = list(self._browser.contexts)
            if len(contexts) != 1:
                raise RuntimeError(
                    "direct Chromium must expose exactly one browser context"
                )
            self._context = contexts[0]
        except Exception:
            if self._controller is not None:
                self._controller.stop()
            self._controller = None
            self._browser = None
            self._context = None
            raise
        return self

    def close(self) -> None:
        browser, self._browser = self._browser, None
        controller, self._controller = self._controller, None
        self._context = None
        try:
            if browser is not None:
                browser.close()
        finally:
            if controller is not None:
                controller.stop()

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: Any = None,
        timeout_seconds: float = 30,
    ) -> dict:
        self._require_started()
        self._validate_url(url)
        started_at = time.monotonic()
        options: dict[str, Any] = {
            "method": method.upper(),
            "headers": headers or {},
            "timeout": remaining_seconds(max(timeout_seconds, 0.1)) * 1000,
            "max_redirects": 0,
        }
        if body is not None:
            options["data"] = body
        response = self._context.request.fetch(url, **options)
        try:
            check_read_deadline()
            self._validate_url(response.url)
            response_headers = response.headers
            if callable(response_headers):
                response_headers = response_headers()
            content_type = str((response_headers or {}).get("content-type") or "")
            text_value = response.text()
            check_read_deadline()
            payload = None
            if "json" in content_type.lower() or text_value.lstrip().startswith(("{", "[")):
                try:
                    payload = json.loads(text_value)
                except (TypeError, json.JSONDecodeError):
                    payload = None
            return {
                "status": response.status,
                "url": response.url,
                "content_type": content_type,
                "json": payload,
                "text": text_value,
                "elapsed_ms": max(
                    0,
                    round((time.monotonic() - started_at) * 1000),
                ),
            }
        finally:
            dispose = getattr(response, "dispose", None)
            if callable(dispose):
                dispose()

    @property
    def page(self):
        self._require_started()
        pages = list(self._context.pages)
        if not pages:
            raise RuntimeError("direct Chromium has no interactive page")
        return pages[0]

    @property
    def page_url(self) -> str:
        return self.page.url

    def capture_session_state(self) -> dict:
        self._require_started()
        cookies = self._context.cookies()
        if any(not self._cookie_is_allowed(cookie) for cookie in cookies):
            raise ValueError("direct Chromium produced a disallowed cookie")
        return {"cookies": cookies, "http": deepcopy(self._http_state)}

    def restore_session_state(self, state: dict) -> None:
        check_read_deadline()
        self._require_started()
        cookies = state.get("cookies") if isinstance(state, dict) else None
        if not isinstance(cookies, list):
            raise ValueError("direct Chromium session state must contain cookies")
        for cookie in cookies:
            if not isinstance(cookie, dict) or not self._cookie_is_allowed(cookie):
                raise ValueError("direct Chromium session state contains a disallowed cookie")
        http_state = state.get("http", {})
        if not isinstance(http_state, dict):
            raise ValueError("direct Chromium session state contains invalid HTTP state")
        self._http_state = deepcopy(http_state)
        if cookies:
            self._context.add_cookies(cookies)
        check_read_deadline()

    def clear_session_state(self) -> None:
        self._require_started()
        self._context.clear_cookies()
        self._http_state = {}

    def get_http_state(self) -> dict:
        return deepcopy(self._http_state)

    def set_http_state(self, state: dict) -> None:
        if not isinstance(state, dict):
            raise TypeError("HTTP session state must be an object")
        self._http_state = deepcopy(state)

    def _require_started(self) -> None:
        if self._context is None:
            raise RuntimeError("attached central browser worker is not started")

    def _validate_url(self, url: str) -> None:
        origin = _origin_from_url(url)
        if origin not in self.allowed_origins:
            raise ValueError(f"request origin is not allowed: {origin}")

    def _cookie_is_allowed(self, cookie: dict) -> bool:
        cookie_url = cookie.get("url")
        if isinstance(cookie_url, str) and cookie_url:
            try:
                return _origin_from_url(cookie_url) in self.allowed_origins
            except ValueError:
                return False
        domain = str(cookie.get("domain") or "").lstrip(".").lower()
        if not domain:
            return False
        allowed_hosts = {
            urlparse(origin).hostname or "" for origin in self.allowed_origins
        }
        return any(
            host == domain or host.endswith(f".{domain}")
            for host in allowed_hosts
        )


class CentralBrowserPageWorker:
    """A worker-shaped view bound to one page in a central browser context."""

    def __init__(self, owner: CentralBrowserWorker, page: Any) -> None:
        self._owner = owner
        self._page = page
        self._closed = False

    def __enter__(self) -> CentralBrowserPageWorker:
        return self

    @property
    def direct_reads(self) -> bool:
        return self._owner.direct_reads

    @property
    def expected_principal_ref(self) -> str | None:
        return self._owner.expected_principal_ref

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        close = getattr(self._page, "close", None)
        if callable(close):
            close()

    def fork_page(self) -> CentralBrowserPageWorker:
        """Provision an independent page using the same governed owner context."""
        if self._closed:
            raise RuntimeError("central browser page worker is closed")
        return self._owner.fork_page()

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: Any = None,
        timeout_seconds: float = 30,
    ) -> dict:
        if self._closed:
            raise RuntimeError("central browser page worker is closed")
        return self._owner.request(
            method,
            url,
            headers=headers,
            body=body,
            timeout_seconds=timeout_seconds,
        )

    def request_bytes(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: Any = None,
        timeout_seconds: float = 30,
        max_response_bytes: int | None = None,
        deadline: float | None = None,
    ) -> dict:
        if self._closed:
            raise RuntimeError("central browser page worker is closed")
        return self._owner.request_bytes(
            method,
            url,
            headers=headers,
            body=body,
            timeout_seconds=timeout_seconds,
            **({"max_response_bytes": max_response_bytes, "deadline": deadline} if max_response_bytes is not None else {}),
        )

    def goto(self, url: str, *, timeout_seconds: float = 30):
        self._owner._require_started()
        self._owner._validate_url(url)
        page = self.page
        page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=remaining_seconds(max(timeout_seconds, 0.1)) * 1000,
        )
        check_read_deadline()
        self._owner._validate_url(page.url)
        return page

    def resource_urls(self) -> list[str]:
        self._owner._require_started()
        values = self.page.evaluate(
            "() => performance.getEntriesByType('resource').map((entry) => entry.name)"
        )
        if not isinstance(values, list):
            return []
        urls = []
        seen = set()
        for value in values:
            if not isinstance(value, str) or value in seen:
                continue
            try:
                self._owner._validate_url(value)
            except ValueError:
                continue
            seen.add(value)
            urls.append(value)
        return urls

    def rendered_snapshot(
        self,
        url: str,
        *,
        settle_ms: int = 1500,
        include_frames: bool = True,
        timeout_seconds: float = 30,
        readiness: dict | None = None,
    ) -> dict:
        timeout_seconds = remaining_seconds(timeout_seconds)
        deadline = time.monotonic() + timeout_seconds if readiness is not None else None
        if readiness is not None:
            with stage("oa.detail_navigation"):
                page = self.goto(url, timeout_seconds=timeout_seconds)
            return _wait_for_detail_snapshot(
                page, self._owner._validate_url, readiness,
                include_frames=include_frames, timeout_seconds=deadline - time.monotonic(),
            )
        page = self.goto(url, timeout_seconds=timeout_seconds)
        if settle_ms > 0:
            page.wait_for_timeout(remaining_ms(settle_ms))
            check_read_deadline()
        snapshot = {
            "url": page.url,
            "title": page.title(),
            "html": page.content(),
            "frames": [],
        }
        if not include_frames:
            return snapshot
        main_frame = getattr(page, "main_frame", None)
        for frame in list(getattr(page, "frames", []) or []):
            if frame is main_frame:
                continue
            frame_url = str(getattr(frame, "url", "") or "")
            if frame_url and frame_url != "about:blank":
                try:
                    self._owner._validate_url(frame_url)
                except ValueError:
                    continue
            try:
                frame_html = frame.content()
            except Exception:
                continue
            if frame_html:
                snapshot["frames"].append({"url": frame_url, "html": frame_html})
        return snapshot

    @property
    def page(self):
        if self._closed:
            raise RuntimeError("central browser page worker is closed")
        self._owner._require_started()
        return self._page

    def current_snapshot(self, *, readiness: dict, include_frames: bool = True, timeout_seconds: float = 10) -> dict:
        self._owner._require_started()
        return _wait_for_detail_snapshot(self.page, self._owner._validate_url, readiness,
                                         include_frames=include_frames, timeout_seconds=timeout_seconds)

    @property
    def page_title(self) -> str:
        return self.page.title()

    @property
    def page_url(self) -> str:
        return self.page.url


class CentralReadbackWorker(CentralBrowserPageWorker):
    """Use the authenticated context request client, allocating a page only for fallback."""

    def __init__(self, owner: CentralBrowserWorker) -> None:
        owner._require_started()
        check_read_deadline()
        context = owner._context
        if (not owner.expected_principal_ref or not callable(getattr(context.request, "fetch", None))
                or not callable(getattr(context, "new_page", None))):
            raise RuntimeError("authenticated readback context unavailable")
        super().__init__(owner, None)
        self._action_page = owner.page

    def independent_from(self, owner: CentralBrowserWorker, action_page) -> bool:
        return (self._owner is owner and self._action_page is action_page
                and self._page is not action_page and not self._closed)

    @property
    def page(self):
        page = super().page
        if page is None:
            page = self._owner._new_page()
            if page is None or page is self._action_page:
                raise RuntimeError("readback requires an independent page")
            self._page = page
        return page


OA_DETAIL_STABILITY_MS = 300

_DETAIL_STATE_SCRIPT = r"""
() => {
  const visible = (node) => !!(node && node.getClientRects().length);
  const text = (document.body?.innerText || '').replace(/\s+/g, ' ').trim();
  const busy = Array.from(document.querySelectorAll(
    '[aria-busy="true"],.cap4-loading,.loading-mask,.loadmask'
  )).some(visible);
  const pairedRow = Array.from(document.querySelectorAll('tr')).some((row) =>
    Array.from(row.children).filter((cell) => /^(TH|TD)$/.test(cell.tagName)
      && (cell.innerText || '').trim()).length >= 2);
  const formField = Array.from(document.querySelectorAll('[id^="field"][id$="_id"]'))
    .some((field) => visible(field) && (field.innerText || '').trim());
  const declared = window.frameElement?.getAttribute('src') || '';
  let currentDocument = true;
  if (declared && !declared.startsWith('javascript:')) {
    const target = new URL(declared, window.parent.location.href);
    const current = new URL(window.location.href);
    target.hash = ''; current.hash = '';
    currentDocument = target.href === current.href;
  }
  // An explicit, still-empty about:blank placeholder is not business material.
  // Keep its HTML and URL in the stability fingerprint so late loads reset it.
  const placeholder = window.location.href === 'about:blank' && !text
    && (!declared || declared === 'about:blank')
    && !document.querySelector('iframe,frame,input,table,article,[contenteditable]');
  return {ready: document.readyState === 'complete' && currentDocument
                   && (!!text || placeholder) && !busy, placeholder,
          material: pairedRow || formField || text.length >= 80, text};
}
"""


@timed("oa.detail_material_wait")
def _wait_for_detail_snapshot(
    page, validate_url, readiness, *, include_frames, timeout_seconds,
):
    """Read all target documents anew; never reuse a previous navigation's HTML.

    The window is a debounce after semantic readiness, not a replacement for
    adapter material/fingerprint validation. A missing, busy or unreadable frame
    resets it and a timeout returns no partial snapshot.
    """
    if readiness.get("kind") != "oa_workflow_detail":
        raise ValueError("unsupported rendered snapshot readiness contract")
    affair_id = str(readiness.get("affair_id") or "")
    if not affair_id or not include_frames:
        raise ValueError("OA detail readiness requires an affair and complete frames")
    expected_title = "".join(str(readiness.get("title") or "").split()).rstrip(".…")
    if timeout_seconds <= 0:
        raise TimeoutError("OA detail navigation exhausted the snapshot budget")
    deadline = time.monotonic() + remaining_seconds(timeout_seconds)
    previous_digest, stable_since = None, None
    while time.monotonic() < deadline:
        check_read_deadline()
        try:
            snapshot = {"url": page.url, "title": page.title(), "html": "", "frames": []}
        except Exception as exc:
            # Title reads execute in the main document too, and can race a
            # navigation just like frame.evaluate/content below.
            if not is_navigation_race(exc):
                raise
            previous_digest, stable_since = None, None
            page.wait_for_timeout(remaining_ms(75, deadline=deadline))
            continue
        states, complete = [], True
        main_frame = getattr(page, "main_frame", page)
        frames = [main_frame] + [frame for frame in list(page.frames)
                                 if frame is not main_frame]
        frame_manifest = [(id(frame), str(getattr(frame, "url", "") or "")) for frame in frames]
        for frame in frames:
            check_read_deadline()
            frame_url = str(getattr(frame, "url", "") or "")
            try:
                if frame_url and frame_url != "about:blank":
                    validate_url(frame_url)
                state = frame.evaluate(_DETAIL_STATE_SCRIPT)
                html = frame.content()
            except Exception:
                complete = False
                break
            if (not isinstance(state, dict) or state.get("ready") is not True or not html
                    or (frame is main_frame and state.get("placeholder"))):
                complete = False
                break
            frame_affair = parse_qs(urlparse(frame_url).query).get("affairId", [])
            if frame_affair and frame_affair != [affair_id]:
                complete = False
                break
            states.append(state)
            if frame is main_frame:
                snapshot["html"] = html
            else:
                snapshot["frames"].append({"url": frame_url, "html": html})
        current_frames = [main_frame] + [frame for frame in list(page.frames)
                                         if frame is not main_frame]
        if frame_manifest != [(id(frame), str(getattr(frame, "url", "") or ""))
                              for frame in current_frames]:
            complete = False
        query = parse_qs(urlparse(str(page.url)).query)
        same_target = query.get("affairId", query.get("affair_id", [])) == [affair_id]
        text = "".join((str(snapshot["title"]) + " ".join(
            str(state.get("text") or "") for state in states)).split())
        semantic_ready = (complete and same_target and any(state.get("material") for state in states)
                          and (not expected_title or expected_title in text))
        if semantic_ready:
            digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).digest()
            now = time.monotonic()
            if digest != previous_digest:
                previous_digest, stable_since = digest, now
            elif stable_since is not None and now - stable_since >= OA_DETAIL_STABILITY_MS / 1000:
                check_read_deadline()
                return snapshot
        else:
            previous_digest, stable_since = None, None
        page.wait_for_timeout(remaining_ms(75, deadline=deadline))
    raise TimeoutError("OA detail target documents did not become complete and stable")


def _start_playwright():
    from playwright.sync_api import sync_playwright

    return sync_playwright().start()


def _origin_from_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("browser URL must include an http(s) origin")
    if parsed.username or parsed.password:
        raise ValueError("browser URL must not contain credentials")
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _normalize_origin(origin: str) -> str:
    parsed = urlparse(origin)
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError(f"allowed origin must not include a path: {origin}")
    return _origin_from_url(origin)


class _ProfileLease:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lease_id = str(uuid4())
        self.acquired = False

    def acquire(self) -> None:
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "lease_id": self.lease_id,
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
            ensure_ascii=True,
        ).encode("utf-8")
        for _attempt in range(2):
            try:
                descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            except FileExistsError:
                owner = self._read_owner()
                owner_pid = owner.get("pid") if isinstance(owner, dict) else None
                if isinstance(owner_pid, int) and not _pid_is_running(owner_pid):
                    try:
                        self.path.unlink()
                    except FileNotFoundError:
                        pass
                    continue
                owner_text = str(owner_pid) if owner_pid is not None else "unknown"
                raise CentralProfileInUseError(
                    f"central browser profile is already leased by process {owner_text}"
                )
            else:
                try:
                    os.write(descriptor, payload)
                finally:
                    os.close(descriptor)
                self.acquired = True
                return
        raise CentralProfileInUseError("central browser profile lease could not be acquired")

    def release(self) -> None:
        if not self.acquired:
            return
        self.acquired = False
        owner = self._read_owner()
        if isinstance(owner, dict) and owner.get("lease_id") != self.lease_id:
            return
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass

    def _read_owner(self) -> dict:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return value if isinstance(value, dict) else {}


def _pid_is_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True
