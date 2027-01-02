"""Native proposals, trusted handoffs and synthetic one-shot authorization."""
import json
import os
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_proposal as proposals
from agentbridge.core import conversation_tool_prepare as forms
from tests.support.web_items import present, post
from tests.support.native_display import direct
from tests.test_native_cross_endpoint import _checked, _step, _finish
from tests.test_native_trusted_routes import lab, shared_oa, start, make_start, current, OWNER, ephemeral_key


@pytest.fixture
def open_proposals(lab, start, monkeypatch, ephemeral_key):
    return _autonomy(lab, start, monkeypatch)


def _autonomy(lab, start, monkeypatch):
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


SLOT = dict(start_time="2026-10-21 10:00", end_time="2026-10-21 11:00")


def finish(lab, op, data, *, owner=OWNER):
    service = lab.service
    reply = op("toolStep", **data)
    assert reply["mode"] == "continue"
    assert reply == op("toolStep", **data)
    result, = reply["toolSession"]["groups"][-1]["results"]
    assert set(result) == {"nativeId", "content"}
    output = json.loads(result["content"])
    question = output["status"] == "confirmation_required"
    if data["calls"][0]["key"] in proposals.PENDING:
        assert not question
    answer = "请本人在工作台核对操作，尚未提交。" if question else "请核对卡片，尚未提交。"
    _finish(op, reply, answer)
    if question:
        with service.tasks._connect() as db:
            assert not db.execute("SELECT 1 FROM conversation_business_tasks").fetchone()
        (item, body), = present(service, owner)
        assert item["kind"] == "confirm"
        decision = post(service, owner, body, decision="confirm")
        assert decision["state"] == "completed", decision
        output = decision["result"]
    assert output["status"] == "succeeded" and output["result"] == dict(cardPrepared=True, submitted=False)
    with service.tasks._connect() as db:
        task, = db.execute("""SELECT task_id FROM conversation_actions WHERE turn=? AND kind='card'
                          AND state='waiting' AND interaction_id IS NOT NULL""", (reply["turnId"],)).fetchone()
        for table in ("conversation_task_turns", "conversation_task_views"):
            assert not db.execute(f"SELECT 1 FROM {table} WHERE task_id=?", (task,)).fetchone()
    assert task not in str(reply)
    return answer, task


@pytest.mark.parametrize("form", [proposals.DISPOSE, proposals.REMARK])
@pytest.mark.parametrize("lost", [False, True])
def test_original_card_single_commit(lab, shared_oa, monkeypatch, ephemeral_key, form, lost):
    from agentbridge.core import conversation_execution
    from tests.test_conversation_controlled_actions import decide

    service = lab.service
    begin = _autonomy(lab, make_start(lab, monkeypatch), monkeypatch)
    lab.smartlight.add_alarm("a123")
    op, view = begin("核对这条合成告警。")
    fields = {"remark": "合成备注"} if form == proposals.REMARK else {}
    _, task = finish(lab, op, _request(op, view, forms.KEYS[form], mode="prepare", alarm_id="a123", **fields))
    (item, body), = present(service, OWNER)
    presentation = post(service, OWNER, body, action="openCard")["url"].rsplit("/", 1)[-1]
    iid = service.tasks.get_task(task, user_subject=OWNER)["current_interaction_id"]
    record = service.interactions.get(iid, user_subject=OWNER)
    key = "input_id" if form == proposals.REMARK else "authorization_id"
    aid = decide(service, {key: record["resource_id"]}, presentation)
    assert not lab.smartlight.data["writes"]
    if lost:
        lab.smartlight.data["fault"] = "lost_reply"
    conversation_execution.cycle(service)
    conversation_execution.cycle(service)
    assert len(lab.smartlight.data["writes"]) == 1
    auth = service.write_authorizations.get(aid)
    assert auth["state"] == "consumed"
    operation = auth["commit_operation_id"]
    assert service.operations.get(operation)["status"] == ("unknown" if lost else "succeeded")
    with service.tasks._connect() as db:
        effect, = db.execute("SELECT * FROM conversation_effects").fetchall()
        assert effect["action_id"] == item["actionId"] and effect["subject"] == OWNER
        assert effect["operation_id"] == operation and effect["plan_hash"] == auth["plan_hash"]
        assert effect["state"] == ("unknown" if lost else "completed")
        for table in ("conversation_task_turns", "conversation_task_views", "conversation_task_cancellations"):
            assert not db.execute(f"SELECT 1 FROM {table} WHERE task_id=?", (task,)).fetchone()
        assert not db.execute("SELECT 1 FROM conversation_pending WHERE task=?", (task,)).fetchone()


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
    data = _request(op, view, key, mode="prepare", subject="周报", **SLOT)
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
    (forms.ROOM, "帮我预订明天上午9点到10点的会议室，用途是周会", dict(purpose="周会", **SLOT)),
    (forms.LOG, "帮我新建泰华昨天的工作日志，工时8小时", dict(hours=8, log_date="2026-10-21")),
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
        raw = dict(collection="sent", coverage=dict(status="complete"), items=[dict(affair_id="a123", title="出差申请", date="2026-10-15")])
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
    from tests.test_native_actions import _group
    view, (out,) = _group(op, view, (key, args))
    ref = out["result"]["items"][0][field]
    direct(lab, op, view, "read_result", dict(resultRef=out["resultRef"],
           positions=[1] if kind == "sent" else [2, 1]), shown=False)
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
    call = _request(op, view, forms.KEYS[forms.ROOM], mode="prepare", roomRef=room["roomRef"], purpose="周会", **times)
    text, task = finish(lab, op, call)
    assert task and "尚未提交" in text
    assert sent == [dict(times, room=room["room_name"], purpose="周会")]


def test_relative_day_with_duration_and_nonliteral_model_suggestion(lab, open_proposals):
    prompt = "明早九点开一小时的周报会，麻烦在 OA 帮我准备会议核对卡，别提交。"
    op, view = open_proposals(prompt)
    key = forms.KEYS[forms.MEETING]
    view, suggestion = _step(op, view, key, dict(mode="preview", subject="季度复盘会"))
    assert not suggestion["verified"] and suggestion["proposed"] == {"subject": "季度复盘会"}
    text, task = finish(lab, op, _request(op, view, key, mode="prepare", subject="季度复盘会", **SLOT))
    assert task and "尚未提交" in text


