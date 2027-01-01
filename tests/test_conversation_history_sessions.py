"""Login recovery through the real synthetic card coordinator and the Web timeline."""
import pytest

from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.test_conversation_controlled_actions import displayed, view as page
from tests.test_native_cross_endpoint import _finish
from tests.test_native_form_proposals import OWNER, ephemeral_key, lab, open_proposals, shared_oa, start
from tests.test_native_multisource import OA, _group
from tests.test_native_revalidation import ANSWER, OTHER


@pytest.mark.parametrize("entry", ["verified", "direct", "query", "status"])
def test_login_response_lost_preserves_only_original_session_notice(lab, open_proposals, monkeypatch, entry):
    service = lab.service

    def change(*missing):
        grant_permissions(service.user_grants, OWNER, set(PERMISSIONS) - set(missing))

    def visible():
        return [m["text"] for m in page(lab)["messages"]]

    session = service.sessions.find(user_subject=OWNER, system_id="oa")
    sid = session["session_id"]
    change(OTHER)
    original, invoke = service.start_login, service.invoke
    started = []

    def lost(**kw):
        started.append(kw["task_id"])
        if entry == "verified":
            service.sessions.activate(sid, observed_principal_ref=session["expected_principal_ref"], source="login_reuse")
        else:
            assert original(**kw)["interaction"]
        raise TimeoutError

    def expire(**kw):
        service.sessions.mark_expired(sid)
        return dict(status="requires_user_action", error=dict(code="LOGIN_REQUIRED"))

    monkeypatch.setattr(service, "start_login", lost)
    if entry == "query":
        monkeypatch.setattr(service, "invoke", expire)
    elif entry == "status":
        def status(**kw):
            expire()
            return dict(status="expired")
        monkeypatch.setattr(service, "session_status", status)
    elif entry == "direct":
        expire()
    op, view = open_proposals("核对办公系统访问情况")
    key = {"query": OA, "status": "oa_session_status"}.get(entry, "oa_session_login")
    view, (notice,) = _group(op, view, (key, {}))
    assert len(started) == (0 if entry == "status" else 1)
    if entry == "status":
        assert notice["status"] == "login_required" and not notice.get("loginCardPrepared")
        assert "登录" in notice["nextStep"]
    elif entry == "verified":
        assert notice["status"] == "active"
    else:
        assert notice.get("loginCardPrepared") or notice.get("cardPrepared")
    _finish(op, view, "核对登录情况完毕。")
    if entry != "verified":
        service.sessions.activate(sid, observed_principal_ref=session["expected_principal_ref"])
    monkeypatch.setattr(service, "invoke", invoke)
    op, view = open_proposals("重新核对办公待办")
    view, (result,) = _group(op, view, (OA, {}))
    assert result["status"] == "succeeded"
    _finish(op, view, ANSWER)
    displayed(lab)
    change()
    assert "核对登录情况完毕。" in visible() and ANSWER in visible()
    change("oa.workflow.read")
    assert ANSWER not in visible()
    assert ("核对登录情况完毕。" in visible()) == (entry != "query")
    change()
    assert ANSWER not in visible()
    service.sessions.rebind_expected_principal(sid, expected_principal_ref="other", reason="fixture")
    service.sessions.rebind_expected_principal(sid, expected_principal_ref=session["expected_principal_ref"], reason="fixture")
    service.sessions.activate(sid, observed_principal_ref=session["expected_principal_ref"])
    assert "核对登录情况完毕。" not in visible()
    with service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
    assert len(started) == (0 if entry == "status" else 1)
