"""RTU alarm ordering, authorization and content-free receipts against a synthetic downstream."""
import json
import os
from types import SimpleNamespace

import pytest

from agentbridge.core import conversations, conversation_execution, conversation_tool_alarm as alarms
from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_operations as operations
from agentbridge.core import conversation_tool_prepare as forms
from agentbridge.core.business_drafts import BusinessDraftError, BusinessDraftService
from tests.support import action_matrix_acceptance as matrix
from tests.support.native_display import direct
from tests.support.native_tool_scenarios import OWNER, HOSTS
from tests.support.web_items import present
from tests.test_native_cross_endpoint import conversation, _step, _finish
from tests.test_native_form_proposals import (
    _request, finish, _autonomy, make_start, lab, shared_oa, ephemeral_key, current, OWNER as OA_OWNER,
)
from tests.test_native_multisource import _group
from tests.test_native_parity import _bind_tasks


@pytest.fixture
def alarm_lab(conversation, tmp_path, monkeypatch):
    service, start, _ = conversation
    _bind_tasks(service, monkeypatch)
    routes = [dict(r, smartlight=True, autonomy=True, links=True, trustedPrepare=True, trustedCards=True, operations=True)
              for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    transport = matrix.MatrixSmartlightTransport(tmp_path / "synthetic-alarms.json")
    adapter = matrix.SmartlightCentralAdapter(base_url=matrix.HTTP_ORIGIN + "/smartlight/", allow_insecure_http=True)
    service._adapters_by_system["smartlight"] = adapter
    service._adapter_systems["smartlight-central"] = "smartlight"
    service._worker_factories_by_system["smartlight"] = lambda *_: matrix.NetworkFreeHttpWorker(transport)
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="smartlight", expected_principal_ref=OWNER)
    service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
    service.session_states.save(session["session_id"], {"cookies": [], "http": {
        "access_token": "synthetic", "refresh_token": "synthetic",
        "principal": dict(account=OWNER, name=OWNER, organId="org", organroleId="role", userId="user")}})
    for number in (1, 2, 3):
        alarm = f"a{number}"
        transport.add_alarm(alarm)
        transport.data["alarms"][alarm]["rtuName"] = f"合成设备{number}"
        transport.data["remarks"][alarm] = dict(hitchAlarmId=alarm, remark=f"原文{number}")
    calls = []
    invoke = service.invoke

    def tracked(**kw):
        calls.append(kw["capability_name"])
        return invoke(**kw)

    monkeypatch.setattr(service, "invoke", tracked)
    return SimpleNamespace(service=service, start=start, data=transport.data, calls=calls)


def _list(lab, host):
    op, view = lab.start(host + "-web", "列出照明 RTU 告警")
    view, (found,) = _group(op, view, (alarms.LIST, {}))
    assert found["status"] == "succeeded", found
    answer = direct(lab, op, view, "read_result", dict(resultRef=found["resultRef"], positions=[3, 1]))
    assert answer.index("合成设备3") < answer.index("合成设备1") and "合成设备2" not in answer


def _source(view):
    source, = json.loads(view["toolSession"]["system"].split("或 analyze_results。")[-1].splitlines()[0])
    assert source["source"] == alarms.LIST and source["displayedSourcePositions"] == [3, 1]
    return dict(resultRef=source["resultRef"], displayPosition=2)


@pytest.mark.parametrize("host", HOSTS)
def test_first_page_alarm_order_remains_actionable_with_more_pages(alarm_lab, host, monkeypatch):
    lab = alarm_lab
    adapter = lab.service._adapters_by_system["smartlight"]
    rows = list(lab.data["alarms"].values())
    rows.extend(dict(rows[-1], hitchAlarmId=f"a{i}", rtuName=f"合成设备{i}") for i in range(4, 9))

    def first_page(*_, size, page, **kwargs):
        assert page == 1
        return dict(RtuHisHitchAlarm=dict(list=rows[:size], totalCount=len(rows)))

    monkeypatch.setattr(adapter, "_alarm_list_page", first_page)
    op, view = lab.start(host + "-web", "取首页 3 条，再按 3、1 排序")
    view, (result,) = _group(op, view, (alarms.LIST, dict(page=1, size=3)))
    answer = direct(lab, op, view, "read_result", dict(resultRef=result["resultRef"], positions=[3, 1]))
    assert "首页 3 项" in answer and "共 8 项" in answer and "展示 2 项" in answer
    assert answer.index("合成设备3") < answer.index("合成设备1")
    assert "合成设备2" not in answer and "合成设备4" not in answer
    _card(lab, host, remark="")


