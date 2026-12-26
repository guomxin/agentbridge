"""OA reads with a real standalone request context and a loopback-only OA fixture."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from agentbridge.adapters.seeyon_central import OA_REQUEST_ONLY_READS
from agentbridge.browser.central import CentralBrowserWorker, CentralProfileInUseError, _start_playwright
from agentbridge.browser.read_budget import ReadBudgetExceeded, read_deadline_scope
from tests.authorization_fixtures import authorized_service
from tests.test_central_browser import FakePlaywrightController, FakeResponse


def state(owner="a"):
    return {"cookies": [{"name": "fixture", "value": owner, "domain": "127.0.0.1", "path": "/seeyon",
                          "expires": -1, "secure": False, "httpOnly": True, "sameSite": "Lax"}],
            "http": {"other": 1}}


def activate(service, owner="a"):
    session = service.sessions.get_or_create(user_subject=f"user-{owner}", system_id="oa",
                                             expected_principal_ref=owner)
    session_id = session["session_id"]
    service.sessions.activate(session_id, observed_principal_ref=owner)
    service.session_states.save(session_id, state(owner))
    return session_id


@pytest.mark.parametrize("native", [True, False])
def test_fixed_oa_reads_keep_fresh_per_user_state_without_chromium(tmp_path, monkeypatch, native):
    if not native:
        monkeypatch.setattr("agentbridge.browser.central.BrowserSessionHttp.compatible", lambda *_: False)
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            if urlsplit(self.path).path != "/seeyon/rest/template/myTemplate":
                self.send_error(404)
                return
            self.reply("templates", {"code": 0, "data": {"templates": []}})

        def do_POST(self):
            assert urlsplit(self.path).path == "/seeyon/ajax.do"
            method = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())["managerMethod"][0]
            self.reply(method, {
                "roomListInfo": {"roomsInfo": [{"roomId": "1", "roomName": "会议室"}]},
                "getMyApps": {"total": 0, "pages": 0, "data": []},
            }[method])

        def reply(self, method, payload):
            seen.append((method, self.headers.get("Cookie")))
            self.send_response(200)
            if method == "templates":
                self.send_header("Set-Cookie", "fixture=renewed; Path=/seeyon; HttpOnly; SameSite=Strict")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

    with (ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server,
          patch("agentbridge.browser.central._start_playwright", wraps=_start_playwright) as start,
          patch("playwright.sync_api.BrowserType.launch_persistent_context",
                side_effect=AssertionError("unexpected browser launch")) as launch):
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        try:
            service = authorized_service(home=tmp_path, base_url=f"http://127.0.0.1:{server.server_port}/seeyon/")
            first, second = activate(service), activate(service, "b")
            reads = [("a", "oa.template.list"), ("b", "oa.meeting_room.availability.list"),
                     ("a", "oa.meeting_room.my_applications.list")]
            assert {name for _, name in reads} <= OA_REQUEST_ONLY_READS
            for owner, capability in reads:
                result = service.invoke(user_subject=f"user-{owner}", capability_name=capability, arguments={})
                assert result["status"] == "succeeded", result.get("error")
                if capability == "oa.template.list":
                    assert result["result"]["permission_filtered"] is True
                else:
                    assert result["result"]["transport"] == "central_http_session"
            launch.assert_not_called()
            assert start.call_count == (0 if native else len(reads))
            assert seen == [("templates", "fixture=a"), ("roomListInfo", "fixture=b"), ("getMyApps", "fixture=renewed")]
            updated = service.session_states.load(first)
            assert updated["cookies"] == [dict(state()["cookies"][0], value="renewed", sameSite="Strict")]
            assert updated["http"]["other"] == 1
            assert service.session_states.load(second)["cookies"] == state("b")["cookies"]
            if native:
                assert service.session_status(user_subject="user-a")["status"] == "active"
                assert service.inspect_session(user_subject="user-b", system_id="oa")["status"] == "active"
                assert service.run_session_keepalive_cycle(activity_lease_seconds=3600)["keptAlive"] == 2
                start.assert_not_called()
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def controller_with_response(monkeypatch):
    """Use the Playwright compatibility path for the simulated Playwright responses."""
    monkeypatch.setattr("agentbridge.browser.central.BrowserSessionHttp.compatible", lambda *_: False)
    return _playwright_response


def _playwright_response(status):
    controller = FakePlaywrightController()
    api = Mock()
    api.storage_state.return_value = state()
    response = FakeResponse()
    response.status = status
    api.fetch.return_value = response
    controller.request = Mock()
    controller.request.new_context.return_value = api
    return controller, api


@pytest.mark.parametrize("status,confirmed,expected", [
    (401, 200, "succeeded"), (302, 401, "LOGIN_REQUIRED"), (503, None, "SESSION_CHECK_UNAVAILABLE"),
])
def test_only_login_rejection_is_confirmed_once_in_the_original_profile(tmp_path, controller_with_response, status, confirmed, expected):
    service = authorized_service(home=tmp_path, base_url="http://127.0.0.1/seeyon/")
    session_id = activate(service)
    controller, api = controller_with_response(status)
    browser = FakePlaywrightController()
    browser.context.request.response.status = confirmed
    for response in (api.fetch.return_value, browser.context.request.response):
        response.url = service.adapter.template_center_url
    with patch("agentbridge.browser.central._start_playwright", side_effect=[controller, browser]) as start:
        result = service.invoke(user_subject="user-a", capability_name="oa.template.list", arguments={})
    assert (result.get("error") or {}).get("code", result["status"]) == expected
    assert start.call_count == 1 + int(confirmed is not None)
    assert not controller.chromium.launches
    assert api.fetch.call_count == 1 and api.fetch.call_args.kwargs["max_redirects"] == 0
    api.dispose.assert_called_once()
    assert controller.stopped
    if confirmed is not None:
        assert len(browser.chromium.launches) == len(browser.context.request.calls) == 1
        assert browser.context.added_cookies == [state()["cookies"]]
    if expected == "LOGIN_REQUIRED":
        assert service.session_states.load(session_id) is None
    else:
        assert service.session_states.load(session_id) == state()


def test_meeting_room_temporary_error_with_login_form_preserves_session(tmp_path, controller_with_response):
    service = authorized_service(home=tmp_path, base_url="http://127.0.0.1/seeyon/")
    session_id = activate(service)
    controller, api = controller_with_response(503)
    api.fetch.return_value.url = service.adapter.base_url
    api.fetch.return_value.text = lambda: '<input type="password">'
    with patch("agentbridge.browser.central._start_playwright", side_effect=[controller]) as start:
        result = service.invoke(user_subject="user-a", capability_name="oa.meeting_room.availability.list", arguments={})
    assert result["error"]["code"] == "SESSION_CHECK_UNAVAILABLE"
    assert start.call_count == 1
    assert service.sessions.get(session_id)["state"] == "active"
    assert service.session_states.load(session_id) == state()


def test_paginated_read_confirms_with_prior_renewal_and_does_not_mix_pages(tmp_path, controller_with_response):
    service = authorized_service(home=tmp_path, base_url="http://127.0.0.1/seeyon/")
    session_id = activate(service)
    controller, api = controller_with_response(401)
    browser = FakePlaywrightController()
    first, rejected, confirmed = FakeResponse(), api.fetch.return_value, browser.context.request.response
    for response in (first, rejected, confirmed):
        response.url = service.adapter.base_url
    first.text = lambda: json.dumps({"data": [{"roomAppId": "old"}], "total": 2, "pages": 2})
    confirmed.text = lambda: json.dumps({"data": [{"roomAppId": "new"}], "total": 1, "pages": 1})
    api.fetch.side_effect = [first, rejected]
    api.storage_state.side_effect = [state("renewed"), state("rejected")]
    with patch("agentbridge.browser.central._start_playwright", side_effect=[controller, browser]):
        result = service.invoke(user_subject="user-a", capability_name="oa.meeting_room.my_applications.list",
                                arguments={})
    assert result["status"] == "succeeded"
    assert result["result"]["transport"] == "central_browser_session"
    assert [item["application_id"] for item in result["result"]["items"]] == ["new"]
    assert browser.context.added_cookies == [state("renewed")["cookies"]]
    assert service.session_states.load(session_id) == state("renewed")
    assert len(browser.context.request.calls) == 1
    assert api.fetch.call_count == 2


def test_http_cookie_removal_survives_return_to_profile_and_no_proxying_page_operations(tmp_path, controller_with_response):
    controller, api = controller_with_response(200)
    args = {"profile_path": tmp_path, "allowed_origins": {"http://127.0.0.1"}}
    browser = FakePlaywrightController()
    browser.context.cookie_jar = state()["cookies"]
    with CentralBrowserWorker(**args, request_only=True, playwright_starter=lambda: controller) as worker:
        with pytest.raises(CentralProfileInUseError):
            CentralBrowserWorker(**args, playwright_starter=lambda: browser).start()
        worker.restore_session_state(state())
        with pytest.raises(ValueError, match="origin"):
            worker.request("GET", "https://other.example.test/path")
        with pytest.raises(RuntimeError, match="no browser page"):
            worker.goto("http://127.0.0.1/seeyon/")
        with pytest.raises(ReadBudgetExceeded):
            with read_deadline_scope(0):
                worker.request("GET", "http://127.0.0.1/seeyon/")
        api.fetch.assert_not_called()
        api.storage_state.return_value = {"cookies": []}
        cleared = worker.capture_session_state()
    with CentralBrowserWorker(**args, playwright_starter=lambda: browser) as worker:
        worker.restore_session_state(cleared)
        assert worker.capture_session_state() == {"cookies": [], "http": {"other": 1}}


@pytest.mark.parametrize("failure", ["launch", "late_launch", "restore"])
def test_failed_browser_promotion_preserves_request_session_and_lease(tmp_path, controller_with_response, failure):
    controller, api = controller_with_response(200)
    args = {"profile_path": tmp_path, "allowed_origins": {"http://127.0.0.1"}}
    controller.context.cookie_jar = state("stale")["cookies"]
    with CentralBrowserWorker(**args, request_only=True, playwright_starter=lambda: controller) as worker:
        worker.restore_session_state(state())
        api.storage_state.return_value = state("renewed")
        accepted = worker.capture_session_state()
        with patch("agentbridge.browser.read_budget.time") as clock:
            clock.monotonic.return_value = 0

            def launch(*_args, **_kwargs):
                if failure == "launch":
                    raise TimeoutError()
                if failure == "late_launch":
                    clock.monotonic.return_value = 2
                return controller.context

            with (
                patch.object(controller.chromium, "launch_persistent_context", side_effect=launch),
                patch.object(controller.context, "add_cookies", side_effect=ReadBudgetExceeded),
                pytest.raises(TimeoutError), read_deadline_scope(1),
            ):
                worker.ensure_browser()
        assert controller.context.closed == (failure != "launch")
        assert controller.context.cookies_cleared == (failure == "restore")
        assert worker.request_only and not controller.stopped
        assert worker.capture_session_state() == accepted
        assert worker.get_http_state() == state()["http"]
        api.dispose.assert_not_called()
        with pytest.raises(CentralProfileInUseError):
            CentralBrowserWorker(**args, playwright_starter=FakePlaywrightController).start()

        def assert_restored_before_disposal():
            assert controller.context.added_cookies == [accepted["cookies"]]

        controller.context = FakePlaywrightController().context
        api.dispose.side_effect = assert_restored_before_disposal
        worker.ensure_browser()
        assert not worker.request_only and worker.request_checkpoint is None
        assert worker.capture_session_state() == state("renewed")
        api.dispose.assert_called_once()
    api.dispose.assert_called_once()
    assert controller.context.closed and controller.stopped


@pytest.mark.parametrize("renewed,expired_before_launch", [(False, True), (False, False), (True, False)])
def test_failed_checkpoint_fallback_never_saves_or_reuses_cleared_credentials(
    tmp_path, controller_with_response, renewed, expired_before_launch
):
    controller, api = controller_with_response(200)
    url = api.fetch.return_value.url = "http://127.0.0.1/seeyon/"
    with CentralBrowserWorker(profile_path=tmp_path, allowed_origins={"http://127.0.0.1"},
                              request_only=True, playwright_starter=lambda: controller) as worker:
        initial = state()
        worker.restore_session_state(initial)
        initial["cookies"].clear()
        initial["http"].clear()
        assert worker.request_checkpoint == state()
        if renewed:
            worker.request("GET", url)
            api.storage_state.return_value = state("renewed")
        api.fetch.return_value.status = 302
        worker.request("GET", url)
        api.storage_state.return_value = {"cookies": []}
        trusted = worker.request_checkpoint
        assert trusted["cookies"] == state("renewed" if renewed else "a")["cookies"]
        failure = (patch("agentbridge.browser.central.check_read_deadline", side_effect=ReadBudgetExceeded)
                   if expired_before_launch else
                   patch.object(controller.context, "add_cookies", side_effect=ReadBudgetExceeded))
        with failure, pytest.raises(ReadBudgetExceeded):
            worker.ensure_browser(state=trusted)
        api.dispose.assert_not_called()
        assert worker.request_only and controller.context.closed != expired_before_launch
        assert worker.capture_session_state() == trusted
        worker.capture_session_state()["cookies"].clear()
        assert worker.capture_session_state()["cookies"]
        with pytest.raises(RuntimeError, match="rejected"):
            worker.request("GET", url)
    api.dispose.assert_called_once()


def test_incompatible_cookie_state_and_foreign_cookies_cannot_use_the_standalone_client(tmp_path, controller_with_response):
    assert not CentralBrowserWorker.supports_request_state({"cookies": []})
    assert not CentralBrowserWorker.supports_request_state({"cookies": [{"url": "http://127.0.0.1"}]})
    partitioned = state()
    partitioned["cookies"][0]["partitionKey"] = "https://example.test"
    assert not CentralBrowserWorker.supports_request_state(partitioned)
    controller, api = controller_with_response(200)
    foreign = state()
    foreign["cookies"][0]["domain"] = "other.example.test"
    with CentralBrowserWorker(profile_path=tmp_path, allowed_origins={"http://127.0.0.1"},
                              request_only=True, playwright_starter=lambda: controller) as worker:
        with pytest.raises(ValueError, match="disallowed"):
            worker.restore_session_state(foreign)
        controller.request.new_context.assert_not_called()
        worker.restore_session_state(state())
        api.storage_state.return_value = foreign
        with pytest.raises(ValueError, match="disallowed"):
            worker.capture_session_state()