@pytest.mark.parametrize("changed", ["date", "session", "grant", "prompt", "route"])
def test_frozen_request_and_identity_cannot_drift(lab, open_proposals, changed):
    op, view = open_proposals("新建 OA 会议，明早九点开一小时，主题是周报")
    call = _request(op, view, forms.KEYS[forms.MEETING], mode="prepare", subject="周报", **SLOT)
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
def test_preview_only_switch_prevents_card_for_any_wording(lab, open_proposals, prompt):
    op, view = open_proposals(prompt, turn_limits=dict(previewOnly=True))
    key = forms.KEYS[forms.MEETING]
    req = _request(op, view, key, mode="prepare", **SLOT)
    result = op("toolStep", **req)
    assert result["mode"] == "continue"
    value = json.loads(result["toolSession"]["groups"][-1]["results"][0]["content"])
    assert value.get("executed") is False or value["result"]["created"] is False
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_business_tasks").fetchone()
        assert not db.execute("SELECT 1 FROM operations").fetchone()


@pytest.mark.parametrize("cap", [proposals.DISPOSE, proposals.REPORT, proposals.RETRACT])
def test_direct_authorization_card_requires_review_before_commit(lab, open_proposals, cap):
    lab.smartlight.add_alarm("a123", submitted=cap == proposals.RETRACT)
    prompt = f"准备{forms._TARGETS[cap][0]}编号a123核对卡"
    key = forms.KEYS[cap]
    op, view = open_proposals("只讨论这句话，不建卡。" + prompt, turn_limits=dict(previewOnly=True))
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


@pytest.mark.parametrize("ref,kind", [("unknown", "applicationRef"), ("a", "rowRef"), ("b", "applicationRef")])
def test_refuse_missing_or_wrong_reference_type(ref, kind):
    rows = {"a": dict(kind="applicationRef", title="会议室甲", position=1, target="a"),
            "b": dict(kind="rowRef", title="会议室乙", position=2, target="b")}
    with pytest.raises(ValueError):
        proposals.targets.target(dict(private=dict(proposalRows=rows)), ref, kind)


@pytest.mark.parametrize("args", [{}, dict(affair_id="a123", rowRef="r1"), dict(affair_id="a123 ABC")])
def test_reject_conflicting_or_missing_identifiers(args):
    with pytest.raises(ValueError):
        proposals._form(proposals.REVOKE, {}, args)


def test_room_preference_cannot_override_or_rebind_another_slot():
    proposed = proposals._form(forms.ROOM, {}, dict(room="三号会议室", **SLOT))
    assert proposed.room == "三号会议室"
    state = dict(private=dict(oa=dict(r1=dict(kind="roomRef", room="2号会议室",
                 start=SLOT["start_time"], end=SLOT["end_time"]))))
    for args in (dict(roomRef="r1", room="三号会议室", **SLOT), dict(SLOT, roomRef="r1", end_time="2026-10-21 12:00")):
        with pytest.raises(ValueError):
            proposals._form(forms.ROOM, state, args)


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
    view, result = _step(op, view, forms.KEYS[forms.LOG], dict(mode="preview", hours=7.5, log_date="2026-10-21"))
    assert result["preview"] and result["verified"] and not result["created"]
    _finish(op, view, "仅核对了日期和工时，没有填写日志。")
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_business_tasks").fetchone()


@pytest.mark.parametrize("decision", ["confirm", "reject"])
def test_two_drafts_task_read_and_single_cancellation(lab, open_proposals, monkeypatch, decision):
    from agentbridge.core import conversation_tool_operations as operations
    from agentbridge.workspace.stores import WorkspaceConflictError

    policy = json.loads(os.environ[catalog.ROUTES])
    policy["routes"][0]["operations"] = True
    monkeypatch.setenv(catalog.ROUTES, json.dumps(policy))
    op, view = open_proposals("同一时段的两个候选主题，留给我挑选")
    key = forms.KEYS[forms.MEETING]
    request = _request(op, view, key, mode="prepare", subject="排产", **SLOT)
    request["calls"].append(dict(key=key, args=dict(mode="prepare", subject="复盘", **SLOT),
                                 nativeId=uuid4().hex, callId=uuid4().hex))
    view = op("toolStep", **request)
    assert view["mode"] == "continue" and view == op("toolStep", **request)
    results = view["toolSession"]["groups"][-1]["results"]
    assert [r["nativeId"] for r in results] == [c["nativeId"] for c in request["calls"]]
    assert all(json.loads(r["content"])["result"]["cardPrepared"] for r in results)
    view, listing = _step(op, view, operations.INTERACTION, {})
    target, other = sorted(listing["items"], key=lambda item: item["displayPosition"])
    assert [target["displayPosition"], other["displayPosition"]] == [1, 2]
    assert target["originTicket"] == other["originTicket"] == 1
    assert target["taskRef"] != other["taskRef"] and target["canCancel"] and other["canCancel"]
    view, selected = _step(op, view, operations.INTERACTION, dict(taskRef=target["taskRef"]))
    assert selected["items"] == [target]
    proposal = _request(op, view, operations.CANCEL, taskRef=target["taskRef"])
    view = op("toolStep", **proposal)
    assert json.loads(view["toolSession"]["groups"][-1]["results"][0]["content"])["status"] == "confirmation_required"
    _finish(op, view, "已准备两张核对卡，尚未提交。请确认是否取消所选卡。")
    first, second, challenge = present(lab.service, OWNER)
    assert [entry[0]["kind"] for entry in (first, second, challenge)] == ["card", "card", "cancellation"]
    assert target["revision"] == first[0]["revision"]
    assert "第 1 轮第 1 张" in challenge[0]["summary"]
    with lab.service.tasks._connect() as db:
        rows = list(db.execute("SELECT kind, task_id, interaction_id FROM conversation_actions"))
        assert len(rows) == 3 and len({r[1] for r in rows}) == 2
        assert all(tid not in str(view) and iid not in str(view) for _, tid, iid in rows)
        assert not db.execute("SELECT 1 FROM conversation_task_cancellations").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_task_turns").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_task_views").fetchone()
    chosen = next(task for kind, task, _ in rows if kind == "cancellation")
    with lab.service.tasks._connect() as db:
        assert chosen == db.execute("SELECT task_id FROM conversation_actions WHERE action_id=?",
                                    (first[0]["actionId"],)).fetchone()[0]
    remaining = next(task for _, task, _ in rows if task != chosen)
    post(lab.service, OWNER, challenge[1], action="cancelItem", decision=decision)
    assert current(lab.service, chosen)[0]["status"] == ("canceled" if decision == "confirm" else "waiting_user")
    assert current(lab.service, remaining)[1]["canCancel"]
    with pytest.raises(WorkspaceConflictError):
        post(lab.service, OWNER, challenge[1], action="cancelItem", decision="confirm")


