"""Synthetic field cards, composable proposals and version-specific assistant choices."""
import json

import pytest

from agentbridge.core import conversation_tool_authoring as author, conversation_tool_catalog as catalog
from agentbridge.core import conversation_tool_preferences as prefs, conversation_tool_proposal as forms
from tests.support.native_actions import confirm
from tests.support.native_tool_scenarios import OWNER
from tests.test_native_authoring import client as editor, PROPOSAL, seed
from tests.test_native_form_proposals import lab, shared_oa, start, open_proposals, ephemeral_key, _request, finish, current


@pytest.mark.parametrize("cap,text,value", [
    (forms.TRIP, "准备出差申请草稿，是否有直接上级：否", False),
    (forms.TRIP_SUBMIT, "准备出差申请正式提交核对卡，我有直属领导", True),
    (forms.LEAVE, "准备请假申请草稿，是否有直接上级：是", True),
    (forms.LEAVE_SUBMIT, "准备请假申请正式提交核对卡，没有直接上级", False),
])
def test_supervisor_on_original_pending_card(lab, open_proposals, monkeypatch, cap, text, value):
    from agentbridge.adapters import seeyon_business_trip, seeyon_leave
    key = forms.prepare.KEYS[cap]
    original = lab.service.invoke
    items = [dict(template_id=getattr(module, prefix + "_TEMPLATE_ID"),
                  title=getattr(module, prefix + "_TEMPLATE_TITLE"), form_app_id=getattr(module, prefix + "_FORM_APP_ID"))
             for module, prefix in ((seeyon_business_trip, "BUSINESS_TRIP"), (seeyon_leave, "LEAVE"))]

    def invoke(**kw):
        if kw["capability_name"] == "oa.template.list":
            return dict(status="succeeded", result=dict(items=items))
        assert kw["arguments"]["has_direct_supervisor"] is value
        return original(**kw)

    monkeypatch.setattr(lab.service, "invoke", invoke)
    op, view = open_proposals(text)
    answer, task = finish(lab, op, _request(op, view, key, mode="prepare", has_direct_supervisor=value))
    assert task and "尚未提交" in answer and not lab.transport.write_calls
    submission = lab.service.field_submissions.get(current(lab.service, task)[2])
    choice, = [item for item in submission["form_schema"]["fields"] if item["name"] == "has_direct_supervisor"]
    assert str(choice["value"]).lower() == str(value).lower()


def test_boolean_is_not_default_or_inferred_from_material():
    for value in ("false", 0, 1, None):
        with pytest.raises(ValueError):
            forms.validate(forms.prepare.KEYS[forms.TRIP], dict(mode="preview", has_direct_supervisor=value))
    for value in (True, False):
        candidate = forms._form(forms.LEAVE, {}, dict(has_direct_supervisor=value))
        assert dict(candidate.ordinary)["has_direct_supervisor"] is value
    form = forms._form(forms.LEAVE, {}, {})
    assert not form.ordinary
    preview = forms._preview(forms.LEAVE, {})["result"]
    assert "has_direct_supervisor" in preview["missingOnCard"]


def test_multiple_slots_derive_only_from_typed_arguments():
    args = dict(start_time="2026-10-21 09:00", end_time="2026-10-21 10:00")
    first = forms._form(forms.prepare.ROOM, {}, dict(mode="preview", **args))
    second = forms._form(forms.prepare.ROOM, {}, dict(args, mode="prepare", end_time="2026-10-21 11:00"))
    assert first.schedule != second.schedule
    for extra in ({"sourceText": "准备会议"}, {"confirmed": True}, {"actionId": "fake"}, {"submitted": False}):
        with pytest.raises(ValueError):
            forms.validate(forms.prepare.KEYS[forms.prepare.ROOM], dict(mode="prepare", **args, **extra))


def test_history_requires_exact_typed_reference():
    item = dict(title="合成流程", kind="rowRef", position=2, ticket=1, historical=True, target="A")
    state = dict(private=dict(proposalRows=dict(a=item, b=dict(item, ticket=2, target="B"))))
    assert forms.targets.target(state, "a", "rowRef") == "A"
    assert forms.targets.target(state, "b", "rowRef") == "B"
    for ref, kind in (("a", "applicationRef"), ("c", "rowRef"), ("", "rowRef")):
        with pytest.raises(ValueError):
            forms.targets.target(state, ref, kind)


def test_compare_original_draft_without_save(editor, monkeypatch):
    c = editor
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(c.rule, autonomy=True)]))
    target = seed(c)
    c.open("对比两个版本的助手草稿")
    answer, = c.call((author.INSPECT, dict(**target, proposal=dict(PROPOSAL, instructions="这版需要逐项核实。"))))
    diff = answer["result"]["candidate"]
    assert diff["changedResources"] == ["SKILL.md"] and not diff["saved"]
    assert c.service.skill_authoring.get(OWNER, target["draft_id"])["revision"] == 1


def test_feedback_for_original_sample_after_revision(editor, monkeypatch):
    c = editor
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(c.rule, autonomy=True)]))
    target = seed(c)
    manager = c.service.skill_authoring
    trial = manager.test_start(OWNER, **target, request_key="fixture:trial", profile="use", prompt="合成输入")
    manager.test_result(OWNER, test_id=trial["test_id"], output="合成输出")
    revised = manager.save(OWNER, **target, proposal=dict(PROPOSAL, instructions="第二版核验"), request_key="seed:edit")
    skill_id = revised["skill_id"]
    c.open(f"助手反馈 {skill_id} use 有用，试用编号{trial['test_id']}")
    result, = c.call((author.GET, dict(draft_id=target["draft_id"])))
    original, = result["result"]["tests"]
    assert original["version"] == "draft:1"
    feedback = dict(skill_id=skill_id, profile="use", version=original["version"], rating="useful",
                    sampleRef=original["sampleRef"])
    recorded = confirm(c, (prefs.FEEDBACK, feedback))
    assert recorded["result"]["version"] == "draft:1"
    with pytest.raises(ValueError):
        prefs.validate(prefs.FEEDBACK, dict(feedback, taskRef="e" * 32))


