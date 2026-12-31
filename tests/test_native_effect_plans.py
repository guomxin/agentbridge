"""The host selects a verified daily preparation terminal through the ordinary tool loop."""
from datetime import date
import json
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_plans as plans
from agentbridge.core import conversation_tool_operations as operations
from agentbridge.core import conversation_tool_prepare as forms, conversation_turns as turns, conversations as conv
from agentbridge.core import conversation_worklog as log, conversation_heads
from agentbridge.core.store_transactions import store_transaction
from tests.support.web_items import present, post
from tests.test_conversation_lifecycle import expire, assert_no_write
from tests.test_native_cross_endpoint import _finish
from tests.test_native_trusted_routes import case, shared, FILL, HOST, LOG_OWNER, ROUTE, ephemeral_key, current
from tests.test_native_form_proposals import _request, finish


def _step(op, view, key, args):
    data = _request(op, view, key)
    data["calls"][0]["args"] = args
    reply = op("toolStep", **data)
    assert reply["mode"] == "continue"
    result, = reply["toolSession"]["groups"][-1]["results"]
    value = json.loads(result["content"])
    if args.get("view") == "detail" and "text" in value:
        return reply, value
    if "text" in value:
        value = json.loads(value["text"])
    if key == "describe":
        assert "items" in value
        return reply, value
    assert value["status"] == "succeeded"
    return reply, value["result"]


def _open(shared, monkeypatch, prompt, *, limits=None):
    service = shared.service
    approved = dict(ROUTE, host=HOST["agentHost"], instance=HOST["hostInstanceId"], version=HOST["hostVersion"],
                    channel="web", subject=LOG_OWNER, trustedPrepare=True, oa=True, taihua=True, plans=True,
                    links=True, planManage=True, autonomy=True, operations=True, trustedCards=True)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([approved]))
    with store_transaction(service.tasks) as db:
        routes = conv.endpoints(db, LOG_OWNER)
        conversation_heads.activate(db, LOG_OWNER, routes)
    with store_transaction(service.tasks) as db:
        endpoint = routes[shared.task["origin_endpoint_id"]]
        request = "shared:" + uuid4().hex
        tid = turns._enqueue(db, LOG_OWNER, shared.cid, routes, endpoint["id"], request, turns._hash(prompt), prompt,
                             context=shared.view()["context"], turn_limits=limits)

    def op(action, **data):
        return turns.host_call(service.workspace, LOG_OWNER, endpoint["credential"], HOST, action,
                               dict(requestKey=request, endpointKey=endpoint["key"], runId=tid, **data), service=service)

    view = op("open", message=prompt, skillProtocol=1, hasExtras=False, toolProtocol=1, toolRoute=ROUTE)
    assert view["mode"] == "shared" and view.get("toolSession"), (list(view), view.get("directReply"))
    return op, view


