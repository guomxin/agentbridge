"""Network-free reproduction using central stores and the synthetic OA transport."""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from agentbridge.core import conversation_execution as execution
from agentbridge.core import conversation_mirrors as mirrors
from agentbridge.core import conversation_turns as turns
from agentbridge.core import conversations
from agentbridge.core import telegram_notification_delivery as delivery
from agentbridge.core.business_draft_profiles import BY_ID
from agentbridge.core.business_drafts import BusinessDraftService
from agentbridge.core.trusted_flows import TrustedFlowReader
from agentbridge.workspace.stores import WorkspaceConflictError
from tests import test_conversation_oa_selection as oa_cases
from tests import test_conversation_task_choices as choices
from tests import test_conversation_tasks as logs
from tests.support.full_business_acceptance import FULL_REVIEW_PROFILES
from tests.test_conversation_lifecycle import current
from tests.test_conversation_task_choices import displayed

lab, shared_oa, OWNER, QUERY = oa_cases.lab, oa_cases.shared_oa, oa_cases.OWNER, oa_cases.QUERY
chats, case, shared, FILL = choices.chats, logs.case, logs.shared, logs.FILL


def view(lab):
    return conversations.workspace(lab.service.workspace, lab.account, service=lab.service)


def start(lab, ask):
    lab.oa.data["affairs"].clear()
    for n in range(1, 17):
        lab.oa.add_affair(
            "synthetic-%02d" % n, profile="business_settlement" if n in (1, 2, 3, 5, 6, 7, 8) else "leave"
        )
    reply, src = ask(QUERY)
    rows = view(lab)["messages"][-1]["oaRows"]
    assert len(rows["rows"]) == 16
    answer, tid = ask(rows["prefix"] + " 第 1、2、3、5、6、7、8 项待办")
    assert tid and tid != src
    b = lab.service.tasks.get_batch_for_task(parent_task_id=tid, user_subject=OWNER)
    assert b["total_count"] == 7
    task, _, _ = current(lab.service, tid)
    assert not lab.oa.writes
    assert "任务编号" not in reply + answer and task["code"] not in answer
    assert "第 1/7 项" in answer and "http" not in answer
    return tid, task["code"]


def approve(lab, tid, endpoint=None):
    svc = lab.service
    task, state, sid = current(svc, tid)
    drafts = BusinessDraftService(svc)
    presentation = svc.field_submissions.create_presentation(
        sid, user_subject=OWNER, endpoint_id=endpoint or task["endpoint"]
    )
    pid = presentation["presentation_id"]
    csrf = drafts.open(sid, presentation_id=pid)["csrfToken"]
    args = dict(source_submission_id=sid, presentation_id=pid, csrf_token=csrf, csrf_cookie=csrf)
    saved = drafts.save(**args, expected_revision=1, values={"opinion": "同意"})
    checked = drafts.preview(**args, expected_revision=saved["revision"])
    assert drafts.approve(
        **args,
        expected_revision=checked["revision"],
        preview_id=checked["preview"]["previewId"],
        request_key="synthetic-approval-request-" + str(len(lab.oa.writes)),
    )["receipt"]
    task, state, aid = current(svc, tid)
    flow = TrustedFlowReader(svc)
    auth_pid = svc.write_authorizations.create_presentation(
        aid, user_subject=OWNER, endpoint_id=endpoint or task["endpoint"]
    )["presentation_id"]
    for _ in range(3):
        result = flow.status(flow.context("authorize", aid, auth_pid))
        assert result["state"] == "authorized"

    return aid


def batch(lab, tid):
    b = lab.service.tasks.get_batch_for_task(parent_task_id=tid, user_subject=OWNER)
    return b["state"], b["current_ordinal"], b["succeeded_count"], b["failed_count"]


def test_visible_followup_hides_only_the_bound_locator():
    from agentbridge.core.conversation_cards import public_prompt

    task = {"code": "AC123456"}
    assert public_prompt("查看原任务 AC123456", task) == "查看原任务"
    assert public_prompt("拟一版审批意见，提醒核对时间 原任务 ac123456", task) == "拟一版审批意见，提醒核对时间"
    assert public_prompt("把日志 AC123456 改为三小时", task) == "把日志 改为三小时"
    for text in ("发票 AC123456", "拟一版审批意见 原任务 12345678", "查看日志 AC1234567"):
        assert public_prompt(text, task) == text


