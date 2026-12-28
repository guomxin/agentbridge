"""Ordinary, multi-read native proposals and verified, no-commit handoffs."""
import json
import os
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_proposal as proposals
from agentbridge.core import conversation_tool_prepare as forms
from tests.test_native_cross_endpoint import _checked, _step, _finish
from tests.test_native_trusted_routes import lab, shared_oa, start, finish, current, OWNER, ephemeral_key


@pytest.fixture
def open_proposals(lab, start, monkeypatch, ephemeral_key):
    from agentbridge.core import conversations, conversation_heads
    from agentbridge.core.store_transactions import store_transaction
    with store_transaction(lab.service.tasks) as db:
        conversation_heads.activate(db, OWNER, conversations.endpoints(db, OWNER))
    route, = json.loads(os.environ[catalog.ROUTES])
    route.pop("subject")
    route.update(links=True)
    monkeypatch.setenv(catalog.ROUTES, json.dumps(
        dict(version=2, subjects=[OWNER, "second-synthetic"], routes=[route])))
    return start


def _request(op, view, key, **args):
    assert key in {s["name"] for s in view["toolSession"]["tools"]}
    call = dict(key=key, args=args, nativeId=uuid4().hex, callId=uuid4().hex)
    return dict(**_checked(op, view), calls=[call], batchId=uuid4().hex)


@pytest.mark.parametrize("limits", [{}, {"noSend": True}, {"noHistory": True}, {"noSend": True, "noHistory": True}])
def test_preview_then_prepare_meeting(lab, open_proposals, monkeypatch, limits):
    prompt = "新建 OA 会议，2026-10-21 10:00 至 11:00，主题是周报"
    op, view = open_proposals(prompt, turn_limits=limits)
    key = forms.KEYS[forms.MEETING]
    assert {"oa_meeting_room_availability_list", key, forms.KEYS[forms.ROOM]} <= {
        t["name"] for t in view["toolSession"]["tools"]}
    view, preview = _step(op, view, key, dict(mode="preview", subject="周报"))
    assert preview["preview"] and not preview["created"]
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_business_tasks").fetchone()
    sent = []
    real = lab.service.invoke

    def invoke(**kwargs):
        sent.append((kwargs["capability_name"], kwargs["arguments"]))
        return real(**kwargs)

    monkeypatch.setattr(lab.service, "invoke", invoke)
    data = _request(op, view, key, mode="prepare", subject="周报")
    answer, task = finish(lab, op, data)
    assert task and "尚未提交" in answer
    assert current(lab.service, task)[1]["canCancel"]
    assert sent == [(forms.MEETING, dict(subject="周报", start_time="2026-10-21 10:00", end_time="2026-10-21 11:00"))]


@pytest.mark.parametrize("form,prompt,fields", [
    (proposals.TRIP, "请帮我准备出差申请草稿，明天从上海去北京，坐火车",
     dict(origin="上海", destination="北京", travel_mode="火车")),
    (proposals.TRIP_SUBMIT, "准备出差申请正式提交核对卡，明天从上海去北京，坐火车",
     dict(origin="上海", destination="北京", travel_mode="火车")),
    (proposals.LEAVE, "请帮我准备请假申请草稿，明天上午请事假", dict(leave_type="事假")),
    (proposals.LEAVE_SUBMIT, "准备请假申请正式提交核对卡，明天上午请事假", dict(leave_type="事假")),
    (proposals.PUNCH, "请帮我准备补签申请草稿，原因是忘记打卡", dict(reason_type="忘记打卡")),
    (forms.ROOM, "帮我预订明天上午9点到10点的会议室，用途是周会", dict(purpose="周会")),
    (forms.LOG, "帮我新建泰华昨天的工作日志，工时8小时", dict(hours=8)),
    (proposals.REMARK, "准备修改RTU告警备注编号a123核对卡，备注是已派员核查", dict(alarm_id="a123", remark="已派员核查")),
])
def test_ordinary_fields_can_seed_real_adapter_without_commit(lab, open_proposals, monkeypatch, form, prompt, fields):
    from agentbridge.adapters import seeyon_business_trip, seeyon_leave, seeyon_missed_punch
    if form == proposals.REMARK:
        lab.smartlight.add_alarm("a123")
    items = [dict(template_id=getattr(module, key + "_TEMPLATE_ID"), title=getattr(module, key + "_TEMPLATE_TITLE"),
                  form_app_id=getattr(module, key + "_FORM_APP_ID")) for module, key in (
                      (seeyon_business_trip, "BUSINESS_TRIP"), (seeyon_leave, "LEAVE"),
                      (seeyon_missed_punch, "MISSED_PUNCH"))]
    sent = []
    real = lab.service.invoke

    def invoke(**kwargs):
        if kwargs["capability_name"] == "oa.template.list":
            return dict(status="succeeded", result=dict(items=items))
        sent.append((kwargs["capability_name"], kwargs["arguments"]))
        return real(**kwargs)

    monkeypatch.setattr(lab.service, "invoke", invoke)
    op, view = open_proposals(prompt)
    answer, task = finish(lab, op, _request(op, view, forms.KEYS[form], mode="prepare", **fields))
    assert task and "尚未提交" in answer
    assert len(sent) == 1 and sent[0][0] == form and fields.items() <= sent[0][1].items()
    assert current(lab.service, task)[1]["canCancel"]
    assert not lab.transport.write_calls