@pytest.mark.parametrize("delta", [
    dict(page=2), dict(total=None), dict(total=1), dict(count=2), dict(size=4),
    dict(hasMore=False), dict(truncated=True), dict(partial=True), dict(coverage={}),
    dict(coverage=dict(status="partial", dateScope="returned_page", complete=False,
                       scannedCount=3, matchedCount=3, parseableCount=2)),
])
def test_inconsistent_alarm_page_never_certifies_display_order(delta):
    from agentbridge.core import conversation_tool_display as display
    coverage = dict(status="partial", dateScope="returned_page", complete=False,
                    scannedCount=3, matchedCount=3, parseableCount=3)
    data = dict(page=1, size=3, count=3, total=8, coverage=coverage, alarmSource="rtu",
                items=[dict(id=str(i), device=f"合成设备{i}") for i in range(3)])
    data.update(delta)
    call = dict(key=alarms.LIST, args=dict(display="list"))
    assert display.prepare(dict(private={}), [call], [dict(status="succeeded", result=data)]) is None


def _action(lab, host, name, text, **values):
    op, view = lab.start(host + "-web", text)
    answer = direct(lab, op, view, forms.KEYS[name], dict(mode="prepare", **_source(view), **values),
                    display="card", shown=False)
    assert "尚未提交" in answer
    assert lab.calls == ["smartlight.alarm.list", name]
    with lab.service.tasks._connect() as db:
        task, = db.execute("SELECT task_id FROM conversation_actions WHERE kind='card' AND state='waiting'").fetchone()
    (item, _), = present(lab.service, OWNER)
    assert item["kind"] == "card"
    iid = lab.service.tasks.get_task(task, user_subject=OWNER)["current_interaction_id"]
    with lab.service.tasks._connect() as db:
        route = conversations.endpoints(db, OWNER)[host + "-web"]
    interaction = lab.service.present_interaction(user_subject=OWNER, agent_host=host, endpoint_key=route["key"],
                                                 interaction_id=iid, continuous_flow=True)["interaction"]
    presentation = interaction["presentation"]["presentationId"]
    record = lab.service.interactions.get(iid, user_subject=OWNER)
    return record["resource_id"], presentation, task


def _card(lab, host, **values):
    text = "清空第二条的备注" if values.get("remark") == "" else "编辑第二条备注"
    source_id, presentation, task = _action(lab, host, alarms.REMARK, text, **values)
    drafts = BusinessDraftService(lab.service)
    page = drafts.open(source_id, presentation_id=presentation)
    args = dict(source_submission_id=source_id, csrf_token=page["csrfToken"], csrf_cookie=page["csrfToken"],
                presentation_id=presentation, expected_revision=page["state"]["revision"])
    state = page["state"]
    assert state["values"] == dict(remark=values.get("remark", "原文1"))
    assert "原文1" in str(state["ui"]["review"]) and "a1" in str(state["ui"]["review"])
    assert "原文2" not in str(page) and "原文3" not in str(page) and not lab.data["writes"]
    return drafts, args, task


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("lost", [False, True])
def test_clear_displayed_alarm_once_and_query_receipt(alarm_lab, host, lost):
    lab = alarm_lab
    _list(lab, HOSTS[HOSTS.index(host) - 1])
    drafts, args, task = _card(lab, host, remark="")
    checked = drafts.preview(**args)
    summary = checked["preview"]["summary"]
    assert "清空" in summary["effect"] and "原文1" in str(summary["fields"])
    assert not lab.data["writes"]
    decision = drafts.approve(**args, preview_id=checked["preview"]["previewId"], request_key="synthetic-remark")
    assert not lab.data["writes"]
    if lost:
        lab.data["fault"] = "lost_reply"
    for _ in range(2):
        conversation_execution.cycle(lab.service)
    assert lab.data["writes"] == [dict(action="saveRtuAlarmRemark", alarm_id="a1")]
    assert [lab.data["remarks"][f"a{i}"]["remark"] for i in (1, 2, 3)] == ["", "原文2", "原文3"]
    auth = lab.service.write_authorizations.get(decision["receipt"]["authorizationId"])
    oid = auth["commit_operation_id"]
    op, view = lab.start(HOSTS[HOSTS.index(host) - 2] + "-web", "核对清空备注的原操作")
    view, receipt = _step(op, view, operations.GET, dict(operation_id=oid))
    detail = receipt["operation"]
    assert detail["originalTask"]["originTurn"] == 2 and detail["originalTask"]["displayPosition"] == 1
    assert not any(raw in str(receipt) for raw in ("原文", task, auth["authorization_id"], "hitchAlarmId"))
    if lost:
        assert detail["verificationStatus"] == "unknown" and detail["retryAllowed"] is False
        assert detail["failureStage"] == "submission_or_readback" and "businessResult" not in detail
    else:
        assert detail["verificationStatus"] == "verified" and detail["businessResult"]["remarkCleared"]
    _finish(op, view, "结果未知，勿重试。" if lost else "已核对该条备注。")
    assert len(lab.data["writes"]) == 1


