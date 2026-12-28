"""OpenClaw-only authoring settings with owner-scoped revisions, no business calls."""
import json

import pytest

from tests.support.native_actions import confirm, decide

from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core import conversation_tool_preferences as prefs
from tests.support.native_tool_scenarios import OWNER, workspace
from tests.test_native_authoring import seed
from tests.test_native_tool_protocol import Host


@pytest.fixture
def client(tmp_path, monkeypatch):
    with workspace(tmp_path) as lab:
        c = Host(lab, monkeypatch)
        c.rule.update(authoring=True, authoringManage=True)
        monkeypatch.setenv(catalog.ROUTES, json.dumps([c.rule]))
        yield c


def _open(c, prompt, *keys):
    opened = c.open(prompt)
    if not set(keys) <= {t["name"] for t in opened["toolSession"]["tools"]}:
        c.call(("describe", dict(keys=list(keys))))


def _pending(c, owner=OWNER):
    a = c.service.skill_authoring
    d = seed(c, owner)
    trial = a.test_start(owner, **d, request_key="fixture:trial", profile="use", prompt="合成输入")
    a.test_result(owner, test_id=trial["test_id"], output="合成输出")
    return a.submit(owner, **d, request_key="fixture:submit", reason="private-marker", expected_report_job_id=None)


def test_withdraw_one_frozen_personal_submission(client):
    mine, other = _pending(client)["request_id"], _pending(client, "other")["request_id"]
    _open(client, "请撤回助手送审申请 " + mine, prefs.REQUESTS, prefs.WITHDRAW)
    listing, = client.call((prefs.REQUESTS, {}))
    assert mine in json.dumps(listing) and other not in json.dumps(listing)
    assert "private-marker" not in json.dumps(listing)
    response = confirm(client, (prefs.WITHDRAW, dict(request_id=mine, expected_revision=1)))
    assert response["result"]["status"] == "withdrawn"
    assert client.service.skill_authoring.reviews("other")["items"][0]["state"] == "submitted"
    assert not client.rows("SELECT * FROM operations")


@pytest.mark.parametrize("read,write,name", [
    (prefs.PREFERENCES_GET, prefs.PREFERENCES_SET, "助手自动沉淀总开关"),
    (prefs.SCOPES_GET, prefs.SCOPES_SET, "工作台助手自动沉淀"),
])
def test_owner_setting_is_explicit_versioned_and_idempotent(client, read, write, name):
    before = client.service.user_grants.get(OWNER)
    _open(client, "请开启我的" + name, read, write)
    current, = client.call((read, {}))
    assert current["result"]["revision"] == 0
    client.check()
    batch = client.batch((write, dict(enabled=True, expected_revision=0)))
    reply = client.op("toolStep", **batch)
    assert reply["mode"] == "continue" and client.op("toolStep", **batch) == reply
    client.reply = reply
    assert not client.service.skill_authoring.workbench.scopes(OWNER)["items"]
    assert not client.service.skill_authoring.preferences(OWNER)["value"]["auto_draft"]
    assert decide(client)["state"] == "completed"
    _open(client, "查看助手设置", read)
    actual, = client.call((read, {}))
    assert actual["result"]["revision"] == 1
    if write == prefs.SCOPES_SET:
        assert actual["result"]["enabled"] and not actual["result"]["effective"]
        assert not client.service.skill_authoring.preferences(OWNER)["value"]["auto_draft"]
    else:
        assert actual["result"]["value"]["auto_draft"]
        assert not client.service.skill_authoring.workbench.scopes(OWNER)["items"]
    assert not client.service.skill_authoring.workbench.scopes("other")["items"]
    assert before == client.service.user_grants.get(OWNER)
    assert not client.rows("SELECT * FROM skill_jobs")


def test_workspace_external_aba_invalidates_scope_revision(client):
    _open(client, "开启工作台助手自动沉淀", prefs.SCOPES_GET, prefs.SCOPES_SET)
    client.call((prefs.SCOPES_GET, {}))
    with client.store._connect() as db:
        scope, _ = prefs._scope(db, OWNER)
    for value in (True, False):
        client.service.skill_authoring.workbench.scopes(OWNER, scope=scope, enabled=value)
    conflict = confirm(client, (prefs.SCOPES_SET, dict(expected_revision=0, enabled=True)))
    assert conflict == {"status": "conflict"}
    assert not client.service.skill_authoring.workbench.scopes(OWNER)["items"][0]["enabled"]


def test_current_catalog_feedback_and_personal_metrics(client):
    version = client.service.skills.available_item(OWNER, "oa-work-log", "preview")["manifest"]["version"]
    _open(client, "请记录助手反馈 oa-work-log preview 有用，备注：覆盖完整", prefs.FEEDBACK, prefs.METRICS)
    args = dict(skill_id="oa-work-log", profile="preview", version=version, rating="useful", comment="覆盖完整")
    receipt = confirm(client, (prefs.FEEDBACK, args))
    assert receipt["result"]["status"] == "recorded" and "source" not in receipt["result"]
    _open(client, "查看助手反馈指标", prefs.METRICS)
    metrics, = client.call((prefs.METRICS, {}))
    assert metrics["result"]["feedback"]["useful"] == 1
    assert "覆盖完整" not in json.dumps(metrics, ensure_ascii=False)
    assert not client.service.skill_authoring.workbench.metrics("other")["feedback"]


def test_recipients_have_no_account_identifier_or_sharing_action(client, monkeypatch):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, authoringManage=False)]))
    _open(client, "查看助手可共享对象", prefs.RECIPIENTS)
    assert not {t["name"] for t in client.reply["toolSession"]["tools"]} & prefs.SINGLE_ONLY
    response, = client.call((prefs.RECIPIENTS, {}))
    assert response["result"]["submissionAudience"] == "self_only"
    assert all(set(v) == {"name"} for v in response["result"]["items"])


@pytest.mark.parametrize("name", ["nanobot", "pi"])
def test_no_openclaw_settings_on_other_hosts(client, name):
    tools = catalog.definitions(client.service, OWNER, client.token, dict(client.rule, host=name))
    assert not set(prefs.KEYS) & {tool["name"] for tool in tools}


@pytest.mark.parametrize("prompt", ["请不要开启助手自动沉淀总开关", "如何开启助手自动沉淀总开关", "关闭工作台助手自动沉淀",
                                    "请开启工作台助手自动沉淀", "请引用“开启助手自动沉淀总开关”"])
def test_no_inferred_enablement(client, prompt):
    _open(client, prompt, prefs.PREFERENCES_GET, prefs.PREFERENCES_SET)
    client.call((prefs.PREFERENCES_GET, {}))
    request, = client.call((prefs.PREFERENCES_SET, dict(enabled=True, expected_revision=0)))
    assert request["status"] == "confirmation_required"
    assert decide(client, decision="reject")["state"] == "rejected"
    assert not client.service.skill_authoring.preferences(OWNER)["value"]["auto_draft"]


@pytest.mark.parametrize("extra", [{"scope": "workspace:other"}, {"enabled": 1}, {"expected_revision": False},
                                    {"subject": "other"}, {"expected_revision": -1}])
def test_deny_caller_supplied_identity_and_untyped_setting(extra):
    with pytest.raises(ValueError):
        prefs.validate(prefs.SCOPES_SET, dict({"expected_revision": 0, "enabled": True}, **extra))