@pytest.fixture
def log_card(ephemeral_key, shared, monkeypatch, request):
    service = shared.service
    variant = getattr(request, "param", None)
    period = variant in ("month", "cross_month", "v1")
    begin = "2026-06-29" if variant == "cross_month" else "2026-07-01"
    op, view = _open(shared, monkeypatch, f"汇总 {begin} 至 7 月底的 OA，7 月 31 日填三小时" if period else FILL)
    if plans.CATALOG not in [s["name"] for s in view["toolSession"]["tools"]]:
        view, _ = _step(op, view, "describe", {"keys": [plans.CATALOG, plans.PREVIEW, plans.PREPARE]})
    view, summary = _step(op, view, plans.CATALOG, {"system":"taihua"})
    assert forms.LOG in {e["name"] for e in summary["entries"]}
    args = log.proposal_for(log.parse(FILL, today=date(2026, 8, 30)))
    if period:
        def period_read(name, worker, arguments):
            assert arguments["start_date"] == begin and arguments["end_date"] == "2026-07-31"
            result = shared.read(name, worker, arguments)
            result["items"][0].update(title="人工修复系统通知 " + result["collection"], date=begin)
            result["coverage"].update(requestedRange={"start": begin, "end": "2026-07-31"})
            return result

        monkeypatch.setattr(service.adapter.invoke_capability, "side_effect", period_read)
        args["constraints"]["temporal"].update(start=begin, end="2026-07-31")
        args["steps"][-1]["arguments"].update(log_date="2026-07-31", hours=3, project="项目甲")
        if variant == "v1":
            args.pop("constraints")
            args["schemaVersion"] = plans._V1
            source, sink = args["steps"][0], args["steps"][-1]
            source["arguments"] = dict(start_date=begin, end_date="2026-07-31", limit=50)
            draft = dict(stepKey="draft", kind="transform", transformName="work_items_to_log_draft.v1",
                         dependsOn=[source["stepKey"]], bindings=dict(items=dict(step=source["stepKey"], pointer="/items")))
            sink["bindings"]["content"].pop("mode")
            args["steps"] = [source, draft, sink]
    if variant == "custom":
        for step in args["steps"]:
            step["stepKey"] = "custom_" + step["stepKey"]
            if "dependsOn" in step:
                step["dependsOn"] = ["custom_" + source for source in step["dependsOn"]]
            for binding in step.get("bindings", {}).values():
                for entry in binding.get("items", [binding]):
                    entry["step"] = "custom_" + entry["step"]
            if step.get("capabilityName", "").endswith(".list"):
                step["arguments"]["limit"] = 55
    args["schema_version"] = args.pop("schemaVersion")
    args["expected_revision"] = summary["catalogRevision"]
    for step in args["steps"]:
        name = step.get("capabilityName") or step["transformName"]
        details = dict(view="detail", kind=step["kind"], name=name, expected_revision=args["expected_revision"])
        data = _request(op, view, plans.CATALOG)
        data["calls"] = [dict(key=plans.CATALOG, args=dict(details, section=section),
                              callId=uuid4().hex, nativeId=uuid4().hex)
                         for section in ("input", "output", "planning")]
        view = op("toolStep", **data)
        assert view["mode"] == "continue"
    view, preview = _step(op, view, plans.PREVIEW, args)
    assert preview["compiled"] and preview["requiresTrustedCard"] and not preview["started"]
    if period:
        assert preview["dateRange"] == {"start": begin, "end": "2026-07-31"}
        assert preview["logDate"] == "2026-07-31" and shared.read_calls == 0
    with service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM task_plans").fetchone()
    message, task = finish(shared, op, _request(op, view, plans.PREPARE, **args), owner=LOG_OWNER)
    assert task and "核对" in message and current(service, task)[1]["canCancel"]
    assert not shared.write.created_payload
    with service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM task_plans").fetchone()[0] == 1
    return task


def test_single_plan_terminal_uses_daily_reservation(log_card, shared):
    assert shared.read_calls == 2 and current(shared.service, log_card)[1]["canModify"]


@pytest.mark.parametrize("variant", ["empty", "partial", "automatic"])
def test_native_log_terminal_reports_verified_reason_instead_of_phantom_card(ephemeral_key, shared, monkeypatch, variant):
    service = shared.service

    def read(name, worker, arguments):
        result = shared.read(name, worker, arguments)
        if variant == "automatic":
            result["items"][0]["is_automatic"] = True
        else:
            result["items"] = []
            result["coverage"].update(scannedCount=0, matchedCount=0, hasMore=variant == "partial")
        return result

    monkeypatch.setattr(service.adapter.invoke_capability, "side_effect", read)
    op, view = _open(shared, monkeypatch, FILL)
    if plans.CATALOG not in [s["name"] for s in view["toolSession"]["tools"]]:
        view, _ = _step(op, view, "describe", {"keys": [plans.CATALOG, plans.PREPARE]})
    view, summary = _step(op, view, plans.CATALOG, {"system": "taihua"})
    args = log.proposal_for(log.parse(FILL, today=date(2026, 8, 30)))
    args["schema_version"] = args.pop("schemaVersion")
    args["expected_revision"] = summary["catalogRevision"]
    response = op("toolStep", **_request(op, view, plans.PREPARE, **args))
    _finish(op, response, "请核对来源和计划。")
    (_, body), = present(service, LOG_OWNER)
    decision = post(service, LOG_OWNER, body, decision="confirm")
    assert decision["state"] == "completed"
    info = decision["result"]["result"]
    assert info["sourceComplete"] == (variant != "partial")
    assert not info["cardPrepared"] and not info["submitted"]
    assert ("自动记录" in info["message"]) == (variant == "automatic")
    assert ("未查全" in info["message"]) == (variant == "partial")
    with service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM field_submissions").fetchone()
    assert_no_write(service)