@pytest.mark.parametrize("values", [{}, {"remark": "新备注"}])
def test_omission_preserves_the_old_value_and_edit_is_distinct(alarm_lab, values):
    _list(alarm_lab, "pi")
    drafts, args, _ = _card(alarm_lab, "nanobot", **values)
    assert alarm_lab.data["remarks"]["a1"]["remark"] == "原文1"
    if not values:
        # A retained default must not revert a concurrent edit even when it now differs from the server.
        for current_value in ("原文1", "别人已更新"):
            alarm_lab.data["remarks"]["a1"]["remark"] = current_value
            with pytest.raises(BusinessDraftError) as invalid:
                drafts.preview(**args)
            assert invalid.value.code == "DRAFT_FIELDS_INVALID"
        assert not alarm_lab.data["writes"]


def test_concurrent_remark_change_requires_review(alarm_lab):
    _list(alarm_lab, "openclaw")
    drafts, args, _ = _card(alarm_lab, "pi", remark="")
    checked = drafts.preview(**args)
    alarm_lab.data["remarks"]["a1"]["remark"] = "并发修改"
    with pytest.raises(BusinessDraftError) as exc:
        drafts.approve(**args, preview_id=checked["preview"]["previewId"], request_key="synthetic-conflict")
    assert exc.value.code == "DRAFT_REVIEW_CHANGED"
    assert "并发修改" in str(exc.value.current["preview"]["summary"])
    conversation_execution.cycle(alarm_lab.service)
    assert not alarm_lab.data["writes"]


def test_hidden_rows_wrong_receipt_and_preview_do_not_create_tasks(alarm_lab):
    lab = alarm_lab
    _list(lab, "nanobot")
    op, view = lab.start("pi-web", "只预检第二条的备注")
    args = _source(view)
    key = forms.KEYS[alarms.REMARK]
    for target in [dict(args, displayPosition=3), dict(args, resultRef="f"*32),
                   dict(args, alarm_id="a2"), dict(resultRef=args["resultRef"])]:
        view, (answer,) = _group(op, view, (key, dict(target, mode="prepare", remark="")))
        assert answer["status"] == "clarification_required" and not answer["executed"]
    view, preview = _step(op, view, key, dict(args, mode="preview", remark=""))
    assert preview["verified"] and not preview["created"]
    _finish(op, view, "仅预检，未创建卡片。")
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_business_tasks").fetchone()
    assert lab.calls == ["smartlight.alarm.list"] and not lab.data["writes"]


