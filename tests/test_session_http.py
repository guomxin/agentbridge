"""Exercise the OA request worker against loopback origins, without Playwright."""
from contextlib import contextmanager
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import Mock, patch
from urllib.parse import urlencode, urlsplit

import pytest

from agentbridge.browser.central import CentralBrowserWorker, CentralProfileInUseError
from agentbridge.browser.read_budget import ReadBudgetExceeded
from agentbridge.browser.session_http import BrowserSessionHttp
from agentbridge.core.capability_runtime import CapabilityRejected
from tests.authorization_fixtures import authorized_service
from tests.test_central_browser import FakePlaywrightController
from tests.test_oa_request_only import activate, state


@contextmanager
def local_server(*, template_status=None):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            data = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            received.append((self.path, self.headers.get("Cookie"), data))
            status = template_status if urlsplit(self.path).path == "/seeyon/rest/template/myTemplate" else None
            redirect = self.path == "/seeyon/redirect" or status == 302
            self.send_response(status or (302 if redirect else 200))
            if redirect:
                self.send_header("Location", "/seeyon/landing")
            if self.path == "/seeyon/renew":
                self.send_header("Set-Cookie", "fixture=renewed; Path=/seeyon; HttpOnly; SameSite=Strict")
            if self.path == "/seeyon/unsupported":
                self.send_header("Set-Cookie", "fixture=unknown; Path=/seeyon; Partitioned")
            if redirect or self.path == "/seeyon/clear":
                self.send_header("Set-Cookie", "fixture=; Path=/seeyon; Max-Age=0")
            if self.path == "/seeyon/binary":
                body = b"\x00\xff\x81"
                self.send_header("Content-Type", "application/octet-stream")
            else:
                body = gzip.compress('{"title":"会议室"}'.encode())
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", received
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def oa(monkeypatch):
    with (
        local_server() as (origin, seen),
        local_server() as (other, unexpected),
        patch("agentbridge.browser.central._start_playwright",
              side_effect=AssertionError("unexpected Playwright startup")) as start,
    ):
        for key in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(key, other)
        for key in ("NO_PROXY", "no_proxy"):
            monkeypatch.setenv(key, "")
        yield origin, seen, other
        assert not unexpected, "unregistered origin or environment proxy received a request"
        start.assert_not_called()


def reader(profile, origin):
    return CentralBrowserWorker(profile_path=profile, allowed_origins={origin}, request_only=True)