@pytest.mark.parametrize("log_card,reads", [("month", 2), ("cross_month", 2), ("v1", 1)], indirect=["log_card"])
def test_monthly_summary_targets_one_day_and_refreshes_frozen_window(log_card, reads, shared, monkeypatch):
    service = shared.service
    task, _, sid = current(service, log_card)
    assert shared.read_calls == reads and task["log_date"] == "2026-07-31"
    fields = service.field_submissions.get(sid)["form_schema"]["fields"]
    values = {f["name"]: f.get("value") for f in fields}
    assert values["log_date"] == "2026-07-31" and float(values["hours"]) == 3
    assert values["content"].count("人工修复系统通知") == reads
    assert values["project"] == "项目甲"
    body = _refresh(shared, monkeypatch, hours=2.5)
    assert post(service, LOG_OWNER, body, decision="confirm")["state"] == "completed"
    assert shared.read_calls == reads * 2
    assert_no_write(service)


def _refresh(shared, monkeypatch, *, hours=None, limits=None):
    op, view = _open(shared, monkeypatch, "请核对原卡候选", limits=limits)
    key = operations.INTERACTION
    if key not in [t["name"] for t in view["toolSession"]["tools"]]:
        view, _ = _step(op, view, "describe", {"keys": [key]})
    view, listing = _step(op, view, key, {})
    task, = listing["items"]
    assert task["kind"] == "fill" and task["logDate"] and task["originTicket"] == 1
    args = dict(action="refreshLog", taskRef=task["taskRef"])
    if hours is not None:
        args["hours"] = hours
    request = _request(op, view, key, **args)
    view = op("toolStep", **request)
    assert op("toolStep", **request) == view
    result = json.loads(view["toolSession"]["groups"][-1]["results"][0]["content"])
    if limits:
        assert result["status"] == "invalid_arguments"
        if not limits.get("noSend"):
            assert not result["executed"]
        with shared.service.tasks._connect() as db:
            assert not db.execute("SELECT 1 FROM conversation_actions WHERE turn=?", (view["turnId"],)).fetchone()
        return
    assert result["status"] == "confirmation_required" and not result["executed"]
    _finish(op, view, "待本人确认，尚未修改。")
    (item, body), = present(shared.service, LOG_OWNER)
    assert task["taskRef"] not in item["summary"] and task["logDate"] in item["summary"]
    if hours is not None:
        assert f"hours：{hours}" in item["summary"] or f"工时：{hours}" in item["summary"]
    return body


@pytest.mark.parametrize("log_card", ["standard", "custom"], indirect=True)
@pytest.mark.parametrize("restore", [False, True])
def test_refresh_log_replaces_only_original_card(log_card, shared, monkeypatch, restore):
    from agentbridge.workspace.stores import WorkspaceConflictError
    service = shared.service
    if restore:
        expire(service, log_card)
    original, _, previous = current(service, log_card)
    before = service.task_plans.get_for_task(parent_task_id=log_card, user_subject=LOG_OWNER)
    body = _refresh(shared, monkeypatch, hours=None if restore else 2.5)
    assert shared.read_calls == 2 and current(service, log_card)[2] == previous
    result = post(service, LOG_OWNER, body, decision="confirm")
    assert result["state"] == "completed" and result["result"]["result"] == dict(updated=True, submitted=False)
    with pytest.raises(WorkspaceConflictError):
        post(service, LOG_OWNER, body, decision="confirm")
    task, _, fresh = current(service, log_card)
    assert previous != fresh and task["code"] == original["code"] and shared.read_calls == 4
    fields = service.field_submissions.get(fresh)["form_schema"]["fields"]
    assert float(next(f["value"] for f in fields if f["name"] == "hours")) == (1 if restore else 2.5)
    plan = service.task_plans.get_for_task(parent_task_id=log_card, user_subject=LOG_OWNER)
    for name in ("plan_id", "plan_hash", "coordinator_lease_version", "authority_snapshot"):
        assert plan[name] == before[name]
    with service.tasks._connect() as db:
        assert db.execute("SELECT interaction_id FROM conversation_actions WHERE kind='card'").fetchone()[0] == task["current_interaction_id"]
        for table in ("conversation_task_views", "conversation_task_turns"):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchone()
    assert_no_write(service)