@pytest.mark.parametrize("name, endpoint", [
    (alarms.DISPOSE, "setRtuConductStatusDisposed"),
    (alarms.REPORT, "updateIsSubmitWorkArea"),
    (alarms.RETRACT, "cancleSubmitWorkArea"),
])
@pytest.mark.parametrize("fault", ["none", "revoked", "lost_reply"])
def test_alarm_action_matrix(alarm_lab, name, endpoint, fault):
    from tests.authorization_fixtures import grant_permissions
    from agentbridge.core.user_grants import CAPABILITY_PERMISSIONS
    from tests.test_conversation_controlled_actions import decide
    lab = alarm_lab
    if name == alarms.RETRACT:
        lab.data["alarms"]["a1"]["isSubmitWorkArea"] = 1
    _list(lab, "openclaw")
    aid, presentation, _ = _action(lab, "pi", name, "办理第二条告警")
    assert not lab.data["writes"]
    decide(lab.service, dict(authorization_id=aid), presentation)
    if fault == "revoked":
        permissions = set(lab.service.user_grants.get(OWNER)["permissions"])
        grant_permissions(lab.service.user_grants, OWNER, permissions - {CAPABILITY_PERMISSIONS[name]})
    if fault == "lost_reply":
        lab.data["fault"] = fault
    for _ in range(2):
        conversation_execution.cycle(lab.service)
    if fault == "revoked":
        assert not lab.data["writes"]
    else:
        assert lab.data["writes"] == [dict(action=endpoint, alarm_id="a1")]
        auth = lab.service.write_authorizations.get(aid)
        result = lab.service.operations.get(auth["commit_operation_id"])
        assert result["status"] == ("unknown" if fault == "lost_reply" else "succeeded")


def test_batch_receipt_has_per_item_evidence_without_task_handles(lab, shared_oa, monkeypatch, ephemeral_key):
    from tests.support.web_items import post
    from tests.test_conversation_controlled_actions import decide

    begin = _autonomy(lab, make_start(lab, monkeypatch), monkeypatch)
    policy = json.loads(os.environ[catalog.ROUTES])
    policy["routes"][0]["operations"] = True
    monkeypatch.setenv(catalog.ROUTES, json.dumps(policy))
    lab.oa.data["affairs"].clear()
    for i in range(3):
        lab.oa.add_affair(f"private-{i}", profile="weekly_report")
        lab.oa.data["affairs"][f"private-{i}"]["source"]["date"] = f"2026-10-1{i}"
    lab.oa.persist()
    op, view = begin("准备核对三条周报")
    view, source = _step(op, view, "oa_workflow_pending_list", {})
    _, tid = finish(lab, op, _request(op, view, forms.KEYS[forms.BATCH], mode="prepare", listRef=source["listRef"],
                                      rowRefs=[row["rowRef"] for row in source["items"]]))
    service = lab.service
    (_, body), = present(service, OA_OWNER)
    presentation = post(service, OA_OWNER, body, action="openCard")["url"].rsplit("/", 1)[-1]
    _, _, sid = current(service, tid)
    aid = decide(service, dict(input_id=sid), presentation)
    for _ in range(2):
        conversation_execution.cycle(service)
    oid = service.write_authorizations.get(aid)["commit_operation_id"]
    op, view = begin("核对周报批次逐项进度")
    view, result = _step(op, view, operations.GET, dict(operation_id=oid))
    receipt = result["operation"]
    assert receipt["verificationStatus"] == "verified" and receipt["businessResult"]["workflow_acknowledged"]
    task = receipt["originalTask"]
    assert task["originTurn"] == task["displayPosition"] == 1
    assert task["items"] == [dict(ordinal=1, state="verified"), dict(ordinal=2, state="waiting_user"),
                             dict(ordinal=3, state="queued")]
    assert all(value not in str(result) for value in (tid, aid, sid, "private-"))
    _finish(op, view, "第一条已核验，第二条待确认，第三条未开始。")
    assert len(lab.oa.writes) == 1


