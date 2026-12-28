"""One-turn prepare-only proposals through the real shared host and synthetic downstream adapters."""
import json
import os
from uuid import uuid4
from unittest.mock import patch

from agentbridge.core import conversation_decisions as decisions

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_trusted as trusted
from agentbridge.core import conversation_tool_prepare as forms, conversation_turns as turns, conversations as conv
from agentbridge.core.store_transactions import store_transaction
from tests.test_conversation_controlled_actions import lab, shared_oa, OWNER, displayed, view
from tests.test_conversation_lifecycle import cancellation, current, decide
from tests.support.card_material_acceptance import ALL_OA_PROFILES, PROFILE_BY_REVIEW
from tests.test_conversation_pending import QUERY
from tests.test_conversation_tasks import case, shared, FILL, HOST, OWNER as LOG_OWNER
from tests.test_native_cross_endpoint import _checked
from tests.test_native_six_endpoints import ROUTE


def make_start(lab, monkeypatch):
    service = lab.service
    host = lab.host

    def route(**options):
        item = dict(ROUTE, host=host["agentHost"], instance=host["hostInstanceId"], version=host["hostVersion"],
                    channel="web", subject=OWNER, trustedPrepare=True, trustedCards=True, oa=True, taihua=True,
                    smartlight=True)
        item.update(options)
        monkeypatch.setenv(catalog.ROUTES, json.dumps([item]))

    route()
    with service.tasks._connect() as db:
        routes = conv.endpoints(db, OWNER)
        endpoint = routes[lab.account["endpoint_id"]]
        endpoint["key"] = "web"

    def begin(text, *, reply=None, turn_limits=None):
        displayed(lab)
        request = "shared:" + uuid4().hex
        context = view(lab)["context"]
        if reply:
            context["reply"] = reply
        with store_transaction(service.tasks) as db:
            tid = turns._enqueue(db, OWNER, lab.cid, routes, endpoint["id"], request, turns._hash(text), text,
                                 context=context, turn_limits=turn_limits)

        def op(action, **data):
            return turns.host_call(service.workspace, OWNER, endpoint["credential"], host, action,
                                   dict(requestKey=request, endpointKey="web", runId=tid, **data), service=service)

        reply = op("open", message=text, skillProtocol=1, hasExtras=False, toolProtocol=1, toolRoute=ROUTE)
        assert reply["mode"] == "shared", reply
        return op, reply

    begin.route = route
    return begin


@pytest.fixture
def start(lab, shared_oa, monkeypatch):
    service = lab.service
    yield make_start(lab, monkeypatch)
    assert not lab.oa.writes and not lab.smartlight.data["writes"] and not lab.matrix["effects"]
    with service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM write_authorizations WHERE state NOT IN ('pending','expired')").fetchone()
        assert not db.execute("SELECT 1 FROM operations WHERE capability_name LIKE '%.commit'").fetchone()


def _inflight(store, service, host, token, claim):
    """Seed an already admitted, pre-upgrade selectionRef, outside new-turn admission."""
    row = claim.row
    route = row["tool_route"] = catalog.select(row, host, *row["tool_request"])
    assert route and not route.get("autonomy")
    with store_transaction(store) as db:
        tool = trusted.offer(db, service, host, token, claim)
        assert tool
        tid, revision = row["id"], catalog.digest([route, tool])
        view = dict(version=1, step=1, catalogRevision=revision, system="原提议", prompt=claim.message,
                    history=[], tools=[tool], groups=[])
        snapshot = conv.digest(tid, claim.run, row["epoch"], row["input_hash"], catalog.digest(view))
        trusted._save(db, tid, dict(route=catalog.digest(route), revision=revision, step=1, phase="ready",
            system_hash=decisions.digest(view["system"]), payload_hash=catalog.digest(view),
            generation=conv.endpoints(db, row["subject"])[row["endpoint"]]["generation"],
            intake=trusted._intake(row, row["context"])))
        db.execute("INSERT OR REPLACE INTO conversation_decisions(turn,reply_hash) VALUES(?,'trusted-pending')", (tid,))
        db.execute("UPDATE conversation_turns SET snapshot=? WHERE id=?", (snapshot, tid))
    return dict(mode="shared", turnId=tid, snapshotId=snapshot, history=[], toolSession=view)