def test_coordinator_failure_does_not_discard_sibling_card(lab, open_proposals, monkeypatch):
    service = lab.service
    invoke = service.invoke
    observed = []

    def invoke_once(**kwargs):
        observed.append(kwargs["task_id"])
        if len(observed) == 1:
            service.tasks.fail_task(task_id=observed[0], user_subject=OWNER, error_code="NOT_AVAILABLE",
                                    message="synthetic downstream refusal")
            return dict(status="failed")
        return invoke(**kwargs)

    monkeypatch.setattr(service, "invoke", invoke_once)
    op, view = open_proposals("拟两份会议安排")
    key = forms.KEYS[forms.MEETING]
    data = _request(op, view, key, mode="prepare", subject="第一份", **SLOT)
    data["calls"].append(dict(key=key, nativeId=uuid4().hex, callId=uuid4().hex,
                              args=dict(mode="prepare", subject="第二份", **SLOT)))
    reply = op("toolStep", **data)
    assert reply["mode"] == "continue" and reply == op("toolStep", **data)
    first, second = [json.loads(r["content"]) for r in reply["toolSession"]["groups"][-1]["results"]]
    assert first["status"] == "unavailable" and not first["result"]["cardPrepared"]
    assert second["result"]["cardPrepared"] and "synthetic downstream" not in str(reply)
    _finish(op, reply, "第一份未建卡，第二份待核对。")
    assert [i["kind"] for i, _ in present(service, OWNER)] == ["notice", "card"]
    assert len(observed) == len(set(observed)) == 2


@pytest.mark.parametrize("single", [False, True])
def test_prepare_exact_pending_list_directly_without_authorizing(lab, open_proposals, single, monkeypatch):
    from agentbridge.core.conversation_tool_operations import INTERACTION
    policy = json.loads(os.environ[catalog.ROUTES])
    policy["routes"][0]["operations"] = True
    monkeypatch.setenv(catalog.ROUTES, json.dumps(policy))
    lab.oa.data["affairs"].clear()
    for pos, profile in enumerate(("leave", "missed_punch", "leave")):
        lab.oa.add_affair("synthetic-" + str(pos), profile=profile)
    op, view = open_proposals("办理第一项待办" if single else "按第二项、第一项的顺序办理待办")
    view, source = _step(op, view, "oa_workflow_pending_list", {})
    refs = [item["rowRef"] for item in source["items"]]
    assert len(refs) == 3 and "synthetic-" not in str(source)
    if single:
        key = forms.KEYS["oa.leave.approval.prepare"]
        args = dict(listRef=source["listRef"], rowRef=refs[0])
    else:
        key = forms.KEYS[forms.BATCH]
        args = dict(listRef=source["listRef"], rowRefs=refs[1::-1], workflow_types=["leave", "missed_punch"],
                    keyword="申请", max_items=100)
    view, preview = _step(op, view, key, dict(mode="preview", **args))
    assert len(preview["items"]) == (1 if single else 2)
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM operations WHERE capability_name!='oa.workflow.pending.list'").fetchone()
    _, task = finish(lab, op, _request(op, view, key, mode="prepare", **args))
    with lab.service.tasks._connect() as db:
        command, = db.execute("SELECT summary_json FROM agent_tasks WHERE task_id=?", (task,)).fetchone()
        assert json.loads(command)["command"]["affairIds"] == (["synthetic-0"] if single else ["synthetic-1", "synthetic-0"])
        assert not db.execute("SELECT 1 FROM conversation_pending").fetchone()
    (item, _), = present(lab.service, OWNER)
    assert item["kind"] == "card" and item["task"]["kind"] == ("single" if single else "batch")
    op, view = open_proposals("看看原件。")
    view, listing = _step(op, view, INTERACTION, {})
    choice, = listing["items"]
    view, latest = _step(op, view, "search_context", dict(kind="approval", approvalCount=1))
    assert len(latest["items"]) == 1
    view, observation = _step(op, view, "search_context", dict(kind="approval", approvalRefs=[choice["taskRef"]]))
    assert observation["items"][0]["taskRef"] == choice["taskRef"]
    assert task not in str(view)
    _finish(op, view, "已查看，未操作。")


def test_prior_pending_list_preview_does_not_open_details_or_create_cards(lab, open_proposals):
    lab.oa.data["affairs"].clear()
    for i in range(2):
        lab.oa.add_affair(f"synthetic-{i}", profile="leave")
        lab.oa.data["affairs"][f"synthetic-{i}"]["source"]["date"] = f"2026-10-1{i}"
    lab.oa.persist()
    op, view = open_proposals("待办有哪些？")
    from tests.test_native_actions import _group
    view, (out,) = _group(op, view, ("oa_workflow_pending_list", {}))
    source = out["result"]
    direct(lab, op, view, "read_result", dict(resultRef=out["resultRef"]), shown=False)
    op, view = open_proposals("只看这两份是否符合要求。")
    assert source["listRef"] in view["toolSession"]["system"]
    key = forms.KEYS[forms.BATCH]
    args = dict(listRef=source["listRef"], workflow_types=["leave"], mode="preview")
    response, result = _step(op, view, key, args)
    assert result["preview"] and not result["submitted"] and len(result["items"]) == 2
    _finish(op, response, "符合条件的有两份，尚未办理。")
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_actions").fetchone()
        assert [r[0] for r in db.execute("SELECT capability_name FROM operations")] == ["oa.workflow.pending.list"]
        assert [r[0] for r in db.execute("SELECT kind FROM conversation_business_tasks")] == ["query"]