def test_each_authorization_advances_just_one_item(lab, shared_oa):
    tid, _ = start(lab, shared_oa)
    for n in range(1, 8):
        page = view(lab)
        message = page["messages"][-1]
        assert message["task"]["card"]["action"] == "open"
        assert message["task"]["card"]["label"] == "核对业务结算单"
        assert f"原清单第 {n if n < 4 else n + 1} 项" in message["task"]["card"]["progress"]
        assert f"第 {n}/7 项" in message["task"]["card"]["progress"]
        assert message["task"]["code"] not in message["text"]
        assert page["messages"][-2]["text"] == "办理第 1、2、3、5、6、7、8 项待办"
        body = dict(
            action="openCard",
            ticket=message["seq"] // 2,
            context=page["context"],
            expectedRevision=page["revision"],
            conversationId=page["activeId"],
        )

        def open_card():
            return conversations.workspace(lab.service.workspace, lab.account, body, service=lab.service)

        with pytest.raises(WorkspaceConflictError):
            open_card()
        displayed(lab)
        assert set(open_card()) == {"url"}
        approve(lab, tid)
        assert len(lab.oa.writes) == n - 1
        assert view(lab)["messages"][-1]["task"]["card"]["label"] == "已授权，等待提交"
        with pytest.raises(WorkspaceConflictError):
            open_card()
        execution.cycle(lab.service)
        execution.cycle(lab.service)
        with pytest.raises(WorkspaceConflictError):
            open_card()  # A stale button never opens the next item.
        assert len(lab.oa.writes) == n
        assert batch(lab, tid)[2:] == (n, 0)
    assert view(lab)["messages"][-1]["task"]["status"] == "succeeded"


def test_expired_authorization_never_dispatched(lab, shared_oa):
    tid, _ = start(lab, shared_oa)
    aid = approve(lab, tid)
    auth = lab.service.write_authorizations
    after = datetime.fromisoformat(auth.get(aid)["expires_at"]) + timedelta(seconds=1)
    with patch.object(auth, "clock", return_value=after):
        assert auth.get(aid)["state"] == "expired"
        execution.cycle(lab.service)
        assert not lab.oa.writes
        assert view(lab)["messages"][-1]["task"]["card"]["action"] is None
        assert batch(lab, tid)[0] == "expired"
    shared_oa(QUERY)
    message = view(lab)["messages"][-1]["oaRows"]["prefix"]
    _, fresh = shared_oa(message + " 第 1 项待办")
    assert fresh and fresh != tid and not lab.oa.writes


def test_uncertain_claim_and_manual_continue_never_replay(lab, shared_oa):
    tid, code = start(lab, shared_oa)
    approve(lab, tid)
    with patch.object(lab.service, "resume_interaction", side_effect=TimeoutError) as send:
        execution.cycle(lab.service)
        execution.cycle(lab.service)
        shared_oa("继续原任务 " + code)
        assert send.call_count == 1
        assert view(lab)["messages"][-1]["task"]["status"] == "outcome_unknown"


@pytest.mark.parametrize("unified", [False, True])
def test_worklog_authorization_progresses_without_chat(shared, monkeypatch, unified):
    service = shared.service
    if unified:
        from agentbridge.core import conversation_heads
        with service.tasks._connect() as db:
            conversation_heads.activate(db, logs.OWNER, conversations.endpoints(db, logs.OWNER))
    task = shared.ask(FILL)["task"]
    if unified:
        assert shared.ask(FILL)["task"]["taskId"] == task["taskId"]
    assert task["card"]["action"] == "open"
    monkeypatch.setattr(
        shared.write, "probe_session", lambda worker: {"observed_principal_ref": "Alice"}, raising=False
    )
    drafts = BusinessDraftService(service)
    row, _, sid = current(service, task["taskId"])
    pid = None
    if unified:
        pid = service.field_submissions.create_presentation(
            sid, user_subject=logs.OWNER, endpoint_id=row["endpoint"]
        )["presentation_id"]
    csrf = drafts.open(sid, presentation_id=pid)["csrfToken"]
    args = dict(source_submission_id=sid, csrf_token=csrf, csrf_cookie=csrf, expected_revision=1,
                **({"presentation_id": pid} if pid else {}))
    checked = drafts.preview(**args)
    drafts.approve(
        **args, preview_id=checked["preview"]["previewId"], request_key="synthetic-authorization-request"
    )
    assert not shared.write.created_payload
    execution.cycle(service)
    assert shared.write.created_payload["hours"] == 1
    assert shared.ask("查看原任务 " + task["code"])["task"]["status"] == "succeeded"