@pytest.mark.parametrize("kind", ["sent", "applications"])
def test_read_and_prepare_from_shown_order(lab, open_proposals, monkeypatch, kind):
    lab.oa.data["applications"].append(dict(roomAppId="a123", roomId="synthetic-cancel-room",
        roomName="合成待撤销会议室", meetingId="", meetingName="", description="合成独立申请",
        startDatetime=1792562400000, endDatetime=1792566000000, appStatus=0, appStatusName="待审核", usedStatusDisplay=0))
    lab.oa.data.setdefault("sent", []).append(dict(affairId="a123", summaryId="synthetic-summary",
        processId="synthetic-process", subject="出差申请", createDate="2026-10-15", currentNodesInfo="合成处理人",
        bodyType="20", templeteId="synthetic-revoke-template", formAppId="synthetic-revoke-form",
        formRecordid="synthetic-revoke-record-a123", flowFinished=False, state=0, subState=0, subStateName="",
        summaryState=0, affairState=2))
    lab.oa.data.setdefault("revoke_eligibility", {})["a123"] = dict(ready=True, secret_message="", repeal_message="", affair_message="")
    lab.oa.persist()
    if kind == "sent":
        key, name, field = "oa_workflow_sent_list", proposals.REVOKE, "rowRef"
        query, args = "查我刚发起的 OA 流程", {}
        raw = dict(collection="sent", items=[dict(affair_id="a123", title="出差申请", date="2026-10-15")])
        answer = "查询到已发流程 1 项。1. 出差申请，进行中。"
        next_question = "撤回我刚提交的那份出差申请，只准备核对卡，撤回原因是内容有误"
        payload = dict(repeal_comment="内容有误")
    else:
        key, name, field = "oa_meeting_room_my_applications_list", proposals.CANCEL, "applicationRef"
        query, args = "查我的 OA 会议室申请", dict(usage_start_date="2026-10-21")
        raw = dict(items=[dict(room_name="合成待撤销会议室", application_id="a123"),dict(room_name="另一会议室", application_id="a124")])
        answer = "我的会议室申请共两项。1. 另一会议室，已批准。2. 合成待撤销会议室，待审批。"
        next_question = "取消刚才第 2 条会议室申请，原因是会议延期"
        payload = dict(cancellation_reason="会议延期")
    calls = []
    real = lab.service.invoke

    def invoke(**kw):
        if kw["capability_name"] == name:
            calls.append(kw["arguments"])
            return real(**kw)
        return dict(status="succeeded", result=raw)

    monkeypatch.setattr(lab.service, "invoke", invoke)
    op, view = open_proposals(query)
    view, result = _step(op, view, key, args)
    ref = result["items"][0][field]
    _finish(op, view, answer)
    op, view = open_proposals(next_question)
    assert ref in view["toolSession"]["system"] and "a123" not in view["toolSession"]["system"]
    written, task = finish(lab, op, _request(op, view, forms.KEYS[name], mode="prepare", **payload, **{field: ref}))
    assert task and "尚未提交" in written
    assert calls == [{forms._TARGETS[name][1]: "a123", **payload}]