@pytest.mark.parametrize("renew_at", [None, 0, 1])
def test_prior_list_batch_requires_one_business_decision_per_item(lab, shared_oa, monkeypatch, ephemeral_key, renew_at):
    from agentbridge.core import conversation_execution
    from tests.test_conversation_cards import batch
    from tests.test_conversation_controlled_actions import decide

    begin = _autonomy(lab, make_start(lab, monkeypatch), monkeypatch)
    lab.oa.data["affairs"].clear()
    for i in range(2):
        lab.oa.add_affair(f"weekly-{i}", profile="weekly_report")
        lab.oa.data["affairs"][f"weekly-{i}"]["source"]["date"] = f"2026-10-1{i}"
    lab.oa.persist()
    op, view = begin("查询 OA 待办")
    from tests.test_native_actions import _group
    view, (out,) = _group(op, view, ("oa_workflow_pending_list", {}))
    source = out["result"]
    direct(lab, op, view, "read_result", dict(resultRef=out["resultRef"]), shown=False)
    op, view = begin("办理上面两条周报")
    data = _request(op, view, forms.KEYS[forms.BATCH], mode="prepare", listRef=source["listRef"],
                    rowRefs=[item["rowRef"] for item in source["items"]])
    _, tid = finish(lab, op, data)
    for count in range(2):
        if count == renew_at:
            from tests.authorization_fixtures import grant_permissions
            from tests.test_oa_continuity import _relogin
            present(lab.service, OWNER)  # The original web card has already been shown.
            _relogin(lab.service)
            perms = set(lab.service.user_grants.get(OWNER)["permissions"])
            grant_permissions(lab.service.user_grants, OWNER, perms - {"smartlight.energy.read"})
        (item, body), = present(lab.service, OWNER)
        assert item["kind"] == "card" and item["task"]["kind"] == "batch"
        pid = post(lab.service, OWNER, body, action="openCard")["url"].rsplit("/", 1)[-1]
        _, _, sid = current(lab.service, tid)
        decide(lab.service, dict(input_id=sid), pid)
        assert len(lab.oa.writes) == count
        conversation_execution.cycle(lab.service)
        conversation_execution.cycle(lab.service)
        assert len(lab.oa.writes) == count + 1
        assert batch(lab, tid)[2:] == (count + 1, 0)
    (item, _), = present(lab.service, OWNER)
    assert item["task"]["status"] == "succeeded" and item["task"]["card"]["action"] is None


def test_missing_weekly_field_closes_preparation_without_inviting_a_retry(lab, open_proposals):
    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("synthetic-week", profile="weekly_report")
    op, view = open_proposals("办理这条周报")
    view, source = _step(op, view, "oa_workflow_pending_list", {})

    fields = lab.oa.data["affairs"]["synthetic-week"]["detail"]["fields"]
    fields[:] = [field for field in fields if field["name"].strip() != "下周 工作计划"]
    lab.oa.persist()
    key = forms.KEYS["oa.weekly_report.acknowledgement.prepare"]
    data = _request(op, view, key, mode="prepare", listRef=source["listRef"], rowRef=source["items"][0]["rowRef"])
    reply = op("toolStep", **data)
    value = json.loads(reply["toolSession"]["groups"][-1]["results"][0]["content"])
    assert value["status"] == "unavailable" and "暂不支持自动办理" in value["message"]
    assert value["result"] == dict(cardPrepared=False, submitted=False)
    _finish(op, reply, "未能建卡，未提交。")
    (item, _), = present(lab.service, OWNER)
    assert item["state"] == "failed" and item["task"]["card"].get("action") != "open"


def test_pending_batch_uses_original_contract_limits_without_truncation():
    from agentbridge.adapters.seeyon_pending_batch import PendingBatchSelectionError
    key, ref = forms.KEYS[forms.BATCH], uuid4().hex
    rows = {uuid4().hex: str(i) for i in range(100)}
    original = dict(coverage=dict(status="complete"), items=[
        dict(affair_id=i, category="协同", title="补签申请单") for i in rows.values()])
    state = dict(private=dict(resume=dict(oa=dict(pending={ref: dict(rows=rows, original=original)}))))
    args = dict(mode="preview", listRef=ref, workflow_types=["missed_punch", "leave"], keyword="补签")
    with pytest.raises(PendingBatchSelectionError, match="20"):
        proposals._selection(key, args, state)
    assert len(proposals._selection(key, dict(args, max_items=100), state)[1]) == 100
    for n in (0, 101, True):
        with pytest.raises(ValueError):
            proposals.validate(key, dict(args, max_items=n))
    for refs in ([uuid4().hex], [next(iter(rows))] * 2):
        with pytest.raises(ValueError):
            proposals._selection(key, dict(args, rowRefs=refs), state)


def test_m1_pending_list_auto_pins_matching_single_approval_prepare(lab, open_proposals, monkeypatch):
    from tests.authorization_fixtures import PERMISSIONS, grant_permissions

    policy = json.loads(os.environ[catalog.ROUTES])
    for r in policy["routes"]:
        r.update(dict.fromkeys(catalog.SWITCHES, True))
    monkeypatch.setenv(catalog.ROUTES, json.dumps(policy))
    grant_permissions(lab.service.user_grants, OWNER, PERMISSIONS)
    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("synthetic-leave-1", profile="leave")

    op, view = open_proposals("查一下待办再决定处理。")
    step1_names = {t["name"] for t in view["toolSession"]["tools"]}
    assert "oa_workflow_pending_list" in step1_names
    assert "oa_leave_approval_prepare" not in step1_names

    view, source = _step(op, view, "oa_workflow_pending_list", {})
    step2_names = {t["name"] for t in view["toolSession"]["tools"]}
    assert "oa_leave_approval_prepare" in step2_names
    assert "oa_resignation_approval_prepare" not in step2_names
    _finish(op, view, f"共 {len(source['items'])} 条待办。")


def test_login_interrupted_after_read_keeps_original_pin(lab, open_proposals, monkeypatch):
    from agentbridge.core import conversation_pending as pending
    policy = json.loads(os.environ[catalog.ROUTES])
    policy["routes"][0]["operations"] = True
    monkeypatch.setenv(catalog.ROUTES, json.dumps(policy))
    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("synthetic-1", profile="leave")
    op, view = open_proposals("办理第一项待办")
    view, source = _step(op, view, "oa_workflow_pending_list", {})
    service = lab.service
    sid = service.sessions.find(user_subject=OWNER, system_id="oa")["session_id"]
    with service.tasks._connect() as db:
        before = db.execute("SELECT session_pin FROM conversation_tool_runs WHERE turn=?", (view["turnId"],)).fetchone()[0]

    def expired(*args, **kwargs):
        service.sessions.mark_expired(sid)
        raise pending.PendingError("登录已失效", outcome="decline", reason="oa_login")

    monkeypatch.setattr(pending, "_prepare", expired)
    data = _request(op, view, forms.KEYS["oa.leave.approval.prepare"], mode="prepare",
                    listRef=source["listRef"], rowRef=source["items"][0]["rowRef"])
    reply = op("toolStep", **data)
    assert reply["mode"] == "direct"
    assert "登录" in reply["directReply"] and "未提交" in reply["directReply"]
    fields = {k: v for k, v in data.items() if k not in ("batchId", "calls", "snapshotId")}
    assert op("finish", **fields, snapshotId=reply["snapshotId"], answer=reply["directReply"])["allowed"]
    with service.tasks._connect() as db:
        assert before and before == db.execute(
            "SELECT session_pin FROM conversation_tool_runs WHERE turn=?", (view["turnId"],)).fetchone()[0]
        assert not db.execute("SELECT 1 FROM conversation_actions WHERE state='reserved'").fetchone()
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()