def _weekly_cancellation(lab, monkeypatch):
    from tests.test_native_workflow_lists import _hint

    begin = _autonomy(lab, make_start(lab, monkeypatch), monkeypatch)
    policy = json.loads(os.environ[catalog.ROUTES])
    policy["routes"][0]["operations"] = True
    monkeypatch.setenv(catalog.ROUTES, json.dumps(policy))
    lab.oa.data["affairs"].clear()
    for i in range(2):
        lab.oa.add_affair(f"weekly-{i}", profile="weekly_report")
        lab.oa.data["affairs"][f"weekly-{i}"]["source"]["date"] = f"2026-10-1{i}"
    lab.oa.persist()

    op, view = begin("列出 OA 待办")
    direct(lab, op, view, "oa_workflow_pending_list", dict(limit=10), shown=False)
    op, view = begin("按相反顺序展示刚才的清单")
    direct(lab, op, view, "read_result", dict(resultRef=_hint(view)["resultRef"], positions=[2, 1]), shown=False)
    op, view = begin("处理第二项周报")
    hint = _hint(view)
    assert [(r["sourcePosition"], r["displayPosition"]) for r in hint["items"]] == [(2, 1), (1, 2)]
    args = dict(mode="prepare", listRef=hint["listRef"], rowRef=hint["items"][1]["rowRef"])
    direct(lab, op, view, forms.KEYS["oa.weekly_report.acknowledgement.prepare"], args, shown=False, display="card")
    (card, _), = present(lab.service, OA_OWNER)
    assert card["kind"] == "card" and card["task"]["card"]["action"] == "open"

    op, view = begin("取消刚才生成的周报核对卡")
    view, listing = _step(op, view, operations.INTERACTION, {})
    target, = listing["items"]
    assert target["canCancel"] and target["revision"] == card["revision"]
    assert (target["originTicket"], target["displayPosition"]) == (3, 1)
    view, (proposal,) = _group(op, view, (operations.CANCEL, dict(taskRef=target["taskRef"])))
    assert proposal["status"] == "confirmation_required"
    _finish(op, view, "请本人确认取消周报核对卡。")
    (challenge, body), = present(lab.service, OA_OWNER)
    assert challenge["kind"] == "cancellation" and "第 3 轮第 1 张" in challenge["summary"]
    return body


@pytest.mark.parametrize("fault", [None, "version", "instance", "released", "revoked"])
def test_cancel_original_oa_card_after_coordinator_expiry(lab, shared_oa, monkeypatch, ephemeral_key, fault):
    from agentbridge.core.store_transactions import store_transaction
    from agentbridge.workspace.stores import WorkspaceConflictError
    from tests.authorization_fixtures import grant_permissions
    from tests.support.web_items import post

    service = lab.service
    body = _weekly_cancellation(lab, monkeypatch)
    with store_transaction(service.tasks) as db:
        waiting = list(db.execute("""SELECT a.kind, a.task_id FROM conversation_actions a
            JOIN conversation_item_receipts r USING(turn,action_id,revision)
            JOIN agent_tasks t ON t.task_id=a.task_id AND t.current_interaction_id=a.interaction_id
            WHERE a.state='waiting' AND r.endpoint='web' AND r.state='presented' AND t.status='waiting_user'"""))
        assert sorted(r[0] for r in waiting) == ["cancellation", "card"]
        tid, = {r[1] for r in waiting}
        lease = db.execute("SELECT * FROM agent_task_coordinator_leases WHERE task_id=?", (tid,)).fetchone()
        expires = "2000-01-01T00:00:00+00:00"
        db.execute("""UPDATE agent_task_coordinator_leases SET expires_at=?,version=?,host_instance_id=?,state=?
                   WHERE task_id=?""", (expires, lease["version"] + (fault == "version"),
                   "other-instance" if fault == "instance" else lease["host_instance_id"],
                   "released" if fault == "released" else lease["state"], tid))
    if fault == "revoked":
        permissions = set(service.user_grants.get(OA_OWNER)["permissions"])
        grant_permissions(service.user_grants, OA_OWNER, permissions - {"oa.weekly_report.approve"})

    if not fault:
        assert post(service, OA_OWNER, body, action="cancelItem", decision="confirm")["canceled"]
    # A stale binding and a repeated click must both fail without another effect.
    with pytest.raises(WorkspaceConflictError):
        post(service, OA_OWNER, body, action="cancelItem", decision="confirm")
    with service.tasks._connect() as db:
        task = db.execute("SELECT status FROM agent_tasks WHERE task_id=?", (tid,)).fetchone()
        assert task[0] == ("waiting_user" if fault else "canceled")
        states = [r[0] for r in db.execute("SELECT state FROM conversation_actions WHERE task_id=?", (tid,))]
        assert states == ["waiting" if fault else "canceled"] * 2
        effects = db.execute("SELECT state FROM conversation_effects WHERE kind='agentbridge_task_cancel'")
        assert [r[0] for r in effects] == ([] if fault else ["completed"])
        after = db.execute("SELECT * FROM agent_task_coordinator_leases WHERE task_id=?", (tid,)).fetchone()
        assert (after["expires_at"] == expires) == bool(fault)
        if not fault:
            assert all(after[k] == lease[k] for k in ("agent_host", "host_instance_id", "version", "state"))
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
    assert not lab.oa.writes