def test_model_proposes_room_from_its_own_availability_read(lab, open_proposals, monkeypatch):
    prompt = "先查空闲，帮我预订 2026-10-21 09:00 至 10:00 的会议室，用途是周会"
    op, view = open_proposals(prompt)
    real = lab.service.invoke
    sent = []

    def invoke(**kw):
        if kw["capability_name"] == "oa.meeting_room.availability.list":
            return dict(status="succeeded", result=dict(rooms=[dict(
                room_name=lab.oa.data["rooms"][0]["roomName"], available=True)]))
        sent.append(kw["arguments"])
        return real(**kw)

    monkeypatch.setattr(lab.service, "invoke", invoke)
    times = dict(start_time="2026-10-21 09:00", end_time="2026-10-21 10:00")
    view, result = _step(op, view, "oa_meeting_room_availability_list", times)
    room, = result["rooms"]
    call = _request(op, view, forms.KEYS[forms.ROOM], mode="prepare", roomRef=room["roomRef"], purpose="周会")
    text, task = finish(lab, op, call)
    assert task and "尚未提交" in text and "亲自选择" in text
    assert sent == [dict(times, room=room["room_name"], purpose="周会")]


def test_relative_day_with_duration_and_nonliteral_model_suggestion(lab, open_proposals):
    prompt = "明早九点开一小时的周报会，麻烦在 OA 帮我准备会议核对卡，别提交。"
    op, view = open_proposals(prompt)
    key = forms.KEYS[forms.MEETING]
    view, suggestion = _step(op, view, key, dict(mode="preview", subject="季度复盘会"))
    assert not suggestion["verified"] and suggestion["proposed"] == {"subject": "季度复盘会"}
    text, task = finish(lab, op, _request(op, view, key, mode="prepare", subject="周报会"))
    assert task and "尚未提交" in text


@pytest.mark.parametrize("changed", ["date", "session", "grant", "prompt", "route"])
def test_frozen_request_and_identity_cannot_drift(lab, open_proposals, changed):
    op, view = open_proposals("新建 OA 会议，明早九点开一小时，主题是周报")
    call = _request(op, view, forms.KEYS[forms.MEETING], mode="prepare", subject="周报")
    with lab.service.tasks._connect() as db:
        if changed == "date":
            db.execute("UPDATE conversation_turns SET created=created-86400 WHERE id=?", (view["turnId"],))
        elif changed == "session":
            db.execute("UPDATE sessions SET authority_generation=authority_generation+1 WHERE system_id='oa'")
        elif changed == "grant":
            db.execute("UPDATE user_business_grants SET revision=revision+1 WHERE user_subject=?", (OWNER,))
        elif changed == "prompt":
            db.execute("UPDATE conversation_turns SET prompt='只查不准备' WHERE id=?", (view["turnId"],))
        else:
            open_proposals.route(trustedPrepare=False)
    assert op("toolStep", **call).get("mode") not in ("direct", "continue")
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_business_tasks").fetchone()


@pytest.mark.parametrize("prompt", [
    "不要新建 OA 会议，明早九点到十点",
    "请翻译新建 OA 会议，明早九点到十点",
    "只查空闲，预订会议室和新建 OA 会议有什么区别？明早九点到十点",
    "拟个方案，明早九点到十点开会，先不建卡",
    "新建 OA 会议，明早九点到十点，仅分析，别操作",
])
def test_analysis_cannot_create_a_card_even_on_a_bad_model_call(lab, open_proposals, prompt):
    op, view = open_proposals(prompt)
    key = forms.KEYS[forms.MEETING]
    req = _request(op, view, key, mode="prepare")
    result = op("toolStep", **req)
    assert result["mode"] == "continue"
    value = json.loads(result["toolSession"]["groups"][-1]["results"][0]["content"])
    assert value.get("executed") is False or value["result"]["created"] is False
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_business_tasks").fetchone()
        assert not db.execute("SELECT 1 FROM operations").fetchone()