def propose(start, text, key, **options):
    with patch.object(decisions, "resolve_claim", _inflight):
        op, opened = start(text, **options)
    session = opened["toolSession"]
    assert session["prompt"] == text and not session["history"] and not session["groups"]
    tool, = session["tools"]
    assert tool["name"] == key
    ref, = tool["parameters"]["properties"]["selectionRef"]["enum"]
    call = dict(key=key, args={"selectionRef": ref}, nativeId=uuid4().hex, callId=uuid4().hex)
    proof = _checked(op, opened)
    return op, dict(**proof, calls=[call], batchId=uuid4().hex)


def finish(lab, op, data):
    reply = op("toolStep", **data)
    assert reply["mode"] == "direct", reply
    assert set(reply) == {"turnId", "snapshotId", "mode", "directReply"}
    assert op("toolStatus", **data) == reply == op("toolStep", **data)
    assert "http" not in reply["directReply"] and "interactionId" not in reply["directReply"]
    proof = {k: v for k, v in data.items() if k not in ("calls", "batchId")}
    proof.update(snapshotId=reply["snapshotId"])
    assert not op("finish", **proof, answer="已提交")["allowed"]
    assert op("finish", **proof, answer=reply["directReply"])["allowed"]
    with lab.service.tasks._connect() as db:
        task = db.execute("SELECT task_id FROM conversation_task_turns WHERE turn=?", (reply["turnId"],)).fetchone()
        return reply["directReply"], task and task[0]


def test_meeting_get_cancel(lab, start):
    text, tid = finish(lab, *propose(start, "帮我新建一个 OA 会议", "oa_meeting_create_prepare"))
    assert "起止时间" in text and not tid
    text, tid = finish(lab, *propose(start, "新建 OA 会议，2026-10-21 10:00 至 11:00", "oa_meeting_create_prepare"))
    assert "尚未提交" in text
    task, status, sid = current(lab.service, tid)
    assert status["canCancel"]
    start.route(trustedPrepare=False)
    reply = view(lab)["messages"][-1]["seq"] // 2
    assert finish(lab, *propose(start, "查看原任务", trusted.GET, reply=reply))[1] == tid
    reply = view(lab)["messages"][-1]["seq"] // 2
    notice, same = finish(lab, *propose(start, "取消原任务", trusted.CANCEL, reply=reply))
    assert same == tid and "尚未取消" in notice
    assert lab.service.field_submissions.get(sid)["state"] == "pending"
    assert decide(lab, cancellation(lab)) == {"canceled": True}


@pytest.mark.parametrize(("prompt", "name"), [
    ("请为我准备出差申请草稿", "oa.business_trip.prepare"),
    ("准备出差申请正式提交核对卡", "oa.business_trip.submit.prepare"),
    ("帮我准备请假草稿", "oa.leave.prepare"),
    ("准备请假申请正式提交核对卡", "oa.leave.submit.prepare"),
    ("新建补签申请草稿", "oa.missed_punch.prepare"),
])
def test_legacy_selection_cannot_authorize_cap4(lab, start, monkeypatch, prompt, name):
    from agentbridge.adapters import seeyon_business_trip, seeyon_leave, seeyon_missed_punch

    service, calls = lab.service, []
    orig = service.invoke
    items = [dict(template_id=getattr(module, key + "_TEMPLATE_ID"), title=getattr(module, key + "_TEMPLATE_TITLE"),
                  form_app_id=getattr(module, key + "_FORM_APP_ID")) for module, key in (
                      (seeyon_business_trip, "BUSINESS_TRIP"), (seeyon_leave, "LEAVE"),
                      (seeyon_missed_punch, "MISSED_PUNCH"))]

    def invoke(**kwargs):
        calls.append((kwargs["capability_name"], kwargs["arguments"]))
        if kwargs["capability_name"] == "oa.template.list":
            return dict(status="succeeded", result=dict(items=items))
        assert kwargs["capability_name"] == name
        return orig(**kwargs)

    monkeypatch.setattr(service, "invoke", invoke)
    text, tid = finish(lab, *propose(start, prompt, forms.KEYS[name]))
    assert "需本人先确认" in text and not tid
    assert calls == []
    assert not finish(lab, *propose(start, prompt, forms.KEYS[name]))[1]
    assert calls == []