@pytest.mark.parametrize("limit", ["previewOnly", "noFetch", "noSend"])
def test_refresh_log_limited_turn_keeps_status_only(log_card, shared, monkeypatch, limit):
    _refresh(shared, monkeypatch, hours=2.5, limits={limit: True})
    assert shared.read_calls == 2
    assert_no_write(shared.service)


def test_interaction_actions_follow_original_route_and_grants(shared, monkeypatch):
    def fields(**overrides):
        route = dict(operations=True, autonomy=True, trustedCards=True, oa=True, taihua=True)
        specs = operations.definitions(shared.service, LOG_OWNER, shared.origin["token_id"], dict(route, **overrides))
        return next(t["parameters"]["properties"] for t in specs if t["name"] == operations.INTERACTION)

    assert set(fields()["action"]["enum"]) == {"adoptOpinion", "refreshLog"}
    assert fields(taihua=False)["action"]["enum"] == ["adoptOpinion"]
    assert set(fields(oa=False)) == {"taskRef", "offset"}
    monkeypatch.setattr(shared.service.user_grants, "get", lambda _: dict(permissions=[]))
    assert set(fields()) == {"taskRef", "offset"}


@pytest.mark.parametrize("fault", ["edited", "lease", "same_day", "expiring", "rejected"])
def test_refresh_log_rechecks_target_before_any_read(log_card, shared, monkeypatch, fault):
    from agentbridge.core.business_drafts import BusinessDraftService
    from agentbridge.workspace.stores import WorkspaceConflictError

    service = shared.service
    original, _, sid = current(service, log_card)
    if fault == "edited":
        (_, card), = present(service, LOG_OWNER)
        presentation = post(service, LOG_OWNER, card, action="openCard")["url"].rsplit("/", 1)[-1]
    body = _refresh(shared, monkeypatch, hours=2.5)
    if fault == "edited":
        drafts = BusinessDraftService(service)
        page = drafts.open(sid, presentation_id=presentation)
        drafts.save(sid, csrf_cookie=page["csrfToken"], csrf_token=page["csrfToken"], expected_revision=1,
                    values={**page["state"]["values"], "content": "本人已在卡片修改"}, presentation_id=presentation)
    elif fault == "lease":
        with store_transaction(service.tasks) as db:
            db.execute("UPDATE agent_task_coordinator_leases SET version=version+1 WHERE task_id=?", (log_card,))
    elif fault == "same_day":
        with store_transaction(service.tasks) as db:
            db.execute("UPDATE agent_tasks SET status='active',summary_json=? WHERE task_id=?",
                       (json.dumps(dict(dailyWorkDate=original["log_date"])), shared.task_id))
    elif fault == "expiring":
        expire(service, log_card)
    if fault == "rejected":
        assert post(service, LOG_OWNER, body, decision="reject")["state"] == "rejected"
    else:
        with pytest.raises(WorkspaceConflictError):
            post(service, LOG_OWNER, body, decision="confirm")
    with service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM conversation_effects").fetchone()[0] == 1  # Original T107 only.
    assert shared.read_calls == 2 and current(service, log_card)[2] == sid
    assert_no_write(service)


@pytest.mark.parametrize("params", [
    {"hours": 1}, {"action": "refreshLog", "hours": True}, {"action": "refreshLog", "hours": 1.2},
    {"action": "refreshLog", "opinion": "候选"}, {"action": "adoptOpinion", "hours": 1},
    {"action": "refreshLog", "mode": "commit"}, {"action": "adoptOpinion", "opinion": "  "},
])
def test_invalid_card_update_arguments(params):
    with pytest.raises(ValueError):
        operations.validate(operations.INTERACTION, dict(taskRef=uuid4().hex, **params))