def test_alarm_revocation_before_execution_stops_clear(alarm_lab):
    from tests.authorization_fixtures import grant_permissions
    lab = alarm_lab
    _list(lab, "nanobot")
    drafts, args, _ = _card(lab, "pi", remark="")
    checked = drafts.preview(**args)
    drafts.approve(**args, preview_id=checked["preview"]["previewId"], request_key="synthetic-revocation")
    permissions = set(lab.service.user_grants.get(OWNER)["permissions"])
    grant_permissions(lab.service.user_grants, OWNER, permissions - {"smartlight.alarm.remark.write"})
    for _ in range(2):
        conversation_execution.cycle(lab.service)
    assert not lab.data["writes"] and lab.data["remarks"]["a1"]["remark"] == "原文1"


@pytest.mark.parametrize("kind", ["prepare", "commit", "unverified", "read", "failure"])
def test_operation_projection_keeps_only_verified_or_bounded_facts(alarm_lab, kind):
    lab = alarm_lab
    name = {"prepare": alarms.REMARK, "commit": "taihua.work_log.create",
            "read": "yuque.document.search", "failure": "oa.workflow.pending.list",
            "unverified": "smartlight.alarm.remark.update"}[kind]
    store = lab.service.operations
    row, _ = store.create(user_subject=OWNER, capability_name=name,
                          capability_version=lab.service.registry.get(name).version, input_summary={})
    oid = row["operation_id"]
    secret = "omitted-private-business-value"
    if kind == "failure":
        store.mark_failed(oid, code=secret, message=secret)
    elif kind == "unverified":
        store.mark_succeeded(oid, dict(verified=True, alarm=dict(remark=""), verification=dict(matched=False)))
    else:
        store.mark_succeeded(oid, dict(count=2, items=[secret], rollback=secret, effect=secret, status="created",
                                       verification=dict(matched=True, method=secret), workLog=dict(content=secret)))
    op, view = lab.start("pi-web", "核对操作记录")
    view, result = _step(op, view, operations.GET, dict(operation_id=oid))
    detail = result["operation"]
    assert secret not in str(detail)
    if kind == "prepare":
        assert not detail["submitted"] and detail["verificationStatus"] == "not_verified"
    elif kind == "commit":
        assert detail["verificationStatus"] == "verified" and detail["businessResult"] == dict(outcome="created")
    elif kind == "unverified":
        assert detail["verificationStatus"] == "not_verified" and "businessResult" not in detail
    elif kind == "read":
        assert detail["businessResult"] == dict(count=2, returned=1)
    else:
        assert detail["failureStage"] == "read" and "businessResult" not in detail
    _finish(op, view, "已核对操作记录。")


def test_same_name_replacement_and_changed_target_cannot_be_authorized(alarm_lab):
    lab = alarm_lab
    _list(lab, "nanobot")
    first, second = lab.data["alarms"]["a1"], lab.data["alarms"]["a2"]
    second["rtuName"] = first["rtuName"]
    lab.data["alarms"] = {"a2": second, "a1": first}
    drafts, args, _ = _card(lab, "openclaw", remark="")
    first["rtuId"] = "other-rtu"
    with pytest.raises(BusinessDraftError) as changed:
        drafts.preview(**args)
    assert changed.value.code == "DRAFT_TARGET_CHANGED"
    assert not lab.data["writes"]


def test_mismatched_alarm_readback_never_proves_a_clear(alarm_lab, monkeypatch):
    lab = alarm_lab
    _list(lab, "nanobot")
    drafts, args, _ = _card(lab, "pi", remark="")
    checked = drafts.preview(**args)
    decision = drafts.approve(**args, preview_id=checked["preview"]["previewId"], request_key="synthetic-mismatch")
    adapter = lab.service._adapters_by_system["smartlight"]
    saved = adapter.save_alarm_remark

    def swapped(worker, payload):
        response = saved(worker, payload)
        lab.data["remarks"]["a1"]["hitchAlarmId"] = "a2"
        return response

    monkeypatch.setattr(adapter, "save_alarm_remark", swapped)
    for _ in range(2):
        conversation_execution.cycle(lab.service)
    auth = lab.service.write_authorizations.get(decision["receipt"]["authorizationId"])
    assert lab.service.operations.get(auth["commit_operation_id"])["status"] == "unknown"
    assert lab.data["writes"] == [dict(action="saveRtuAlarmRemark", alarm_id="a1")]