def test_native_http_isolates_sessions_ignores_proxies_and_handles_gzip_and_bytes(tmp_path, oa):
    origin, seen, other = oa
    body = urlencode({"managerMethod": "list", "query": "会议室"})
    with reader(tmp_path / "a", origin) as first, reader(tmp_path / "b", origin) as second:
        first.restore_session_state(state())
        second.restore_session_state(state("b"))
        with pytest.raises(ValueError):
            first.request("GET", other + "/seeyon/")
        with pytest.raises(ValueError):
            first.request_bytes("GET", other + "/seeyon/")
        response = first.request("POST", origin + "/seeyon/renew", body=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert response["status"] == 200 and response["json"] == {"title": "会议室"}
        assert second.request_bytes("GET", origin + "/seeyon/binary")["body"] == b"\x00\xff\x81"
        first.request("GET", origin + "/seeyon/check")
        assert seen == [("/seeyon/renew", "fixture=a", body.encode()),
                        ("/seeyon/binary", "fixture=b", b""), ("/seeyon/check", "fixture=renewed", b"")]
        saved = first.capture_session_state()
        assert saved["cookies"] == [dict(state("renewed")["cookies"][0], sameSite="Strict")]
        assert saved["http"]["other"] == 1
        assert second.capture_session_state()["cookies"] == state("b")["cookies"]


def test_native_cookie_scope_expiry_and_deletion_by_path(tmp_path, oa):
    origin, seen, _ = oa
    initial = state()
    cookie = initial["cookies"][0]
    root = dict(cookie, value="root", path="/")
    secure = dict(cookie, name="private", secure=True)
    initial["cookies"].extend([root, secure, dict(cookie, name="expired", expires=1)])
    with reader(tmp_path, origin) as worker:
        worker.restore_session_state(initial)
        worker.request("GET", origin + "/seeyon-other")
        worker.request("GET", origin + "/seeyon/clear")
        worker.request("GET", origin + "/seeyon/check")
        assert seen[0][1] == "fixture=root"
        assert sorted(seen[1][1].split("; ")) == ["fixture=a", "fixture=root"]
        assert seen[2][1] == "fixture=root"
        cookies = worker.capture_session_state()["cookies"]
        assert root in cookies and secure in cookies and cookie not in cookies


@pytest.mark.parametrize("binary", [False, True])
def test_native_redirect_does_not_follow_or_overwrite_a_prior_renewal(tmp_path, oa, binary):
    origin, seen, _ = oa
    with reader(tmp_path, origin) as worker:
        worker.restore_session_state(state())
        worker.request("GET", origin + "/seeyon/renew")
        accepted = worker.capture_session_state()
        read = worker.request_bytes if binary else worker.request
        url = origin + "/seeyon/redirect"
        response = read("GET", url)
        assert response["status"] == 302 and response["url"] == url
        if binary:
            assert response["location"] == "/seeyon/landing"
        worker.reject_last_response()
        assert worker.capture_session_state() == accepted
        assert [entry[0] for entry in seen] == ["/seeyon/renew", "/seeyon/redirect"]


def test_native_bounded_material_and_rejected_renewal(tmp_path, oa):
    origin, seen, _ = oa
    with reader(tmp_path, origin) as worker:
        worker.restore_session_state(state())
        response = worker.request_bytes("GET", origin + "/seeyon/binary", max_response_bytes=3)
        assert response["body"] == b"\x00\xff\x81"
        before = worker.capture_session_state()
        with pytest.raises(CapabilityRejected) as error:
            worker.request_bytes("GET", origin + "/seeyon/renew", max_response_bytes=2)
        assert error.value.code == "RESULT_INCOMPLETE"
        assert worker.capture_session_state() == before
        with pytest.raises(RuntimeError, match="rejected"):
            worker.request("GET", origin + "/seeyon/")
    with reader(tmp_path, origin) as worker:
        worker.restore_session_state(state())
        with pytest.raises(ReadBudgetExceeded):
            worker.request_bytes("GET", origin + "/seeyon/binary", max_response_bytes=3, deadline=0)
    with reader(tmp_path, origin) as worker:
        worker.restore_session_state(state())
        with pytest.raises(ConnectionError, match="Unsupported"):
            worker.request("GET", origin + "/seeyon/unsupported")
        assert worker.capture_session_state() == state()
    assert len(seen) == 3


def test_promoting_native_session_keeps_lease_and_retryable_state_after_start_failure(tmp_path):
    with local_server() as (origin, seen):
        failed, browser = FakePlaywrightController(), FakePlaywrightController()
        failed.context.add_cookies = Mock(side_effect=ReadBudgetExceeded)
        start = Mock(side_effect=[failed, browser])
        with CentralBrowserWorker(profile_path=tmp_path, allowed_origins={origin},
                                  request_only=True, playwright_starter=start) as worker:
            assert worker.start() is worker
            worker.restore_session_state(state())
            worker.request("GET", origin + "/seeyon/renew")
            renewed = worker.capture_session_state()
            start.assert_not_called()
            with pytest.raises(ReadBudgetExceeded):
                worker.ensure_browser()
            assert failed.stopped and failed.context.closed and worker.request_only
            assert worker.capture_session_state() == renewed
            with pytest.raises(CentralProfileInUseError):
                reader(tmp_path, origin).start()
            worker.request("GET", origin + "/seeyon/redirect")
            worker.ensure_browser(state=worker.request_checkpoint)
            worker.ensure_browser()
            assert not worker.request_only and start.call_count == 2
            assert browser.context.cookies_cleared
            assert browser.context.added_cookies == [renewed["cookies"]]
            assert len(seen) == 2
        assert browser.context.closed and browser.stopped


def test_broader_domain_uses_playwright_request_context_without_a_page(tmp_path):
    original = state()
    original["cookies"][0]["domain"] = ".example.test"
    controller = FakePlaywrightController()
    controller.request = Mock()
    start = Mock(return_value=controller)
    with CentralBrowserWorker(profile_path=tmp_path, allowed_origins={"https://oa.example.test"},
                              request_only=True, playwright_starter=start) as worker:
        start.assert_not_called()
        worker.restore_session_state(original)
        start.assert_called_once()
        controller.request.new_context.assert_called_once_with(
            storage_state={"cookies": original["cookies"], "origins": []}, max_redirects=0)
        assert not controller.chromium.launches
    assert controller.stopped


def test_select_native_only_for_unambiguous_exact_scope_and_preserve_fractional_expiry():
    cookies = state()["cookies"]
    origins = {"http://127.0.0.1"}
    assert not BrowserSessionHttp.compatible(origins | {"https://example.test"}, cookies)
    assert not BrowserSessionHttp.compatible(origins, cookies * 2)
    for extra in ({"partitionKey": "https://example.test"}, {"futureAttribute": True},
                  {"expires": float("nan")}, {"path": "relative"}, {"sameSite": "unknown"}):
        assert not BrowserSessionHttp.compatible(origins, [dict(cookies[0], **extra)])
    cookies[0].update(expires=4102444800.625, sameSite="None", secure=True)
    client = BrowserSessionHttp(origins, cookies)
    assert client.storage_state()["cookies"] == cookies
    client.dispose()
    assert client.storage_state()["cookies"] == []


@pytest.mark.parametrize("status,confirmed,expected", [
    (302, 200, "succeeded"), (401, 401, "LOGIN_REQUIRED"), (503, None, "SESSION_CHECK_UNAVAILABLE"),
])
def test_native_rejection_only_confirms_login_in_original_profile(tmp_path, status, confirmed, expected):
    controller = FakePlaywrightController()
    with (local_server(template_status=status) as (origin, seen),
          patch("agentbridge.browser.central._start_playwright", return_value=controller) as start):
        service = authorized_service(home=tmp_path, base_url=origin + "/seeyon/")
        sid = activate(service)
        controller.context.request.response.status = confirmed
        controller.context.request.response.url = service.adapter.template_center_url
        result = service.invoke(user_subject="user-a", capability_name="oa.template.list", arguments={})
        assert (result.get("error") or {}).get("code", result["status"]) == expected
        assert [urlsplit(entry[0]).path for entry in seen] == ["/seeyon/rest/template/myTemplate"]
        assert start.call_count == int(confirmed is not None)
        if confirmed is not None:
            assert len(controller.context.request.calls) == 1
            assert controller.context.added_cookies == [state()["cookies"]]
        assert service.session_states.load(sid) == (None if expected == "LOGIN_REQUIRED" else state())