def test_login_interrupted_page_confirmation(lab, open_proposals, monkeypatch):
    service = lab.service
    op, view = open_proposals("准备请假草稿")
    data = _request(op, view, forms.KEYS[proposals.LEAVE], mode="prepare", reason="合成原因", leave_type="事假", **SLOT)
    reply = op("toolStep", **data)
    _finish(op, reply, "请确认是否准备表单。")
    (_, body), = present(service, OWNER)
    def expire(**kw):
        service.sessions.mark_expired(service.sessions.find(user_subject=OWNER, system_id="oa")["session_id"])
        return dict(status="requires_user_action", error=dict(code="LOGIN_REQUIRED"))
    monkeypatch.setattr(service, "invoke", expire)
    result = post(service, OWNER, body, decision="confirm")
    assert result["state"] == "failed" and result["result"]["status"] == "login_required"
    assert result["result"]["loginCardPrepared"]
    with service.tasks._connect() as db:
        assert db.execute("""SELECT COUNT(*) FROM conversation_actions WHERE kind='login' AND state='waiting'
                          AND interaction_id IS NOT NULL""").fetchone()[0] == 1
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()


@pytest.mark.parametrize("entry", ["form", "direct", "query"])
@pytest.mark.parametrize("lost", [False, True])
def test_native_login_interrupted_before_or_after_creation(lab, open_proposals, monkeypatch, entry, lost):
    service = lab.service
    op, view = open_proposals("准备请假草稿" if entry == "form" else "登录办公系统")
    if entry == "form":
        data = _request(op, view, forms.KEYS[proposals.LEAVE], mode="prepare", reason="合成原因", leave_type="事假", **SLOT)
        _finish(op, op("toolStep", **data), "请确认是否准备表单。")
        (_, body), = present(service, OWNER)

    def expire(**kw):
        service.sessions.mark_expired(service.sessions.find(user_subject=OWNER, system_id="oa")["session_id"])
        return dict(status="requires_user_action", error=dict(code="LOGIN_REQUIRED"))

    original = service.start_login
    calls = []

    def interrupt(**kw):
        calls.append(kw["task_id"])
        if lost:
            assert original(**kw)["interaction"]
            raise TimeoutError
        raise RuntimeError

    monkeypatch.setattr(service, "invoke", expire)
    monkeypatch.setattr(service, "start_login", interrupt)
    if entry == "form":
        result = post(service, OWNER, body, decision="confirm")
        assert result["state"] == "failed" and result["result"]["loginCardPrepared"] is lost
    else:
        if entry == "direct":
            expire()
        data = _request(op, view, "oa_session_login" if entry == "direct" else "oa_workflow_pending_list")
        result = op("toolStep", **data)
        assert result["mode"] == "continue" and result == op("toolStep", **data)
        content = json.loads(result["toolSession"]["groups"][-1]["results"][0]["content"])
        assert bool(content.get("cardPrepared") or content.get("loginCardPrepared")) is lost
    tid, = calls
    with service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_actions WHERE state='reserved'").fetchone()
        assert db.execute("SELECT count(*) FROM auth_challenges").fetchone()[0] == int(lost)
        assert db.execute("SELECT status FROM agent_tasks WHERE task_id=?", (tid,)).fetchone()[0] == (
            "waiting_user" if lost else "failed")
        assert db.execute("""SELECT count(*) FROM conversation_actions a JOIN agent_tasks t ON t.task_id=a.task_id
            WHERE a.task_id=? AND a.kind='login' AND a.state='waiting'
              AND a.interaction_id=t.current_interaction_id""", (tid,)).fetchone()[0] == int(lost)


def test_login_response_lost_after_stop_does_not_reopen_card(lab, open_proposals, monkeypatch):
    from agentbridge.core import conversations as conv
    from agentbridge.core.store_transactions import store_transaction

    service = lab.service
    op, view = open_proposals("登录办公系统")
    service.sessions.mark_expired(service.sessions.find(user_subject=OWNER, system_id="oa")["session_id"])
    original = service.start_login
    created = []

    def interrupt(**kw):
        assert original(**kw)["interaction"]
        created.append(kw["task_id"])
        with store_transaction(service.tasks) as db:
            conv.stop_turns(db, "id=?", (view["turnId"],))
        raise TimeoutError

    monkeypatch.setattr(service, "start_login", interrupt)
    op("toolStep", **_request(op, view, "oa_session_login"))
    tid, = created
    with service.tasks._connect() as db:
        assert db.execute("SELECT status FROM agent_tasks WHERE task_id=?", (tid,)).fetchone()[0] == "failed"
        assert not db.execute("SELECT 1 FROM conversation_actions WHERE state IN ('reserved','waiting')").fetchone()
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()


@pytest.mark.parametrize("outcome", ["verified", "unknown", "stale"])
def test_native_login_lost_verification_uses_current_evidence_only(lab, open_proposals, monkeypatch, outcome):
    service = lab.service
    op, view = open_proposals("验证登录状态")
    calls = []

    def interrupt(**kw):
        calls.append(kw["task_id"])
        if outcome == "verified":
            session = service.sessions.find(user_subject=OWNER, system_id="oa")
            service.sessions.activate(session["session_id"], observed_principal_ref=session["expected_principal_ref"],
                                      source="login_reuse")
        if outcome == "unknown":
            service.tasks.mark_task_outcome_unknown(user_subject=OWNER, task_id=kw["task_id"], error_code="UNKNOWN")
        raise TimeoutError

    monkeypatch.setattr(service, "start_login", interrupt)
    data = _request(op, view, "oa_session_login")
    result = op("toolStep", **data)
    assert result == op("toolStep", **data)
    tid, = calls
    with service.tasks._connect() as db:
        assert db.execute("SELECT status FROM agent_tasks WHERE task_id=?", (tid,)).fetchone()[0] == {
            "verified": "succeeded", "unknown": "outcome_unknown", "stale": "failed"}[outcome]
        assert not db.execute("SELECT 1 FROM conversation_actions WHERE state='reserved'").fetchone()
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()


