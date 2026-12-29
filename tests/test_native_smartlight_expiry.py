"""Live-session expiry at Central with isolated adapters and real native receipts."""
from contextlib import nullcontext
import json
import os
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from agentbridge.adapters.base import AdapterLoginRequired
from agentbridge.adapters.smartlight import SmartlightCentralAdapter
from agentbridge.core import conversation_tool_catalog as catalog
from tests.authorization_fixtures import grant_permissions
from tests.support.native_tool_scenarios import OWNER
from tests.test_native_cross_endpoint import ENDS, _checked, _finish, _hash, _step, conversation  # noqa: F401

PROMPT = "查智慧照明 RTU 状态列表，按该设备型号查语雀。"
RTU = "smartlight_rtu_status_list"


@pytest.fixture
def lab(conversation, monkeypatch):
    service, start, visible = conversation
    routes = [dict(r, smartlight=True, links=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    adapter = SmartlightCentralAdapter(base_url="https://lighting.invalid/smartlight")
    monkeypatch.setitem(service._adapters_by_system, "smartlight", adapter)
    worker = Mock(spec=["restore_session_state", "capture_session_state"],
                  capture_session_state=lambda: {"cookies": []})
    monkeypatch.setitem(service._worker_factories_by_system, "smartlight", lambda *_: nullcontext(worker))
    sid = service.sessions.get_or_create(user_subject=OWNER, system_id="smartlight",
                                         expected_principal_ref=OWNER)["session_id"]
    service.sessions.activate(sid, observed_principal_ref=OWNER)
    service.session_states.save(sid, {"cookies": []})
    return service, start, visible, sid, adapter


def _request(op, view, *keys):
    return dict(**_checked(op, view), batchId=uuid4().hex, calls=[
        dict(key=key, args={}, callId=uuid4().hex, nativeId=uuid4().hex) for key in keys])


@pytest.mark.parametrize("endpoint", ENDS)
def test_first_expired_read_only_delivers_fixed_login_notice(lab, monkeypatch, endpoint):
    service, start, visible, sid, adapter = lab
    invoke = Mock(side_effect=AdapterLoginRequired("private-marker"))
    monkeypatch.setattr(adapter, "invoke_capability", invoke)
    login = Mock()
    monkeypatch.setattr(service, "start_login", login)
    op, view = start(endpoint, PROMPT)
    request = _request(op, view, RTU)
    reply = op("toolStep", **request)
    assert service.sessions.get(sid)["state"] == "expired"
    assert reply["mode"] == "direct" and "toolSession" not in reply
    text = reply["directReply"]
    assert "登录照明" in text and "private-marker" not in str(reply)
    assert op("toolStatus", **request) == op("toolStep", **request) == reply
    invoke.assert_called_once()
    login.assert_not_called()
    finish = {k: v for k, v in request.items() if k not in {"batchId", "calls"}}
    finish["snapshotId"] = reply["snapshotId"]
    assert not op("finish", **finish, answer="成功")["allowed"]
    assert op("finish", **finish, answer=text)["allowed"]
    assert op("deliver", answerHash=_hash(text))["allowed"]
    assert text in visible()
    with service.workspace._connect() as db:
        assert [tuple(r) for r in db.execute("SELECT name,state FROM conversation_tool_calls")] == [(RTU, "done")]
        assert not db.execute("SELECT 1 FROM conversation_tool_links").fetchone()
        assert not db.execute("SELECT 1 FROM auth_challenges").fetchone()
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
    service.sessions.activate(sid, observed_principal_ref=OWNER)
    assert not op("deliver", answerHash=_hash(text)).get("allowed")
    assert not visible()


def test_expiry_cannot_rebind_an_inherited_read(lab, monkeypatch):
    service, start, visible, sid, adapter = lab
    first, view = start("pi-telegram", PROMPT)
    with patch.object(service, "invoke", return_value=dict(status="succeeded", result=dict(items=[]))):
        view, _ = _step(first, view, RTU, {})
    _finish(first, view, "没有匹配的设备。")
    op, view = start("pi-telegram", "继续查看刚才的设备")
    assert "没有匹配的设备" in str(view["toolSession"]["history"])
    invoke = Mock(side_effect=AdapterLoginRequired("private-marker"))
    monkeypatch.setattr(adapter, "invoke_capability", invoke)
    assert op("toolStep", **_request(op, view, RTU))["mode"] == "stop"
    invoke.assert_called_once()
    # The inherited in-flight turn stops and never rebinds, while the earlier
    # answered turn remains visible under same-principal cookie expiry.
    shown = visible()
    assert "没有匹配的设备。" in shown and "继续查看刚才的设备" not in shown
    with service.workspace._connect() as db:
        assert db.execute("SELECT count(DISTINCT session_pin) FROM conversation_tool_runs").fetchone()[0] == 1


@pytest.mark.parametrize("key", [RTU, "smartlight_session_status"])
def test_discovery_does_not_consume_first_read(lab, monkeypatch, key):
    service, start, _, sid, adapter = lab
    op, view = start("pi-telegram", PROMPT)
    for name, args in [("discover", {"domain": "smartlight"}), ("describe", {"keys": [key]})]:
        request = _request(op, view, name)
        request["calls"][0]["args"] = args
        view = op("toolStep", **request)
        assert view["mode"] == "continue"

    def expire(**kwargs):
        service.sessions.mark_expired(sid)
        return {"status": "expired", "detail": "private-marker"}

    monkeypatch.setattr(service, "session_status", expire)
    monkeypatch.setattr(adapter, "invoke_capability", Mock(side_effect=AdapterLoginRequired("private-marker")))
    result = op("toolStep", **_request(op, view, key))
    assert result["mode"] == "direct" and "登录照明" in result["directReply"]
    assert "private-marker" not in str(result)


@pytest.mark.parametrize("failure", ["prior", "group", "rebind", "generation", "revoked", "off", "unknown", "success"])
def test_other_authority_changes_and_previous_results_still_stop(lab, monkeypatch, failure):
    service, start, visible, sid, _ = lab
    op, view = start("pi-telegram", PROMPT)
    if failure == "prior":
        monkeypatch.setattr(service, "invoke", lambda **kw: dict(status="succeeded", result=dict(items=[])))
        view, _ = _step(op, view, RTU, {})

    def changed(**kwargs):
        if failure == "rebind":
            service.sessions.rebind_expected_principal(sid, expected_principal_ref="another", reason="test")
        else:
            service.sessions.mark_expired(sid)
        if failure == "generation":
            service.sessions.activate(sid, observed_principal_ref=OWNER)
            service.sessions.mark_expired(sid)
        elif failure == "revoked":
            grant_permissions(service.user_grants, OWNER, [])
        elif failure == "off":
            monkeypatch.delenv(catalog.ROUTES)
        elif failure == "unknown":
            return dict(status="unknown", error={"code": "LOGIN_REQUIRED"})
        elif failure == "success":
            return dict(status="succeeded", result=dict(items=[]))
        return dict(status="requires_user_action", error={"code": "LOGIN_REQUIRED"})

    invoke = Mock(side_effect=changed)
    monkeypatch.setattr(service, "invoke", invoke)
    keys = [RTU, RTU] if failure == "group" else [RTU]
    request = _request(op, view, *keys)
    assert op("toolStep", **request)["mode"] == "stop"
    assert not visible()
    invoke.assert_called_once()
    with service.workspace._connect() as db:
        assert db.execute("SELECT phase FROM conversation_tool_runs").fetchone()[0] == "stopped"
        if failure == "rebind":
            assert service.sessions.get(sid)["expected_principal_ref"] == "another"


@pytest.mark.parametrize("keys", [
    (RTU, "oa_workflow_pending_list"),
    ("oa_workflow_pending_list", RTU),
    ("oa_workflow_pending_list", RTU, catalog.PROFILE),
])
def test_first_expiry_preserves_other_actions_and_final_text(lab, monkeypatch, keys):
    service, start, _, sid, _ = lab
    routes = [dict(r, oa=True, autonomy=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    called = []

    def read(**kwargs):
        name = kwargs["capability_name"]
        called.append(name)
        if name == "oa.workflow.pending.list":
            return dict(status="succeeded", result=dict(collection="pending", items=[dict(title="设备巡检", affair_id="31")]))
        assert name == "smartlight.rtu.status.list"
        service.sessions.mark_expired(sid)
        return dict(status="requires_user_action", error=dict(code="LOGIN_REQUIRED"))

    monkeypatch.setattr(service, "invoke", read)
    op, view = start("pi-web", PROMPT)
    request = _request(op, view, *keys)
    result = op("toolStep", **request)
    assert result["mode"] == "continue" and op("toolStatus", **request) == result
    outputs = [json.loads(r["content"]) for r in result["toolSession"]["groups"][-1]["results"]]
    assert outputs[keys.index(RTU)]["status"] == "login_required"
    assert outputs[keys.index("oa_workflow_pending_list")]["returnedItemCount"] == 1
    result = op("toolStep", **_request(op, result, catalog.PROFILE))
    assert result["mode"] == "continue"
    _finish(op, result, "有一条待办。照明登录已过期。")
    assert len(called) == 2
    with service.workspace._connect() as db:
        assert [r[0] for r in db.execute("SELECT kind FROM conversation_actions")] == ["login"]
        assert not db.execute("SELECT 1 FROM conversation_tool_links WHERE domain='smartlight'").fetchone()
        pin_row = db.execute("SELECT session_pin FROM conversation_tool_runs").fetchone()
        assert pin_row and pin_row[0].startswith("oa:")
    # Completing Smartlight login (bumping authority_generation) must NOT hide turns that read zero Smartlight data.
    service.sessions.activate(sid, observed_principal_ref=OWNER)
    assert "有一条待办。照明登录已过期。" in lab[2]()


def test_autonomous_login_only_expiry_stays_visible_after_relogin(lab, monkeypatch):
    service, start, visible, sid, _ = lab
    routes = [dict(r, autonomy=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))

    def read(**kwargs):
        service.sessions.mark_expired(sid)
        return dict(status="requires_user_action", error=dict(code="LOGIN_REQUIRED"))

    monkeypatch.setattr(service, "invoke", read)
    op, view = start("pi-web", PROMPT)
    result = op("toolStep", **_request(op, view, RTU))
    assert result["mode"] == "continue"
    _finish(op, result, "照明登录已过期，请点击安全登录卡。")
    with service.workspace._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_tool_links WHERE domain='smartlight'").fetchone()
        assert db.execute("SELECT session_pin FROM conversation_tool_runs").fetchone()[0] is None
    service.sessions.activate(sid, observed_principal_ref=OWNER)
    assert "照明登录已过期，请点击安全登录卡。" in visible()
