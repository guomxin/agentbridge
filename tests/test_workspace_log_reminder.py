"""The authenticated reminder settings surface must never start a Taihua read."""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from secrets import token_urlsafe
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from agentbridge.adapters.taihua import TaihuaCentralAdapter
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from tests.authorization_fixtures import grant_permissions
from tests.test_workspace import _request
from tests.test_workspace_daily_digest import bind_telegram
from tests.test_workspace_watches import http_context, request  # noqa: F401


PATH = "/api/taihua-log-reminder"
READ = "taihua.work_log.my.read"
WATCH = "taihua.work_log.my.watch"


@pytest.fixture
def owner(http_context, monkeypatch):
    ctx = http_context
    service = ctx.service
    grant_permissions(service.user_grants, "user-a", [READ, WATCH])
    # The shared HTTP fixture only configures OA. Supply a local, active
    # Taihua identity but trap any attempt to open the downstream transport.
    worker = Mock(side_effect=AssertionError("Settings must not open a Taihua worker"))
    monkeypatch.setitem(service._adapters_by_system, "taihua", TaihuaCentralAdapter(base_url="https://logs.example.test"))
    monkeypatch.setitem(service._worker_factories_by_system, "taihua", worker)
    session = service.sessions.get_or_create(user_subject="user-a", system_id="taihua", expected_principal_ref="Alice")
    service.sessions.activate(session["session_id"], observed_principal_ref="Alice")
    service.session_states.save(session["session_id"], {"cookies": [], "http": {"authorization": token_urlsafe(24)}})
    yield ctx
    worker.assert_not_called()
    assert not ctx.workers and not service.tasks.list_outbox(user_subject="user-a")
    with service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM operations LIMIT 1").fetchone()
        assert not db.execute("SELECT 1 FROM taihua_log_checks LIMIT 1").fetchone()


def form(settings, **overrides):
    return {
        "enabled": True, "time": "18:05", "workspace": True,
        "telegramEndpointId": settings["telegramEndpointId"], "expectedVersion": settings["version"],
        "backgroundAllowed": True, **overrides,
    }


def test_reminder_denies_unauthenticated_cross_origin_and_missing_csrf(owner):
    assert _request(owner.port, "GET", PATH)[0] == 401
    status, headers, settings = request(owner, "GET", PATH)
    assert status == 200 and headers["Cache-Control"] == "no-store"
    assert settings["enabled"] is False and settings["backgroundAllowed"] is False
    assert settings["canConfigure"] is True and settings["nextRunAt"] is None
    assert settings["lastCheckedAt"] is None and settings["telegramStatus"] is None
    enable = form(settings)
    cookies = owner.cookies["user-a"]
    assert _request(owner.port, "POST", PATH, origin=owner.origin, body=enable)[0] == 401
    for csrf in (None, "wrong"):
        assert _request(owner.port, "POST", PATH, origin=owner.origin, body=enable, cookies=cookies, csrf=csrf)[0] == 401
    for origin in (None, "https://elsewhere.example.test"):
        assert _request(owner.port, "POST", PATH, origin=origin, body=enable, cookies=cookies,
                        csrf=cookies["agentbridge_workspace_csrf"])[0] == 403
    assert request(owner, "GET", PATH)[2] == settings


def test_reminder_requires_exact_fields_explicit_consent_and_destination(owner):
    settings = request(owner, "GET", PATH)[2]
    body = form(settings)
    for key in body:
        incomplete = {name: value for name, value in body.items() if name != key}
        assert request(owner, "POST", PATH, body=incomplete)[0] == 400
    for invalid in ({"user_subject": "user-b"}, {"backgroundAllowed": 1},
                    {"enabled": "true"}, {"expectedVersion": False}, {"time": "24:01"},
                    {"workspace": False, "telegramEndpointId": None}):
        assert request(owner, "POST", PATH, body={**body, **invalid})[0] == 400
    for invalid in ({"backgroundAllowed": False}, {"enabled": False}):
        status, _, rejected = request(owner, "POST", PATH, body={**body, **invalid})
        assert status == 400 and rejected["error"]["code"] == "REMINDER_CONSENT"
    assert request(owner, "GET", PATH)[2] == settings


@pytest.mark.parametrize("retained", [[READ], [WATCH]])
def test_both_permissions_required_but_owner_can_always_stop(owner, retained):
    grants = owner.service.user_grants
    grant_permissions(grants, "user-a", retained)
    _, _, denied = request(owner, "GET", PATH)
    assert denied["canConfigure"] is False
    assert request(owner, "POST", PATH, body=form(denied))[0] == 403
    grant_permissions(grants, "user-a", [READ, WATCH])
    status, _, saved = request(owner, "POST", PATH, body=form(denied))
    assert status == 200 and saved["enabled"] and saved["backgroundAllowed"]
    grant_permissions(grants, "user-a", retained)
    _, _, revoked = request(owner, "GET", PATH)
    assert revoked["canConfigure"] is False and revoked["nextRunAt"] is None
    assert revoked["backgroundAllowed"] is False and revoked["lastStatus"] == "permission_unavailable"
    assert request(owner, "POST", PATH, body=form(revoked, time="12:00"))[0] == 403
    status, _, stopped = request(owner, "POST", PATH, body=form(revoked, enabled=False, backgroundAllowed=False))
    assert status == 200 and stopped["enabled"] is False and stopped["backgroundAllowed"] is False
    assert stopped["nextRunAt"] is None and stopped["version"] > saved["version"]