def test_unknown_template(lab, start):
    text, task = finish(lab, *propose(start, "请为我准备出差申请草稿", "oa_business_trip_prepare"))
    assert not task and "未建卡" in text


@pytest.mark.parametrize("profile", ALL_OA_PROFILES)
def test_legacy_rendered_source_is_not_first_read_consent(lab, start, shared_oa, profile):
    lab.oa.data["affairs"].clear()
    affair = lab.meeting_affair("native") if profile == "meeting_reply" else "synthetic-one"
    lab.oa.add_affair(affair, profile=profile)
    _, previous = shared_oa(QUERY)
    capability = PROFILE_BY_REVIEW[profile].prepare
    text, task = finish(lab, *propose(start, "办理第 1 项待办", forms.KEYS[capability]))
    assert not task and "需本人先确认" in text
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM operations WHERE capability_name=?", (capability,)).fetchone()
        assert not db.execute("SELECT 1 FROM conversation_business_tasks WHERE task_id!=?", (previous,)).fetchone()


@pytest.mark.parametrize(("profiles", "capability"), [
    (["missed_punch", "missed_punch"], forms.MISSED),
    (["leave", "missed_punch"], forms.BATCH),
])
def test_legacy_batch_cannot_prefetch_unconfirmed_details(lab, start, shared_oa, profiles, capability):
    lab.oa.data["affairs"].clear()
    for pos, profile in enumerate(profiles):
        lab.oa.add_affair("synthetic-" + str(pos), profile=profile)
    _, previous = shared_oa(QUERY)
    text, task = finish(lab, *propose(start, "办理第1、2项待办", forms.KEYS[capability]))
    assert not task and "需本人先确认" in text
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM operations WHERE capability_name LIKE '%.prepare'").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_business_tasks WHERE task_id!=?", (previous,)).fetchone()


@pytest.mark.parametrize(("text", "capability"), [
    ("申请 OA 会议室，2026-10-21 10:00 至 11:00", "oa.meeting_room.application.prepare"),
    ("准备处置RTU告警编号a123核对卡", "smartlight.alarm.dispose.prepare"),
    ("准备撤回RTU告警工区上报编号a123核对卡", "smartlight.alarm.work_area.revoke.prepare"),
    ("准备上报RTU告警到工区编号a123核对卡", "smartlight.alarm.work_area.submit.prepare"),
    ("准备修改RTU告警备注编号a123核对卡", "smartlight.alarm.remark.update.prepare"),
])
def test_target_from_intake(lab, start, text, capability):
    lab.smartlight.add_alarm("a123", submitted="revoke" in capability)
    answer, task = finish(lab, *propose(start, text, forms.KEYS[capability]))
    assert task and "尚未提交" in answer
    if capability.startswith("smartlight."):
        ticket = view(lab)["messages"][-1]["seq"] // 2
        assert finish(lab, *propose(start, "查看原任务", trusted.GET, reply=ticket))[1] == task
    assert not lab.smartlight.data["writes"]


@pytest.mark.parametrize(("text", "name"), [
    ("准备取消会议室申请编号a123核对卡", "oa.meeting_room.application.cancel.prepare"),
    ("准备撤回已发流程编号a123核对卡", "oa.workflow.revoke.prepare"),
])
def test_existing_target_verified_by_original_adapter(lab, start, text, name):
    lab.oa.data["applications"].append(dict(roomAppId="a123", roomId="synthetic-cancel-room",
        roomName="合成待撤销会议室", meetingId="", meetingName="", description="合成独立申请",
        startDatetime=1792562400000, endDatetime=1792566000000, appStatus=0, appStatusName="待审核", usedStatusDisplay=0))
    lab.oa.data.setdefault("sent", []).append(dict(affairId="a123", summaryId="synthetic-summary",
        processId="synthetic-process", subject="合成已发流程", createDate="2026-10-15", currentNodesInfo="合成处理人",
        bodyType="20", templeteId="synthetic-revoke-template", formAppId="synthetic-revoke-form",
        formRecordid="synthetic-revoke-record-a123", flowFinished=False, state=0, subState=0, subStateName="",
        summaryState=0, affairState=2))
    lab.oa.data.setdefault("revoke_eligibility", {})["a123"] = dict(ready=True, secret_message="", repeal_message="", affair_message="")
    lab.oa.persist()
    answer, task = finish(lab, *propose(start, text, forms.KEYS[name]))
    assert task and "尚未提交" in answer
    assert current(lab.service, task)[1]["canCancel"]


