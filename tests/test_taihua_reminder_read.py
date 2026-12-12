"""Real central HTTP worker, adapter and encrypted stores. Only its network transport is simulated."""
from datetime import datetime
from io import BytesIO
import json
import os
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse

import pytest

from agentbridge.browser.http import CentralHttpWorker
from agentbridge.core.taihua_reminder_read import check_access, check_log_today
from tests.authorization_fixtures import authorized_service, grant_permissions
from tests.test_central_service import BASE_URL


NOW = datetime.fromisoformat("2026-08-30T16:00:00Z")
DAY = "2026-08-31"
PRINCIPAL = "/api/users/principal"
RANGE = f"/api/work-logs/range?startDate={DAY}&endDate={DAY}"
READ = "taihua.work_log.my.read"
WATCH = "taihua.work_log.my.watch"


@pytest.fixture
def account(tmp_path, monkeypatch):
    key = tmp_path / "synthetic.key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(key))
    service = authorized_service(home=tmp_path / "home", base_url=BASE_URL, taihua_base_url="https://taihua.example.test")
    grant_permissions(service.user_grants, "user-a", [READ, WATCH])
    session = service.sessions.get_or_create(user_subject="user-a", system_id="taihua", expected_principal_ref="Alice")
    sid = session["session_id"]
    service.sessions.activate(sid, observed_principal_ref="Alice")
    service.session_states.save(sid, {"cookies": [], "http": {"authorization": "synthetic"}})
    adapter, factory = service._runtime_for_system("taihua")
    worker = factory(session, adapter)
    assert isinstance(worker, CentralHttpWorker)
    ctx = SimpleNamespace(service=service, sid=sid, adapter=adapter, calls=[], rows=[],
                          principal={"id": "111", "fullname": "Alice", "username": "alice"}, status=200)
    ctx.check = lambda **kwargs: check_log_today(service, user_subject="user-a", now=NOW, **kwargs)
    ctx.access = lambda: check_access(service, user_subject="user-a")

    def transport(request, timeout):
        assert 0 < timeout <= 15
        url = urlparse(request.full_url)
        route = url.path + ("?" + url.query if url.query else "")
        ctx.calls.append((request.method, route))
        assert url.hostname == "taihua.example.test" and request.method == "GET"
        assert route in {PRINCIPAL, RANGE}
        data = ctx.principal if route == PRINCIPAL else ctx.rows
        if isinstance(data, Exception):
            raise data
        response = BytesIO(json.dumps(data).encode())
        response.headers = {"Content-Type": "application/json"}
        response.geturl = lambda: request.full_url
        response.status = ctx.status
        return response

    worker._open = transport
    service._worker_factories_by_system["taihua"] = lambda *_: worker
    return ctx


def _log(**changes):
    return {"id": "123", "logDate": DAY, "fullname": "Alice", "userId": "111",
            "hours": 1, "content": "synthetic private value", **changes}


def test_live_empty_evidence_is_for_the_beijing_day_only_and_creates_no_business_records(account):
    ctx = account
    original = ctx.service.sessions.get(ctx.sid)
    assert ctx.access() == "ok" and not ctx.calls
    with patch.object(ctx.service, "start_login", side_effect=AssertionError("unexpected login")), \
            patch.object(ctx.service, "invoke", side_effect=AssertionError("unexpected interactive operation")):
        assert ctx.check() == "empty"
        assert ctx.calls == [("GET", PRINCIPAL), ("GET", RANGE)]
        ctx.rows = [_log()]
        assert ctx.check() == "recorded"
    assert ctx.service.sessions.get(ctx.sid) == original
    with ctx.service.tasks._connect() as db:
        for table in ("operations", "agent_tasks", "write_authorizations", "interactions", "field_submissions",
                      "business_drafts", "auth_challenges", "user_timeline"):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchone()


@pytest.mark.parametrize("permissions", [[READ], [WATCH], [], ["taihua.work_log.team.read", WATCH]])
def test_independent_watch_and_personal_read_permissions_are_both_required(account, permissions):
    grant_permissions(account.service.user_grants, "user-a", permissions)
    assert account.access() == account.check() == "permission_unavailable"
    assert not account.calls


def test_revoked_opt_in_before_or_after_list_never_reports_empty(account):
    def enabled_before_list():
        return not account.calls

    assert account.check(still_allowed=enabled_before_list) == "permission_unavailable"
    assert account.calls == [("GET", PRINCIPAL)]
    account.calls.clear()
    assert account.check(still_allowed=lambda: len(account.calls) < 2) == "permission_unavailable"
    assert account.calls == [("GET", PRINCIPAL), ("GET", RANGE)]
    account.calls.clear()
    assert account.check(still_allowed=lambda: False) == "permission_unavailable"
    assert not account.calls