@pytest.mark.parametrize("entry", ["form", "direct", "query"])
@pytest.mark.parametrize("fault", ["before", "before_cleanup", "lookup", "bind", "persistent", "cleanup"])
def test_login_reservation_recovery(lab, open_proposals, monkeypatch, entry, fault):
    """Only local settlement may repeat. A writer outage must not strand an invisible login task."""
    import sqlite3
    from agentbridge.core import conversation_login as login, conversation_tasks as tasks

    service = lab.service
    op, view = open_proposals("准备请假草稿" if entry == "form" else "登录办公系统")
    if entry == "form":
        data = _request(op, view, forms.KEYS[proposals.LEAVE], mode="prepare", reason="合成原因", leave_type="事假", **SLOT)
        _finish(op, op("toolStep", **data), "请确认是否准备表单。")
        (_, body), = present(service, OWNER)

    def expire(**kw):
        service.sessions.mark_expired(service.sessions.find(user_subject=OWNER, system_id="oa")["session_id"])
        return dict(status="requires_user_action", error=dict(code="LOGIN_REQUIRED"))

    original = service.start_login
    reserve, find, describe, bind = tasks.reserve, service.sessions.find, tasks.describe, tasks.bind_card
    reserved, started, attempts, observed = [], [], [], []
    preflight, deferred = fault.startswith("before"), fault.endswith("cleanup")

    def before_read(**kw):
        monkeypatch.setattr(service.sessions, "find", find)
        raise sqlite3.OperationalError("preflight unavailable")

    def hold(db, row, aid, tid):
        reserve(db, row, aid, tid)
        reserved.append(tid)
        if preflight:
            monkeypatch.setattr(service.sessions, "find", before_read)

    def lookup(*a, **kw):
        if kw.get("task_id") not in started:
            return describe(*a, **kw)
        monkeypatch.setattr(tasks, "describe", describe)
        attempts.append("lookup")
        raise sqlite3.OperationalError("lookup interrupted")

    def start(**kw):
        started.append(kw["task_id"])
        response = original(**kw)
        # A normal observation in the middle of an open call or executing
        # confirmation cannot touch the reservation, even after card creation.
        observed.append(login.reconcile_native_actions(service))
        if fault == "lookup":
            monkeypatch.setattr(tasks, "describe", lookup)
            raise TimeoutError
        return response

    def link(*a, **kw):
        attempts.append("bind")
        bind(*a, **kw)
        if fault in ("persistent", "cleanup") or (fault == "bind" and len(attempts) == 1):
            raise sqlite3.OperationalError("binding interrupted")

    def offline(**kw):
        if kw.get("task_id") not in reserved:
            return fail_task(**kw)
        raise sqlite3.OperationalError("writer unavailable")

    monkeypatch.setattr(service, "invoke", expire)
    monkeypatch.setattr(service, "start_login", start)
    monkeypatch.setattr(tasks, "reserve", hold)
    monkeypatch.setattr(tasks, "bind_card", link)
    fail_task = service.tasks.fail_task
    if deferred:
        monkeypatch.setattr(service.tasks, "fail_task", offline)
    if entry == "form":
        result = post(service, OWNER, body, decision="confirm")
        assert result["state"] == "failed"
        content = result["result"]
    else:
        if entry == "direct":
            expire()
        data = _request(op, view, "oa_session_login" if entry == "direct" else "oa_workflow_pending_list")
        result = op("toolStep", **data)
        assert result["mode"] == "continue" and result == op("toolStep", **data)
        content = json.loads(result["toolSession"]["groups"][-1]["results"][0]["content"])

    tid, = reserved
    prepared = fault in ("lookup", "bind")
    assert bool(content.get("loginCardPrepared") or content.get("cardPrepared")) is prepared
    assert observed == ([] if preflight else [0])
    assert attempts == ([] if preflight else ["lookup" if fault == "lookup" else "bind", "bind"])
    if deferred:
        assert login.reconcile_native_actions(service) == 0
        monkeypatch.setattr(service.tasks, "fail_task", fail_task)
        assert login.reconcile_native_actions(service) == 1
    assert login.reconcile_native_actions(service) == 0
    assert started == ([] if preflight else [tid])
    with service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_actions WHERE state='reserved'").fetchone()
        assert db.execute("SELECT count(*) FROM auth_challenges").fetchone()[0] == len(started)
        assert db.execute("SELECT status FROM agent_tasks WHERE task_id=?", (tid,)).fetchone()[0] == (
            "waiting_user" if prepared else "failed")
        assert db.execute("""SELECT count(*) FROM conversation_actions a JOIN agent_tasks t ON t.task_id=a.task_id
            WHERE a.task_id=? AND a.kind='login' AND a.state='waiting'
              AND a.interaction_id=t.current_interaction_id""", (tid,)).fetchone()[0] == int(prepared)


def test_stop_during_login_preflight_does_not_issue_challenge(lab, open_proposals, monkeypatch):
    from agentbridge.core import conversations, conversation_tasks as tasks
    from agentbridge.core.store_transactions import store_transaction

    service = lab.service
    op, view = open_proposals("登录办公系统")
    reserve, find = tasks.reserve, service.sessions.find
    service.sessions.mark_expired(find(user_subject=OWNER, system_id="oa")["session_id"])

    def interrupt(**kw):
        monkeypatch.setattr(service.sessions, "find", find)
        with store_transaction(service.tasks) as db:
            conversations.stop_turns(db, "id=?", (view["turnId"],))
        return find(**kw)

    def hold(*a, **kw):
        reserve(*a, **kw)
        monkeypatch.setattr(service.sessions, "find", interrupt)

    monkeypatch.setattr(tasks, "reserve", hold)
    monkeypatch.setattr(service, "start_login", lambda **kw: pytest.fail("login started after stop"))
    op("toolStep", **_request(op, view, "oa_session_login"))
    with service.tasks._connect() as db:
        action, = db.execute("""SELECT a.state, t.status FROM conversation_actions a
            JOIN agent_tasks t ON t.task_id=a.task_id WHERE a.turn=? AND a.kind='login'""", (view["turnId"],))
        assert tuple(action) == ("canceled", "failed")
        assert not db.execute("SELECT 1 FROM auth_challenges").fetchone()