@pytest.mark.parametrize("cap", [proposals.DISPOSE, proposals.REPORT, proposals.RETRACT])
def test_direct_authorization_card_needs_an_explicit_request(lab, open_proposals, cap):
    lab.smartlight.add_alarm("a123", submitted=cap == proposals.RETRACT)
    prompt = f"准备{forms._TARGETS[cap][0]}编号a123核对卡"
    key = forms.KEYS[cap]
    op, view = open_proposals("只讨论这句话，不建卡。" + prompt)
    view, candidate = _step(op, view, key, dict(mode="prepare", alarm_id="a123"))
    assert candidate["preview"] and not candidate["created"]
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_business_tasks").fetchone()
    _finish(op, view, "仅作讨论，未建卡。")
    op, view = open_proposals(prompt)
    text, task = finish(lab, op, _request(op, view, key, mode="prepare", alarm_id="a123"))
    assert task and "尚未提交" in text
    with lab.service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM write_authorizations WHERE state='pending'").fetchone()[0] == 1


@pytest.mark.parametrize("prompt", [
    "取消刚才第1和第2条会议室申请",
    "取消刚才第二条会议室申请",
    "取消刚才第一条会议室申请，即会议室乙",
])
def test_refuse_inconsistent_target_or_multiple_ordinals(prompt):
    rows = {"r1": dict(kind="applicationRef", title="会议室甲", position=1, target="a", unique=False),
            "r2": dict(kind="applicationRef", title="会议室乙", position=2, target="b", unique=False)}
    with pytest.raises(ValueError):
        proposals.targets.target(dict(private=dict(proposalRows=rows)), "r1", "applicationRef", prompt)


@pytest.mark.parametrize("prompt", [
    "准备撤回已发流程编号a123及a124核对卡",
    "准备撤回已发流程编号a123，编号a124核对卡",
    "准备撤回已发流程编号a123 ABC核对卡",
])
def test_reject_multiple_identifiers(prompt):
    with pytest.raises(ValueError):
        proposals._form(proposals.REVOKE, {}, dict(affair_id="a123"), prompt, 0)


def test_numbered_room_without_a_model_preference_and_with_a_conflicting_reference():
    prompt = "预订明早九点到十点的三号会议室"
    proposed = proposals._form(forms.ROOM, {}, {}, prompt, 0)
    assert proposed.room == "三号会议室"
    start_time, end_time = proposed.schedule
    state = dict(private=dict(oa=dict(r1=dict(
        kind="roomRef", room="2号会议室", start=start_time, end=end_time))))
    with pytest.raises(ValueError):
        proposals._form(forms.ROOM, state, dict(roomRef="r1"), prompt, 0)


@pytest.mark.parametrize("mode", ["prepare", "preview"])
@pytest.mark.parametrize("limits", [{"noFetch": True}, {"previewOnly": True}, {"noFetch": True, "previewOnly": True}])
def test_explicit_local_check_never_offers_unsafe_reads_or_persists(lab, open_proposals, monkeypatch, mode, limits):
    def unexpected(**kw):
        pytest.fail("Local checks must never reach the business adapter")

    monkeypatch.setattr(lab.service, "invoke", unexpected)
    op, view = open_proposals("明天9点至10点新建 OA 会议，主题是周报", turn_limits=limits)
    offered = {t["name"]: t for t in view["toolSession"]["tools"]}
    assert forms.KEYS[forms.MEETING] in offered
    assert "oa_workflow_detail_get" not in offered and "oa_session_login" not in offered
    assert ("oa_meeting_room_availability_list" in offered) == ("noFetch" not in limits)
    assert all(offered[key]["parameters"]["properties"]["mode"]["enum"] == ["preview"]
               for key in offered.keys() & proposals.KEYS.keys())
    view, result = _step(op, view, forms.KEYS[forms.MEETING], dict(mode=mode, subject="周报"))
    assert result["preview"] and not result["created"] and not result["submitted"]
    _finish(op, view, "仅本地核对，未创建核对卡。")
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_business_tasks").fetchone()


def test_local_worklog_preview_does_not_require_a_prior_log_review(lab, open_proposals):
    op, view = open_proposals("只做预检，不建卡，不执行。帮我新建泰华昨天的工作日志，工时7.5小时")
    view, result = _step(op, view, forms.KEYS[forms.LOG], dict(mode="preview", hours=7.5))
    assert result["preview"] and result["verified"] and not result["created"]
    _finish(op, view, "仅核对了日期和工时，没有填写日志。")
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_business_tasks").fetchone()