@pytest.fixture
def paired(lab, chats, monkeypatch):
    service = lab.service
    with service.tasks._connect() as db:
        routes = conversations.endpoints(db, OWNER)
        token = routes[lab.account["endpoint_id"]]["credential"]
        for eid, route in routes.items():
            if route["channel"] != "telegram":
                continue
            if route["routeRef"] == "two":
                db.execute("DELETE FROM conversation_members WHERE endpoint=?", (eid,))
            else:
                endpoint = route["key"]
                db.execute(
                    """UPDATE client_endpoints SET capabilities_json='["timeline_message","trusted_interaction"]'
                    WHERE endpoint_id=?""",
                    (eid,),
                )
        db.execute("UPDATE conversation_directory SET sync='all' WHERE conversation=?", (lab.cid,))
    # shared_oa calls the lower-level enqueue. Apply the same pin as enqueue_web.
    enqueue = turns._enqueue

    def pin(db, *args, **kwargs):
        turn = enqueue(db, *args, **kwargs)
        mirrors.pin(db, turn, routes)
        return turn

    monkeypatch.setattr(turns, "_enqueue", pin)
    args = (service, OWNER, "openclaw", "openclaw-gateway", endpoint, token)
    delivery.activate(*args)
    with service.tasks._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM telegram_notification_consumers").fetchone()[0] == 1

    def claim():
        return delivery.claim(*args, 10, 30)

    def call(item, action):
        return delivery.handle(
            service,
            subject=OWNER,
            host="openclaw",
            instance="openclaw-gateway",
            token_id=token,
            endpoint_key=endpoint,
            pairing_ref=item["pairingRef"],
            delivery_id=item["deliveryId"],
            attempt_count=item["attemptCount"],
            action=action,
        )

    return claim, call, endpoint


@pytest.mark.parametrize("revoke", [False, True])
def test_gateway_claim_distinguishes_workspace_from_legacy_web(lab, shared_oa, chats, paired, revoke):
    claim, call, key = paired
    svc = lab.service
    with svc.tasks._connect() as db:
        routes = conversations.endpoints(db, OWNER)
        token = routes[lab.account["endpoint_id"]]["credential"]
        db.execute("DELETE FROM telegram_notification_consumers WHERE subject=?", (OWNER,))
    legacy, _ = svc.tasks.ensure_endpoint(
        user_subject=OWNER, agent_host="openclaw", token_id=token,
        client_type="web", endpoint_key="web:legacy:isolated", external_subject=OWNER,
        conversation_ref="legacy-web-isolated",
    )
    with svc.tasks._connect() as db:
        assert legacy["endpoint_id"] not in conversations.endpoints(db, OWNER)
        if revoke:
            routes.pop(next(eid for eid, route in routes.items() if route["key"] == key))
    svc.claim_host_notifications(
        user_subject=OWNER, agent_host="openclaw", host_instance_id="openclaw-gateway",
        endpoint_key=key, notification_token_id=token,
    )
    with svc.tasks._connect() as db:
        rows = db.execute("SELECT source FROM telegram_notification_consumers WHERE subject=?", (OWNER,)).fetchall()
        assert [r[0] for r in rows] == ([] if revoke else [lab.account["endpoint_id"]])
    if not revoke:
        tid, _ = start(lab, shared_oa)
        (item,) = claim()
        assert item["sourceTaskId"] == tid and item["notificationKind"] == "trusted_interaction"
        assert call(item, "issue")["interaction"]["presentation"]["individualized"]
        assert call(item, "begin")["allowed"]
        assert not call(item, "begin")["allowed"] and not lab.oa.writes