@pytest.mark.parametrize("race", ["commit_ack_lost", "stop"])
def test_login_local_settlement_race(lab, open_proposals, monkeypatch, race):
    from contextlib import contextmanager
    import sqlite3
    from agentbridge.core import conversations, conversation_login as login

    service = lab.service
    op, view = open_proposals("登录办公系统")
    service.sessions.mark_expired(service.sessions.find(user_subject=OWNER, system_id="oa")["session_id"])
    original = service.start_login
    transaction = login.store_transaction
    fail = service.tasks.fail_task
    started, commits = [], []

    def interrupt(**kw):
        started.append(kw["task_id"])
        return original(**kw)

    @contextmanager
    def lost_receipt(*a, **kw):
        rollback = False
        try:
            with transaction(*a, **kw) as db:
                yield db
                if not started or commits:
                    return
                bound = db.execute("""SELECT revision FROM conversation_actions
                    WHERE task_id=? AND kind='login' AND state='waiting'""", (started[0],)).fetchone()
                if not bound:
                    return
                commits.append(bound[0])
                if race == "stop":
                    rollback = True
                    raise sqlite3.OperationalError("binding interrupted")
        finally:
            if rollback:
                with transaction(service.tasks) as db:
                    conversations.stop_turns(db, "id=?", (view["turnId"],))
        raise sqlite3.OperationalError("ack lost after commit")

    def unavailable(**kw):
        raise sqlite3.OperationalError("settlement offline")

    monkeypatch.setattr(service, "start_login", interrupt)
    monkeypatch.setattr(login, "store_transaction", lost_receipt)
    if race == "stop":
        monkeypatch.setattr(service.tasks, "fail_task", unavailable)
    response = op("toolStep", **_request(op, view, "oa_session_login"))
    tid, = started
    assert commits == [2]
    if race == "stop":
        monkeypatch.setattr(service.tasks, "fail_task", fail)
        assert login.reconcile_native_actions(service) == 1
    else:
        assert response["mode"] == "continue"
        content = json.loads(response["toolSession"]["groups"][-1]["results"][0]["content"])
        assert content["cardPrepared"]
    assert login.reconcile_native_actions(service) == 0
    with service.tasks._connect() as db:
        actual = db.execute("""SELECT t.status,a.state,a.revision,a.interaction_id IS NOT NULL
            FROM agent_tasks t JOIN conversation_actions a ON a.task_id=t.task_id WHERE t.task_id=?""", (tid,)).fetchone()
        assert tuple(actual) == (("failed", "canceled", 2, 0) if race == "stop" else ("waiting_user", "waiting", 2, 1))
        assert db.execute("SELECT count(*) FROM auth_challenges").fetchone()[0] == 1
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()


@pytest.mark.parametrize("recap", ["numbers", "full", "abbreviated", "refresh_failed"])
def test_pending_preview_freezes_identity_before_implicit_prepare(lab, open_proposals, recap):
    from unittest.mock import patch
    from tests.test_native_workflow_lists import _answer, _hint, _group, BATCH, lists

    lab.oa.data["affairs"].clear()
    for i in range(3):
        key = f"weekly-{i}"
        lab.oa.add_affair(key, profile="weekly_report")
        lab.oa.data["affairs"][key]["source"]["date"] = f"2026-10-1{i}"
    lab.oa.persist()
    op, v = open_proposals("列出全部三项")
    v, (out,) = _group(op, v, (lists.PENDING, dict(limit=7)))
    if recap == "abbreviated":
        answer = _answer(out["result"]["items"]).split("\n3.")[0] + "\n3. 周报（略）"
        _finish(op, v, answer)
    else:
        direct(lab, op, v, "read_result", dict(resultRef=out["resultRef"]), shown=False)
    op, v = open_proposals("仅预览第三项、第一项")
    hint = _hint(v)
    if recap == "abbreviated":
        if hint and hint.get("listRef"):
            assert "recheckRef" not in hint
            v, (out,) = _group(op, v, (BATCH, dict(mode="prepare", listRef=hint["listRef"])))
            assert out["status"] == "invalid_arguments" and not out["executed"]
        return
    if recap == "refresh_failed":
        with patch.object(lab.service, "invoke", return_value=dict(status="failed", error=dict(code="TIMEOUT"))):
            v, _ = _group(op, v, (lists.PENDING, dict(recheckRef=hint["recheckRef"])))
        v, (out,) = _group(op, v, (BATCH, dict(mode="prepare", listRef=hint["listRef"])))
        assert out["status"] == "invalid_arguments" and not out["executed"]
        _finish(op, v, "未取得新结果。")
        _, v = open_proposals("按原清单准备")
        assert not _hint(v)
        return
    refs = [hint["items"][i]["rowRef"] for i in (2, 0)]
    v, preview = _step(op, v, BATCH, dict(listRef=hint["listRef"], mode="preview", rowRefs=refs))
    _finish(op, v, _answer(preview["items"]) if recap == "full" else "已预览原第 3 项、第 1 项。")
    op, v = open_proposals("这两项按预览顺序办理")
    data = _request(op, v, BATCH, listRef=_hint(v)["listRef"], mode="prepare")
    finish(lab, op, data)
    with lab.service.tasks._connect() as db:
        dates = [r[0] for r in db.execute(
            "SELECT json_extract(display_summary_json,'$.date') FROM task_batch_items ORDER BY ordinal")]
    assert dates == ["2026-10-12", "2026-10-10"] and not lab.oa.writes


@pytest.mark.parametrize("form,args,category", [
    (forms.MEETING, dict(subject="合成会议", **SLOT), "OA 会议"),
    (proposals.LEAVE, dict(leave_type="事假"), "OA 申请"),
])
def test_direct_form_title_only_after_bound_card(lab, open_proposals, monkeypatch, form, args, category):
    from agentbridge.core import conversations
    from agentbridge.adapters import seeyon_leave as leave

    svc = lab.service
    with svc.workspace._connect() as db:
        db.execute("UPDATE conversation_directory SET source='placeholder'")
        db.execute("UPDATE conversations SET title='新对话'")
    original = svc.invoke

    def invoke(**kw):
        if kw["capability_name"] == "oa.template.list":
            return dict(status="succeeded", result=dict(items=[dict(template_id=leave.LEAVE_TEMPLATE_ID,
                title=leave.LEAVE_TEMPLATE_TITLE, form_app_id=leave.LEAVE_FORM_APP_ID)]))
        return original(**kw)

    monkeypatch.setattr(svc, "invoke", invoke)
    op, view = open_proposals("准备新建会议" if form == forms.MEETING else "准备请假申请，事假")
    _, task = finish(lab, op, _request(op, view, forms.KEYS[form], mode="prepare", **args))
    with svc.workspace._connect() as db:
        active = conversations.view(db, OWNER, conversations.endpoints(db, OWNER), service=svc)["activeDirectory"]
    assert task and active["title"].startswith(category + " · ")