def test_shared_review_uses_named_opaque_recipient_and_never_grants(editor, monkeypatch):
    from tests.test_workspace import _create_account
    c = editor
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(c.rule, autonomy=True)]))
    _create_account(c.service, user_subject="other-assistant-user", username="secondreader", endpoint_key="web:second")
    target = seed(c)
    manager = c.service.skill_authoring
    trial = manager.test_start(OWNER, **target, request_key="fixture:trial", profile="use", prompt="合成输入")
    manager.test_result(OWNER, test_id=trial["test_id"], output="合成输出")
    c.open("请送审助手草稿“汇总演练”，共享给secondreader")
    result, = c.call((prefs.RECIPIENTS, {}))
    person, = [item for item in result["result"]["items"] if item["name"] == "secondreader"]
    assert set(person) == {"name", "recipientRef"}
    c.call((author.INSPECT, dict(draft_id=target["draft_id"])))
    reviewed = confirm(c, (author.SUBMIT, dict(**target, audienceRefs=[person["recipientRef"]],
                                           reason="合成送审", expected_report_job_id=None)))
    assert not reviewed["result"]["published"]
    entry, = c.rows("SELECT audience_json FROM skill_review_requests WHERE reason='合成送审'")
    assert set(json.loads(entry["audience_json"])) == {OWNER, "other-assistant-user"}
    assert not c.rows("SELECT * FROM skill_publications WHERE request_id='" + reviewed["result"]["request_id"] + "'")


def test_legacy_catalog_never_advertises_unavailable_effect_arguments(editor, monkeypatch):
    from agentbridge.core import conversation_tool_plans as plans
    monkeypatch.setattr(plans, "_identity", lambda *a: {"scopes": ["oa:read"]})
    expected = {author.LIST: {"taskCode", "includeSources"}, author.SAVE: {"taskRef", "taskRefs"},
                author.SUBMIT: {"audienceRefs"}, author.evaluations.GENERATE: {"taskRefs"},
                author.INSPECT: {"proposal", "expected_revision"}, prefs.FEEDBACK: {"taskRef", "sampleRef"},
                plans.PREPARE: {"windows", "previewRef"}}
    for autonomous in (False, True, False):
        route = dict(editor.rule, autonomy=autonomous, plans=True, planManage=True, oa=True)
        tools = {item["name"]: item for adapter in (author, plans)
                 for item in adapter.definitions(editor.service, OWNER, editor.token, route)}
        for key, extras in expected.items():
            available = tools[key]["parameters"]["properties"].keys()
            assert "sourceText" not in available
            assert extras & available == (extras if autonomous else set())
        assert ("$defs" in tools[author.INSPECT]["parameters"]) == autonomous
        if not autonomous:
            assert author.PREVIEW not in tools and plans.PREVIEW not in tools
            assert all("Ref" not in tools[key]["description"] for key in expected)


@pytest.mark.parametrize("changed", [False, True])
def test_review_of_ten_recipients_includes_owner_and_last_account(editor, monkeypatch, changed):
    from tests.support.native_display import direct
    from tests.support.web_items import present, post
    from tests.test_workspace import _create_account
    from agentbridge.workspace.stores import WorkspaceConflictError

    c = editor
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(c.rule, autonomy=True)]))
    owners = {f"reader{i:02}": f"synthetic-{i:02}" for i in range(10)}
    for name, uid in owners.items():
        _create_account(c.service, user_subject=uid, username=name, endpoint_key=f"web:{name}")
    target = seed(c)
    manager = c.service.skill_authoring
    trial = manager.test_start(OWNER, **target, request_key="fixture:review", profile="use", prompt="合成输入")
    manager.test_result(OWNER, test_id=trial["test_id"], output="合成输出")
    c.open("送审助手草稿，共享给 " + "、".join(owners))
    result, = c.call((prefs.RECIPIENTS, {}))
    refs = {p["name"]: p["recipientRef"] for p in result["result"]["items"]}
    c.call((author.INSPECT, dict(draft_id=target["draft_id"])))
    answer = direct(c, c.op, c.reply, author.SUBMIT, dict(**target, audienceRefs=[refs[n] for n in owners],
           reason="多人送审验收", expected_report_job_id=None), False, display="card")
    (item, body), = present(c.service, OWNER)
    assert "确认项 · 送审助手草稿" in answer and "核对卡" not in answer
    assert "共享范围：共 11 项" in item["overview"] and "〔1〕本人" in item["summary"]
    assert "〔11〕reader09" in item["summary"] and all(name in item["summary"] for name in owners)
    assert not any(r in item["summary"] for r in refs.values())
    if changed:
        with c.service.tasks._connect() as db:
            db.execute("UPDATE workspace_accounts SET username='renamed' WHERE username='reader09'")
        with pytest.raises(WorkspaceConflictError):
            post(c.service, OWNER, body, decision="confirm")
        assert not c.rows("SELECT * FROM skill_review_requests WHERE reason='多人送审验收'")
        return
    post(c.service, OWNER, body, decision="confirm")
    review, = c.rows("SELECT audience_json FROM skill_review_requests WHERE reason='多人送审验收'")
    assert set(json.loads(review["audience_json"])) == {OWNER, *owners.values()}
    assert not c.rows("SELECT * FROM skill_publications JOIN skill_review_requests USING(request_id) WHERE reason='多人送审验收'")