@pytest.mark.parametrize("channel", ["web", "telegram"])
def test_private_delivery_issue_and_revocation(lab, shared_oa, chats, paired, channel):
    claim, call, endpoint = paired
    if channel == "web":
        tid, code = start(lab, shared_oa)
    else:
        chats(QUERY)
        tid = chats("办理第 1、2 项待办").task
    assert tid
    (item,) = claim()
    assert item["notificationKind"] == "trusted_interaction" and item["sourceTaskId"] == tid
    assert "url" not in str(item)
    issued = call(item, "issue")["interaction"]["presentation"]
    assert issued["individualized"] and issued["endpointId"]
    assert call(item, "begin")["allowed"]
    assert not call(item, "begin")["allowed"]
    assert not claim()
    approve(lab, tid, issued["endpointId"])
    execution.cycle(lab.service)
    assert len(lab.oa.writes) == 1
    (second,) = claim()
    assert second["sourceEventId"] != item["sourceEventId"]
    presentation = call(second, "issue")["interaction"]["presentation"]
    _, _, sid = current(lab.service, tid)
    lab.service.field_submissions.get_presentation(sid, presentation["presentationId"])
    with lab.service.tasks._connect() as db:
        if channel == "web":
            mirrors.changes(db, OWNER, endpoint)
            turn = db.execute("SELECT turn FROM conversation_mirror_tasks WHERE task=?", (tid,)).fetchone()[0]
            update = mirrors._content(db, mirrors._source(db, turn), "update", task_id=tid)
            assert "第 2/7 项" in update and code not in update
            db.execute("UPDATE conversation_mirrors SET paused=1 WHERE turn=?", (turn,))
        else:
            db.execute(
                "UPDATE conversation_members SET generation='changed' WHERE conversation=?", (lab.cid,)
            )
        assert not db.execute("SELECT 1 FROM notification_outbox WHERE task_id=?", (tid,)).fetchone()
    assert not call(second, "begin")["allowed"]
    with pytest.raises(KeyError):
        lab.service.field_submissions.get_presentation(sid, presentation["presentationId"])


@pytest.mark.parametrize("profile", FULL_REVIEW_PROFILES)
def test_registered_shared_oa_card_and_verified_write(lab, shared_oa, profile):
    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("synthetic-single", profile=profile)
    shared_oa(QUERY)
    _, tid = shared_oa("办理第1项待办")
    task = view(lab)["messages"][-1]["task"]
    contract = next(p for p in BY_ID.values() if p.review_kind == profile and p.view_kind == "approval")
    assert task["taskId"] == tid and task["card"]["label"] == contract.entry_label
    aid = approve(lab, tid)
    execution.cycle(lab.service)
    authorization = lab.service.write_authorizations.get(aid)
    operation = lab.service.operations.get(authorization["commit_operation_id"])
    assert operation["status"] == "succeeded"
    assert operation["result"]["verification"]["confirmed"]
    assert len(lab.oa.writes) == 1


def test_exact_duplicate_reopens_only_its_own_selection(lab, shared_oa):
    tid, _ = start(lab, shared_oa)
    original = view(lab)["messages"][-1]["task"]
    message = view(lab)["messages"][1]["oaRows"]["prefix"]
    answer, same = shared_oa(message + " 第 1、2、3、5、6、7、8 项待办")
    assert "未重复准备" in answer and same == tid
    assert view(lab)["messages"][-1]["task"]["cardRevision"] == original["cardRevision"]
    assert not shared_oa(message + " 第 1、2、4 项待办")[1]
    assert not lab.oa.writes


def test_old_approval_is_not_adopted_on_restart(lab, shared_oa):
    tid, _ = start(lab, shared_oa)
    with patch.object(execution, "enqueue"):
        aid = approve(lab, tid)
    execution.cycle(lab.service)
    reader = TrustedFlowReader(lab.service)
    assert reader.status(reader.context("authorize", aid, None))["title"] == "已授权，尚未提交"
    assert not lab.oa.writes
    assert view(lab)["messages"][-1]["task"]["card"]["action"] == "submit"


def test_dispatch_revalidates_membership(lab, shared_oa):
    tid, _ = start(lab, shared_oa)
    approve(lab, tid)
    with lab.service.tasks._connect() as db:
        db.execute("UPDATE conversation_members SET generation='rebound' WHERE conversation=?", (lab.cid,))
    execution.cycle(lab.service)
    assert not lab.oa.writes
    with lab.service.tasks._connect() as db:
        assert (
            db.execute("SELECT state FROM conversation_resumptions WHERE task_id=?", (tid,)).fetchone()[0]
            == "blocked"
        )