@pytest.fixture
def ephemeral_key(tmp_path, monkeypatch):
    path = tmp_path / "test.key"
    path.touch(mode=0o600)
    path.write_bytes(os.urandom(32))
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(path))


def test_legacy_log_cannot_start_persistent_plan(ephemeral_key, shared, monkeypatch):
    service = shared.service
    approved = dict(ROUTE, host=HOST["agentHost"], instance=HOST["hostInstanceId"], version=HOST["hostVersion"],
                    channel="web", subject=LOG_OWNER, trustedPrepare=True, oa=True, taihua=True)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([approved]))
    with service.tasks._connect() as db:
        routes = conv.endpoints(db, LOG_OWNER)
        endpoint = routes[shared.task["origin_endpoint_id"]]

    def begin(text):
        request = "shared:" + uuid4().hex
        with store_transaction(service.tasks) as db:
            tid = turns._enqueue(db, LOG_OWNER, shared.cid, routes, endpoint["id"], request, turns._hash(text), text,
                                 context=shared.view()["context"])

        def op(action, **data):
            return turns.host_call(service.workspace, LOG_OWNER, endpoint["credential"], HOST, action,
                                   dict(requestKey=request, endpointKey=endpoint["key"], runId=tid, **data), service=service)

        return op, op("open", message=text, skillProtocol=1, hasExtras=False, toolProtocol=1, toolRoute=ROUTE)

    text, tid = finish(shared, *propose(begin, FILL, forms.KEYS[forms.LOG]))
    assert not tid and "需本人先确认" in text and not shared.write.created_payload
    with service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM task_plans").fetchone()


def test_independent_taihua_form_reserves_day_without_reading_oa(lab, start):
    start.route(oa=False)
    prompt = "新建泰华 2026-10-21 工作日志"
    answer, tid = finish(lab, *propose(start, prompt, forms.KEYS[forms.LOG]))
    assert tid and "尚未提交" in answer and current(lab.service, tid)[1]["canCancel"]
    again, duplicate = finish(lab, *propose(start, prompt, forms.KEYS[forms.LOG]))
    assert not duplicate and "未重复发起" in again
    with lab.service.tasks._connect() as db:
        assert [item[0] for item in db.execute("SELECT capability_name FROM operations")] == [forms.LOG]


MEETING = "新建 OA 会议，2026-10-21 10:00 至 11:00"
MEETING_TOOL = "oa_meeting_create_prepare"


@pytest.mark.parametrize("text", [
    "只查 OA 会议，不建卡", "只查不建卡，帮我新建一个 OA 会议", "请帮我新建一个 OA 会议并直接提交",
    "假如我说「帮我新建一个 OA 会议」", "不要准备出差申请草稿", "查询会议室空闲，不发邀请",
    "准备处置RTU告警编号12 34核对卡", "准备处置RTU告警编号12和34核对卡", "请创建所有告警处置卡",
    "帮我准备出差申请草稿，然后帮我撤销会议室预订", "帮我准备 OA 出差申请草稿并发起正式提交",
])
def test_never_exposes_trusted_proposals_for_negated_ambiguous_or_compound_requests(lab, start, text):
    _, reply = start(text)
    assert not ({t["name"] for t in reply.get("toolSession", {}).get("tools", [])} & trusted.REVIEWED.keys())
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_business_tasks").fetchone()


@pytest.mark.parametrize("options", [dict(trustedPrepare=False), dict(oa=False), dict(subject=OWNER + "-other")])
def test_prepare_switch_and_account_are_independent(start, options):
    start.route(**options)
    _, reply = start(MEETING)
    assert not ({t["name"] for t in reply.get("toolSession", {}).get("tools", [])} & trusted.REVIEWED.keys())


