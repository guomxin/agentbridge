"""One isolated, bounded HTTP client for a single browser profile lease."""
from __future__ import annotations

from http.client import HTTPException
from http.cookiejar import Cookie, DefaultCookiePolicy
import math
import time
from urllib.parse import urlparse

from agentbridge.browser.http import CentralHttpWorker
from agentbridge.browser.read_budget import (
    ReadBudgetExceeded, check_read_deadline, remaining_seconds,
)


# Ordinary OA lists and portal data. Material reads pass their own smaller
# or larger business limit, enforced while reading and after decompression.
_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_FIELDS = {"name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite"}
_SAME_SITE = {"strict": "Strict", "none": "None", "lax": "Lax"}


class _ProfilePolicy(DefaultCookiePolicy):
    unsupported_update = False

    def set_ok(self, cookie, request):
        if not super().set_ok(cookie, request):
            return False
        # Never convert a partitioned cookie into an unpartitioned one or
        # broaden this session beyond its only host.
        if (cookie.value is None or cookie.domain_specified or cookie.domain != urlparse(request.full_url).hostname
                or any(key.lower() == "partitioned" for key in cookie._rest)):
            self.unsupported_update = True
            return False
        return True


class BrowserSessionHttp(CentralHttpWorker):
    """Translate only exact-host, unpartitioned Playwright state in memory."""

    @staticmethod
    def compatible(origins: set[str], cookies: list[dict]) -> bool:
        if len(origins) != 1 or not cookies:
            return False
        host = urlparse(next(iter(origins))).hostname
        # CookieJar adds ".local" to a single-label hostname.
        if not host or "." not in host or not host.isascii() or ":" in host:
            return False
        seen = set()
        for item in cookies:
            if (item.keys() != _FIELDS or item["domain"] != host
                    or not isinstance(item["name"], str) or not item["name"]
                    or not isinstance(item["value"], str)
                    or not isinstance(item["path"], str) or not item["path"].startswith("/")
                    or item["sameSite"] not in ("Lax", "Strict", "None")
                    or type(item["secure"]) is not bool or type(item["httpOnly"]) is not bool
                    or type(item["expires"]) not in (float, int) or not math.isfinite(item["expires"])):
                return False
            key = (item["name"], item["path"])
            if key in seen:
                return False
            seen.add(key)
        return True

    def __init__(self, origins: set[str], cookies: list[dict]):
        super().__init__(allowed_origins=origins, trust_env=False)
        self._policy = _ProfilePolicy()
        self._cookie_jar.set_policy(self._policy)
        self.restore_session_state({"cookies": cookies, "http": {}})

    @staticmethod
    def _deserialize_cookie(item: dict) -> Cookie:
        session = item["expires"] == -1
        rest = {"SameSite": item["sameSite"]}
        if item["httpOnly"]:
            rest["HttpOnly"] = None
        cookie = CentralHttpWorker._deserialize_cookie({
            **item, "rest": rest, "expires": None if session else item["expires"], "discard": session,
        })
        cookie.domain_specified = False
        if not session:
            cookie.expires = item["expires"]  # retain fractional browser expiry
        return cookie

    @staticmethod
    def _serialize_cookie(cookie: Cookie) -> dict:
        rest = {k.lower(): v for k, v in cookie._rest.items()}
        return {
            "name": cookie.name, "value": cookie.value, "domain": cookie.domain, "path": cookie.path,
            "expires": -1 if cookie.expires is None else cookie.expires,
            "secure": bool(cookie.secure), "httpOnly": "httponly" in rest,
            "sameSite": _SAME_SITE.get(str(rest.get("samesite") or "").lower(), "Lax"),
        }

    def storage_state(self):
        self._cookie_jar.clear_expired_cookies()
        return self.capture_session_state()

    def dispose(self):
        self.clear_session_state()

    def read(self, method, url, *, headers, body, timeout_seconds, raw=False,
             max_response_bytes=None, deadline=None):
        from agentbridge.core.capability_runtime import CapabilityRejected

        if max_response_bytes is not None:
            if method.upper() != "GET" or body is not None:
                raise ValueError("bounded browser downloads support bodyless GET only")
            if type(max_response_bytes) is not int or max_response_bytes < 1:
                raise ValueError("bounded browser download requires a positive byte limit")
        if any(name.lower() in {"host", "cookie", "proxy-authorization"} for name in headers or {}):
            raise ValueError("The browser session owns the request authority and cookies")
        started = time.monotonic()
        timeout = remaining_seconds(timeout_seconds, deadline=deadline)
        end = started + timeout
        read = self.request_bytes if raw else self.request
        try:
            result = read(method, url, headers={"Accept": "*/*", **(headers or {})}, body=body,
                          timeout_seconds=timeout, max_response_bytes=max_response_bytes or _MAX_RESPONSE_BYTES,
                          deadline=end)
        except CapabilityRejected as exc:
            if exc.code == "BUDGET_EXCEEDED":
                raise ReadBudgetExceeded("OA read budget exhausted") from None
            raise
        except (OSError, ValueError, HTTPException):
            check_read_deadline(deadline=end)
            raise ConnectionError("Controlled OA request failed") from None
        check_read_deadline(deadline=end)
        if self._policy.unsupported_update:
            raise ConnectionError("Unsupported browser session update")
        if not raw:
            result.pop("location", None)
        return result