def test_reminder_cannot_enable_with_expired_taihua_session(owner):
    session = owner.service.sessions.find(user_subject="user-a", system_id="taihua")
    owner.service.sessions.mark_expired(session["session_id"])
    _, _, settings = request(owner, "GET", PATH)
    status, _, rejected = request(owner, "POST", PATH, body=form(settings))
    assert status == 409 and rejected["error"]["code"] == "REMINDER_SESSION"
    assert request(owner, "GET", PATH)[2]["enabled"] is False


def test_reminder_only_accepts_owned_live_private_endpoint(owner):
    own = bind_telegram(owner, "user-a", "10201")
    other = bind_telegram(owner, "user-b", "10202")
    _, _, settings = request(owner, "GET", PATH)
    _, _, secondary = request(owner, "GET", PATH, subject="user-b")
    local_option, = settings["telegramOptions"]
    other_option, = secondary["telegramOptions"]
    assert set(local_option) == set(other_option) == {"id", "label"}
    chosen = local_option["id"]
    assert chosen and other_option["id"] and chosen != other_option["id"]
    for bad_id in (own, other, other_option["id"]):
        status, _, rejected = request(owner, "POST", PATH, body=form(settings, telegramEndpointId=bad_id))
        assert status == 409 and rejected["error"]["code"] == "REMINDER_TELEGRAM"
    status, _, saved = request(owner, "POST", PATH, body=form(settings, workspace=False, telegramEndpointId=chosen))
    assert status == 200 and saved["telegramEndpointId"] == chosen and saved["telegramAvailable"] is True
    assert all(raw not in json.dumps([settings, saved, secondary]) for raw in (own, other))
    assert saved["workspace"] is False and saved["lastCheckedAt"] is None
    local = datetime.fromisoformat(saved["nextRunAt"]).astimezone(ZoneInfo("Asia/Shanghai"))
    assert (local.hour, local.minute) == (18, 5)
    assert request(owner, "GET", PATH)[2] == saved
    assert request(owner, "GET", PATH, subject="user-b")[2] == secondary
    endpoint = owner.service.tasks.get_endpoint(own, user_subject="user-a")
    McpIdentityTokenStore(owner.service.db_path).revoke(endpoint["token_id"])
    _, _, stale = request(owner, "GET", PATH)
    assert stale["telegramAvailable"] is False and not stale["telegramOptions"]
    assert stale["lastStatus"] == "endpoint_unavailable" and stale["nextRunAt"] is None
    assert request(owner, "POST", PATH, body=form(stale, workspace=False, telegramEndpointId=chosen))[0] == 409
    disable = form(stale, enabled=False, workspace=False, backgroundAllowed=False)
    status, _, stopped = request(owner, "POST", PATH, body=disable)
    assert status == 200 and not stopped["enabled"] and stopped["telegramEndpointId"] is None


def test_reminder_rebinding_same_endpoint_invalidates_open_form_and_saved_consent(owner):
    endpoint = bind_telegram(owner, "user-a", "10301")
    settings = request(owner, "GET", PATH)[2]
    first = form(settings, workspace=False, telegramEndpointId=settings["telegramOptions"][0]["id"])
    assert bind_telegram(owner, "user-a", "10301") == endpoint
    status, _, rejected = request(owner, "POST", PATH, body=first)
    assert status == 409 and rejected["error"]["code"] == "REMINDER_TELEGRAM"
    settings = request(owner, "GET", PATH)[2]
    assert settings["version"] == first["expectedVersion"] and not settings["enabled"]
    old = settings["telegramOptions"][0]["id"]
    status, _, saved = request(owner, "POST", PATH, body=form(settings, workspace=False, telegramEndpointId=old))
    assert status == 200 and saved["telegramAvailable"]
    pending_edit = form(saved, time="18:10", workspace=False)
    # Runtime identity changed behind an open form. The endpoint and settings
    # version are unchanged, so only the original binding proof catches it.
    assert bind_telegram(owner, "user-a", "10301") == endpoint
    status, _, rejected = request(owner, "POST", PATH, body=pending_edit)
    assert status == 409 and rejected["error"]["code"] == "REMINDER_TELEGRAM"
    stale = request(owner, "GET", PATH)[2]
    assert stale["version"] == saved["version"] and stale["time"] == saved["time"]
    assert stale["telegramAvailable"] is False and stale["nextRunAt"] is None
    assert stale["lastStatus"] == "endpoint_unavailable"
    new = stale["telegramOptions"][0]["id"]
    assert new and new != old and endpoint not in json.dumps(stale)
    status, _, renewed = request(owner, "POST", PATH, body=form(stale, workspace=False, telegramEndpointId=new))
    assert status == 200 and renewed["telegramAvailable"] and renewed["telegramEndpointId"] == new
    assert renewed["version"] > saved["version"] and renewed["nextRunAt"]


def test_concurrent_setting_changes_preserve_only_one_owner_version(owner):
    settings = request(owner, "GET", PATH)[2]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda time: request(owner, "POST", PATH, body=form(settings, time=time)),
                                ("16:00", "17:30")))
    assert sorted(status for status, _, _ in results) == [200, 409]
    assert [body["error"]["code"] for status, _, body in results if status == 409] == ["REMINDER_VERSION"]
    winner, = [body for status, _, body in results if status == 200]
    assert winner["version"] == settings["version"] + 1
    assert request(owner, "GET", PATH)[2] == winner