def test_only_one_bound_native_call_and_no_model_outcome(lab, start):
    op, data = propose(start, MEETING, MEETING_TOOL)
    call, = data["calls"]
    proof = {k: v for k, v in data.items() if k not in ("calls", "batchId")}
    assert not op("finish", answer="已提交", **proof)["allowed"]
    assert not op("propose", **proof)["allowed"]
    for invalid in (
        dict(data, catalogRevision="stale"), dict(data, attempt=2), dict(data, step=True),
        dict(data, calls=[call, call]), dict(data, calls=[dict(call, key="oa_meeting_create")]),
        dict(data, calls=[dict(call, key=trusted.GET)]), dict(data, calls=[dict(call, args=dict(call["args"], room="x"))]),
        dict(data, calls=[dict(call, args=dict(selectionRef="unbound"))]), dict(data, calls=[dict(call, callId="")]),
    ):
        assert not op("toolStep", **invalid)["allowed"]
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_tool_calls").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_business_tasks").fetchone()
    assert finish(lab, op, data)[1]


@pytest.mark.parametrize("change", ["route", "grants", "login", "target", "cancel"])
def test_frozen_identity_checked_between_model_and_execution(lab, start, change):
    op, data = propose(start, MEETING, MEETING_TOOL)
    if change == "route":
        start.route(trustedPrepare=False)
    elif change == "cancel":
        assert op("toolCancel", turnId=data["turnId"], snapshotId=data["snapshotId"])["allowed"]
    else:
        with store_transaction(lab.service.tasks) as db:
            if change == "grants":
                db.execute("UPDATE user_business_grants SET revision=revision+1 WHERE user_subject=?", (OWNER,))
            elif change == "login":
                db.execute("UPDATE sessions SET authority_generation=authority_generation+1 WHERE system_id='oa'")
            else:
                new = MEETING.replace("11:00", "11:15")
                db.execute("UPDATE conversation_turns SET prompt=?,input_hash=? WHERE id=?",
                           (new, turns._hash(new), data["turnId"]))
    assert not op("toolStep", **data).get("allowed")
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_business_tasks").fetchone()


@pytest.mark.parametrize("lost", [False, True])
def test_pending_and_lost_result_never_repeat_the_original(lab, start, monkeypatch, lost):
    op, data = propose(start, MEETING, MEETING_TOOL)
    original = lab.service.invoke
    calls = []

    def invoke(**kwargs):
        calls.append(kwargs["capability_name"])
        assert op("toolStatus", **data) == op("toolStep", **data) == {"mode": "waiting"}
        assert not op("toolStep", **dict(data, batchId="conflict"))["allowed"]
        response = original(**kwargs)
        if lost:
            raise TimeoutError("Synthetic loss after preparation")
        return response

    monkeypatch.setattr(lab.service, "invoke", invoke)
    if lost:
        assert not op("toolStep", **data)["allowed"]
        assert not op("toolStep", **data)["allowed"]
        with lab.service.tasks._connect() as db:
            state, = db.execute("SELECT state FROM conversation_tool_calls WHERE turn=?", (data["turnId"],)).fetchone()
            assert state == "unknown"
    else:
        assert finish(lab, op, data)[1]
    assert calls == ["oa.meeting.create.prepare"]


def test_model_can_decline_preparation_and_clarify_without_task(lab, start, ephemeral_key):
    from agentbridge.core import conversation_heads
    from tests.test_native_cross_endpoint import _finish
    with store_transaction(lab.service.tasks) as db:
        conversation_heads.activate(db, OWNER, conv.endpoints(db, OWNER))
    start.route(autonomy=True)
    op, opened = start("帮我新建一个 OA 会议")
    choices = {t["name"] for t in opened["toolSession"]["tools"]}
    assert {"oa_meeting_create_prepare", "oa_meeting_room_availability_list"} <= choices
    # Ordinary proposals can be declined with a tailored clarification,
    # without performing a preparation or invoking a fixed question.
    _finish(op, opened, "请补充起止时间，需要几人的会议室？未执行任何操作。")
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_business_tasks").fetchone()
        assert not db.execute("SELECT 1 FROM operations").fetchone()