def test_settlement_first_turn_from_abbreviated_table_is_already_actionable(lab, shared_oa, monkeypatch, ephemeral_key):
    from agentbridge.core import conversation_execution, conversation_tool_operations as operations
    from tests.test_conversation_controlled_actions import decide
    from tests.test_native_workflow_lists import _hint

    open_proposals = _autonomy(lab, make_start(lab, monkeypatch), monkeypatch)
    policy = json.loads(os.environ[catalog.ROUTES])
    policy["routes"][0]["operations"] = True
    monkeypatch.setenv(catalog.ROUTES, json.dumps(policy))
    lab.oa.data["affairs"].clear()
    for n in range(8):
        uid = f"fixture-{n}"
        lab.oa.add_affair(uid, profile="business_settlement" if n in (0, 2) else "leave")
        entry = lab.oa.data["affairs"][uid]
        title = entry["source"]["title"] + "合成业务材料" * 8 + str(n)
        entry["source"]["title"] = entry["detail"]["title"] = title
    lab.oa.persist()
    op, view = open_proposals("查询 OA 待办")
    answer = direct(lab, op, view, "oa_workflow_pending_list", {"limit": 10}, shown=False)
    assert "…" in answer and "fixture-" not in answer
    op, view = open_proposals("处理第 1 条")
    hint = _hint(view)
    assert len(hint["items"]) == 8 and hint["items"][0]["displayPosition"] == 1
    key = forms.KEYS["oa.business_settlement.approval.prepare"]
    args = dict(mode="prepare", listRef=hint["listRef"], rowRef=hint["items"][0]["rowRef"])
    answer = direct(lab, op, view, key, args, shown=False, display="card")
    assert "尚未提交" in answer and not lab.oa.writes
    with lab.service.tasks._connect() as db:
        names = [r[0] for r in db.execute("SELECT name FROM conversation_tool_calls ORDER BY rowid")]
        assert names == ["oa_workflow_pending_list", key]
        tid, command = db.execute("""SELECT t.task_id,t.summary_json FROM agent_tasks t
            JOIN conversation_actions a ON a.task_id=t.task_id WHERE a.kind='card'""").fetchone()
        assert json.loads(command)["command"]["affairIds"] == ["fixture-0"]
        assert db.execute("SELECT COUNT(*) FROM conversation_actions WHERE kind='card'").fetchone()[0] == 1
    (item, body), = present(lab.service, OWNER)
    assert item["task"]["card"]["action"] == "open"
    pid = post(lab.service, OWNER, body, action="openCard")["url"].rsplit("/", 1)[-1]
    _, _, sid = current(lab.service, tid)
    aid = decide(lab.service, dict(input_id=sid), pid)
    assert not lab.oa.writes
    conversation_execution.cycle(lab.service)
    conversation_execution.cycle(lab.service)
    assert len(lab.oa.writes) == 1 and lab.oa.writes[0]["affair_id"] == "fixture-0"
    auth = lab.service.write_authorizations.get(aid)
    assert auth["state"] == "consumed"
    assert lab.service.operations.get(auth["commit_operation_id"])["status"] == "succeeded"
    (done, _), = present(lab.service, OWNER)
    assert done["task"]["status"] == "succeeded" and done["task"]["card"]["action"] is None
    op, view = open_proposals("核对刚才审批业务结算单的操作结果")
    view, receipt = _step(op, view, operations.GET, dict(operation_id=auth["commit_operation_id"]))
    operation = receipt["operation"]
    assert operation["verificationStatus"] == "verified" and operation["businessResult"]["workflow_approved"]
    assert operation["originalTask"]["originTurn"] == 2
    assert not any(ref in str(receipt) for ref in (tid, sid, aid, "fixture-0"))
    _finish(op, view, "该次审批已核验。")
    assert len(lab.oa.writes) == 1


def test_batch_excludes_only_proven_rows_before_limit():
    ref = uuid4().hex
    rows = {uuid4().hex: f"item-{i}" for i in range(22)}
    original = dict(coverage=dict(status="complete"), items=[
        dict(affair_id=i, category="协同", title="补签申请单") for i in rows.values()])
    source = dict(rows=rows, original=original, selection=list(reversed(rows.values())), ordered=True)
    state = dict(private=dict(resume=dict(oa=dict(pending={ref: source}))))
    keys = list(rows)
    for cap in (forms.BATCH, forms.MISSED):
        key = forms.KEYS[cap]
        args = dict(mode="preview", listRef=ref, excludeRowRefs=keys[:2], keyword="补签")
        proposals.validate(key, args)
        assert [item["resource_ref"] for item in proposals._selection(key, args, state)[1]] == source["selection"][:20]
        for excluded in ([keys[0], keys[0]], [uuid4().hex], [keys[2]]):
            with pytest.raises(ValueError):
                proposals._selection(key, dict(args, excludeRowRefs=excluded, rowRefs=[keys[2]]), state)


@pytest.mark.parametrize("form", [forms.LOG, proposals.LEAVE, proposals.TRIP_SUBMIT])
def test_direct_field_review_keeps_first_risky_touch_behind_the_owner(lab, open_proposals, form, monkeypatch):
    calls, original = [], lab.service.invoke

    def track(**kwargs):
        calls.append(kwargs["capability_name"])
        return original(**kwargs)

    monkeypatch.setattr(lab.service, "invoke", track)
    op, view = open_proposals("准备核对所选事项")
    args = {"log_date": "2026-10-21", "hours": 8} if form == forms.LOG else {}
    answer = direct(lab, op, view, forms.KEYS[form], dict(mode="prepare", **args), shown=False, display="card")
    assert ("核对卡 · " if form == forms.LOG else "确认项 · ") in answer
    assert ("改变草稿" in answer) == (form != forms.LOG)
    (item, body), = present(lab.service, OWNER)
    if form == forms.LOG:
        assert calls == [form] and item["task"]["card"]["action"] == "open"
    else:
        assert item["kind"] == "confirm" and "改变草稿" in item["title"]
        assert post(lab.service, OWNER, body, decision="reject")["state"] == "rejected"
        assert calls == []