def test_paired_unconsumed_expiry_requires_a_new_decision(lab, shared_oa, paired):
    claim, call, _ = paired
    tid, _ = start(lab, shared_oa)
    (item,) = claim()
    issued = call(item, "issue")["interaction"]["presentation"]
    assert call(item, "begin")["allowed"]
    aid = approve(lab, tid, issued["endpointId"])
    auth = lab.service.write_authorizations
    after = datetime.fromisoformat(auth.get(aid)["expires_at"]) + timedelta(seconds=1)
    with patch.object(auth, "clock", return_value=after):
        assert auth.get(aid)["state"] == "expired"
        execution.cycle(lab.service)
        assert batch(lab, tid)[0] == "expired"
    shared_oa(QUERY)
    message = view(lab)["messages"][-1]["oaRows"]["prefix"]
    _, fresh = shared_oa(message + " 第 1 项待办")
    assert fresh and fresh != tid and not lab.oa.writes


def test_only_one_coordinator_can_claim_the_same_decision(lab, shared_oa):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    tid, code = start(lab, shared_oa)
    approve(lab, tid)
    service = lab.service
    claimed, release = Event(), Event()
    resume = service.resume_interaction

    def hold(**kwargs):
        claimed.set()
        assert release.wait(10)
        return resume(**kwargs)

    with patch.object(service, "resume_interaction", side_effect=hold) as send, ThreadPoolExecutor(1) as pool:
        running = pool.submit(execution.cycle, service)
        try:
            assert claimed.wait(5)
            execution.cycle(service)
            shared_oa("继续原任务 " + code)
            assert send.call_count == 1
            assert not lab.oa.writes
        finally:
            release.set()
        running.result(timeout=10)
    assert len(lab.oa.writes) == 1


def test_mixed_items_each_have_their_own_card(lab, shared_oa):
    profiles = ["leave", "attendance_confirmation", "weekly_report", "business_settlement"]
    lab.oa.data["affairs"].clear()
    for n, profile in enumerate(profiles):
        lab.oa.add_affair(f"synthetic-{n}", profile=profile)
    shared_oa(QUERY)
    _, tid = shared_oa("办理第1、2、3、4项待办")
    labels = ["核对请假申请", "核对月度考勤", "核对周报", "核对业务结算单"]
    for i, label in enumerate(labels):
        card = view(lab)["messages"][-1]["task"]["card"]
        assert card["label"] == label and card["action"] == "open"
        assert len(lab.oa.writes) == i
        approve(lab, tid)
        execution.cycle(lab.service)
    assert len(lab.oa.writes) == len(labels)
    assert batch(lab, tid)[2:] == (4, 0)


@pytest.mark.parametrize("profile", FULL_REVIEW_PROFILES)
@pytest.mark.parametrize("channel", ["telegram", "web"])
def test_named_workflow_card_and_result(lab, shared_oa, chats, paired, profile, channel):
    from agentbridge.core.conversation_oa_selection import WORKFLOW_NAMES

    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("synthetic-business", profile=profile)
    name = WORKFLOW_NAMES[profile]
    scope = "办理所有的" + name
    if channel == "telegram":
        chats(QUERY)
        preview = chats(scope)
        assert "匹配 1 项" in preview.text, preview.text
        tid = chats("办理候选 第 1 项待办", reply=preview.mid).task
    else:
        shared_oa(QUERY)
        displayed(lab)
        preview, _ = shared_oa(scope)
        assert "匹配 1 项" in preview, preview
        prefix = view(lab)["messages"][-1]["oaRows"]["prefix"]
        displayed(lab)
        _, tid = shared_oa(prefix + " 第 1 项待办")
    assert tid and view(lab)["messages"][-1]["task"]["card"]["action"] == "open"
    assert not lab.oa.writes
    endpoint = None
    if channel == "telegram":
        (item,) = paired[0]()
        endpoint = paired[1](item, "issue")["interaction"]["presentation"]["endpointId"]
        assert paired[1](item, "begin")["allowed"]
    aid = approve(lab, tid, endpoint)
    execution.cycle(lab.service)
    auth = lab.service.write_authorizations.get(aid)
    assert lab.service.operations.get(auth["commit_operation_id"])["result"]["verification"]["confirmed"]
    card = view(lab)["messages"][-1]["task"]["card"]
    assert card["action"] is None and card["label"] == name + " · 办理成功"
    flow = TrustedFlowReader(lab.service)
    outcome = flow.status(flow.context("authorize", aid, None))
    assert outcome["terminal"] and outcome["title"] == card["label"]
    if channel == "telegram":
        (result,) = paired[0]()
        assert card["label"] in paired[1](result, "issue")["publicText"]
    assert len(lab.oa.writes) == 1