@pytest.mark.parametrize("rows", [
    [_log(logDate="2026-08-30")], [_log(fullname="Other")], [_log(userId="999")],
    [_log(username="other")], [_log(hours="nan")], [_log(id="")], [_log(content="")],
    [_log(), _log(hours=2)], [{}], {}, [_log(id=str(i)) for i in range(501)],
], ids=["wrong-day", "foreign", "other-id", "other-name", "invalid-hours", "missing-id", "empty",
        "conflict", "bad-row", "bad-payload", "truncated"])
def test_bad_or_partial_rows_do_not_prove_absence(account, rows):
    account.rows = rows
    assert account.check() == "incomplete"


@pytest.mark.parametrize("changes", [{"hasMore": True}, {"truncated": True}, {"offset": 1}, {"nextOffset": 1},
                                      {"total": 1}, {"returnedCount": False}, {"coverage": {"complete": False}},
                                      {"endDate": "2026-08-30"}, {"items": None}])
def test_contradictory_empty_counts_and_filters_do_not_prove_absence(account, changes):
    original = account.adapter.list_my_logs
    with patch.object(account.adapter, "list_my_logs", side_effect=lambda *args: {**original(*args), **changes}):
        assert account.check() == "incomplete"


def test_no_session_no_network_no_login_and_no_other_users(account):
    assert check_access(account.service, user_subject="user-b") == "session_unavailable"
    assert check_log_today(account.service, user_subject="user-b", now=NOW) == "session_unavailable"
    account.service.session_states.delete(account.sid)
    assert account.access() == account.check() == "session_unavailable"
    assert not account.calls


def test_live_mismatch_quarantines_before_any_log_query(account):
    account.principal["fullname"] = "Other"
    assert account.check() == "session_unavailable"
    assert account.calls == [("GET", PRINCIPAL)]
    assert account.service.sessions.get(account.sid)["state"] == "quarantined"
    assert account.access() == "session_unavailable"


def test_confirmed_credential_loss_expires_session_without_interactive_recovery(account):
    account.status = 401
    assert account.check() == account.access() == "session_unavailable"
    assert account.service.sessions.get(account.sid)["state"] == "expired"
    assert account.calls == [("GET", PRINCIPAL)]


def test_authority_changed_during_query_discards_empty_response(account):
    original = account.adapter.list_my_logs

    def read(*args):
        result = original(*args)
        grant_permissions(account.service.user_grants, "user-a", [READ])
        grant_permissions(account.service.user_grants, "user-a", [READ, WATCH])
        return result

    with patch.object(account.adapter, "list_my_logs", side_effect=read):
        assert account.check() == "permission_unavailable"


def test_session_changed_during_query_discards_empty_response(account):
    original = account.adapter.list_my_logs

    def read(*args):
        result = original(*args)
        account.service.sessions.rebind_expected_principal(
            account.sid, expected_principal_ref="Other", reason="test")
        return result

    with patch.object(account.adapter, "list_my_logs", side_effect=read):
        assert account.check() == "session_unavailable"


def test_timeouts_busy_locks_and_bad_clock_do_not_create_or_expose_result(account, caplog):
    assert check_log_today(account.service, user_subject="user-a", now=NOW.replace(tzinfo=None)) == "failed"
    with account.service._session_mutex(account.sid):
        assert account.check() == "failed"
    assert not account.calls
    account.rows = TimeoutError("synthetic private failure")
    assert account.check() == "failed"
    assert "synthetic private failure" not in caplog.text


@pytest.mark.parametrize("changed", [False, True])
def test_existing_session_renewal_requires_reverification_even_on_empty_read(account, changed):
    original = account.adapter.list_my_logs

    def renew(worker, arguments):
        result = original(worker, arguments)
        worker.set_http_state({"authorization": "renewed-synthetic"})
        if changed:
            account.principal["id"] = "222"
        return result

    with patch.object(account.adapter, "list_my_logs", side_effect=renew):
        assert account.check() == ("session_unavailable" if changed else "empty")
    assert account.calls == [("GET", PRINCIPAL), ("GET", RANGE), ("GET", PRINCIPAL)]
    state = account.service.session_states.load(account.sid)
    assert state["http"]["authorization"] == ("synthetic" if changed else "renewed-synthetic")


def test_replacing_session_material_mid_query_refuses_empty_and_does_not_overwrite(account):
    original = account.adapter.list_my_logs
    replacement = {"cookies": [], "http": {"authorization": "other-synthetic"}}

    def replace(*args):
        result = original(*args)
        account.service.session_states.save(account.sid, replacement)
        return result

    with patch.object(account.adapter, "list_my_logs", side_effect=replace):
        assert account.check() == "session_unavailable"
    assert account.service.session_states.load(account.sid) == replacement
