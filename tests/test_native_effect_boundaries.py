"""Host-chosen candidates, checked user authority and local durable effects. No external IO."""
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import patch

import pytest

from agentbridge.core import conversation_tool_authoring as author, conversation_tool_catalog as catalog
from agentbridge.core import conversation_tool_plans as plans, conversation_tool_proposal as proposal
from agentbridge.core import conversation_tool_targets as targets, conversation_tool_watches as watches
from agentbridge.core.business_skills import skill_catalog
from agentbridge.core.business_watch_notifications import validate_watch_delivery
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.web_items import present, post
from tests.support.native_actions import confirm, decide
from tests.support.native_tool_scenarios import OWNER
from tests.test_native_authoring import client as editor, PROPOSAL
from tests.test_native_cross_endpoint import _step
from tests.test_native_form_proposals import lab, shared_oa, start, open_proposals, ephemeral_key, _request
from tests.test_native_plans import client as planner, _args
from tests.test_native_watches import lab as watcher, snapshot, CONSENT, TITLE


@pytest.mark.parametrize("cap,prompt,args,issues", [
    (proposal.TRIP, "请准备出差申请草稿，从上海去北京", dict(origin="北京", destination="上海"),
     {"origin": "conflict", "destination": "conflict"}),
    (proposal.TRIP, "请准备出差申请草稿，目的地是北京，出发地为上海", dict(origin="上海"),
     {"destination": "missing"}),
    (proposal.LEAVE, "准备请假申请草稿，请事假，原来请过调休", dict(leave_type="调休"),
     {"leave_type": "conflict"}),
    (proposal.prepare.LOG, "新建泰华昨天的工作日志，项目为运维，内容是巡检，工时7.5小时",
     dict(project="巡检", content="运维"), {"hours": "missing", "project": "conflict", "content": "conflict"}),
    (proposal.PUNCH, "准备补签申请草稿，地点是北京，说明是外勤", dict(location="外勤", explanation="北京"),
     {"location": "conflict", "explanation": "conflict"}),
])
def test_role_wording_no_longer_gates_local_form_drafts(lab, open_proposals, cap, prompt, args, issues):
    op, view = open_proposals(prompt)
    key = proposal.prepare.KEYS[cap]
    if cap == proposal.prepare.LOG:
        args["log_date"] = "2026-10-21"
    view, candidate = _step(op, view, key, dict(mode="preview", **args))
    assert candidate["verified"] and candidate["fieldsToCheck"] == {}
    assert not candidate["created"] and not candidate["submitted"] and candidate["fields"] == sorted(args)
    if cap in proposal.PAGE_FORMS:
        result = op("toolStep", **_request(op, view, key, mode="prepare", **args))
        answer = json.loads(result["toolSession"]["groups"][-1]["results"][0]["content"])
        assert answer["status"] == "confirmation_required" and not answer["executed"]
    with lab.service.tasks._connect() as db:
        for table in ("conversation_business_tasks", "operations"):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchone()


def test_all_page_forms_need_first_touch_authority():
    assert proposal.PAGE_FORMS == {proposal.TRIP, proposal.TRIP_SUBMIT,
                                   proposal.LEAVE, proposal.LEAVE_SUBMIT, proposal.PUNCH}


def test_literal_field_values_never_supply_instructions_or_authority():
    fields = dict(start_time="2026-10-21 10:00", end_time="2026-10-21 11:00", subject="准备请假申请草稿")
    form = proposal._form(proposal.prepare.MEETING, {}, fields)
    assert dict(form.ordinary) == {"subject": "准备请假申请草稿"}
    assert form.capability == proposal.prepare.MEETING
    for extra in (dict(submitted=True), dict(confirmed=True), dict(actionId="fake")):
        with pytest.raises(ValueError):
            proposal.validate(proposal.prepare.KEYS[proposal.prepare.MEETING], dict(mode="prepare", **fields, **extra))


def test_disambiguation_uses_verified_references_not_title_or_date():
    refs = {r: dict(title="合成申请", date=d, affair_id="id-"+r, collection="sent", kind="rowRef")
            for r, d in [("a", "2026-10-01"), ("b", "2026-10-02")]}
    state = dict(index=dict(oa_workflow_sent_list={}, oa_workflow_revoke_prepare={}), private=dict(oa=refs))
    answer = "1. 合成申请，2026-10-02\n2. 合成申请，2026-10-01"
    for bad in (answer.replace("2026-10-01", ""), answer.replace("2026-10-02", "2026-10-01")):
        assert targets._shown(state, bad) == {}
    assert targets._shown(state, answer) == {}
    state["private"]["displayReceipt"] = dict(key="oa_workflow_sent_list", answer=catalog.digest(answer), rowRefs=["b", "a"])
    assert targets._shown(state, answer + "补充") == {}
    state["private"]["proposalRows"] = targets._shown(state, answer)
    assert targets.target(state, "b", "rowRef") == "id-b"
    assert targets.target(state, "a", "rowRef") == "id-a"
    assert state["private"]["proposalRows"]["b"]["position"] == 1
    assert state["private"]["proposalRows"]["a"]["position"] == 2
    with pytest.raises(ValueError):
        targets.target(state, "a", "applicationRef")


def _windows(planner, monkeypatch, period):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(planner.rule, autonomy=True)]))
    args = _args(planner, period=period)
    args.pop("constraints")
    args["windows"] = [dict(temporal=dict(kind=s)) for s in ("previous_day", "current_day")]
    report, = planner.call((plans.PREVIEW, args))
    assert not planner.rows("SELECT * FROM task_plans")
    return dict(args, previewRef=report["result"]["previewRef"])


def test_multi_window_bound_preview_persists_and_recovers_without_replay(planner, monkeypatch):
    c = planner
    args = _windows(c, monkeypatch, "分别昨天和今天")
    runtime = c.service.task_plan_runtime
    with patch.object(runtime, "start", side_effect=lambda plan_id, *, user_subject:
                      c.service.get_task_plan(plan_id=plan_id, user_subject=user_subject)):
        c.check()
        batch = c.batch((plans.PREPARE, args))
        c.reply = c.op("toolStep", **batch)
        assert c.reply == c.op("toolStep", **batch)
        assert not c.rows("SELECT * FROM task_plans")
        results = decide(c)["result"]["result"]
    ids = [p["planId"] for p in results["plans"]]
    assert len(set(ids)) == 2 and all(p["state"] == "validated" for p in results["plans"])
    assert len(c.rows("SELECT * FROM task_plans")) == 2
    assert runtime.recover()["completed"] == 2
    assert runtime.recover()["advanced"] == 0
    for pid in ids:
        c.open("查看任务计划 " + pid)
        checked, = c.call((plans.GET, {"plan_id": pid}))
        c.finish("已核对状态。")
        plan = checked["result"]["plan"]
        assert plan["state"] == "succeeded" and all(s["effect"] == "read" for s in plan["steps"])
    assert not c.rows("SELECT * FROM operations WHERE capability_name LIKE '%.prepare'")


@pytest.mark.parametrize("change", ["different", "forged", "implicit", "other_day"])
def test_not_one_window_starts_on_scope_drift(planner, monkeypatch, change):
    period = {"implicit": "昨天和今天", "other_day": "分别昨天和前天"}.get(change, "分别昨天和今天")
    args = _windows(planner, monkeypatch, period)
    if change == "different":
        args["goal"] += "调整"
    elif change == "forged":
        args["previewRef"] = "a" * 64
    planner.check()
    planner.reply = planner.op("toolStep", **planner.batch((plans.PREPARE, args)))
    if planner.reply.get("mode") == "continue":
        output = json.loads(planner.reply["toolSession"]["groups"][-1]["results"][0]["content"])
        if output["status"] == "confirmation_required":
            assert decide(planner, decision="reject")["state"] == "rejected"
        else:
            assert change in ("different", "forged") and output["status"] != "succeeded"
    else:
        assert change in ("different", "forged") and not planner.reply.get("allowed")
    assert not planner.rows("SELECT * FROM task_plans")


@pytest.mark.parametrize("request_text", ["查看2026-08-30 OA 已办任务计划的运行记录",
    "2026-08-30 OA 已办任务计划执行预览", "请执行预览任务计划，汇总2026-08-30的 OA 已办",
    "请查询运行记录，汇总2026-08-30的 OA 已办", "请启动任务计划预览，汇总2026-08-30的 OA 已办"])
def test_read_only_wording_never_launches_a_plan(planner, monkeypatch, request_text):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(planner.rule, autonomy=True)]))
    with patch.object(planner, "open", side_effect=lambda _prompt, original=planner.open: original(request_text)):
        args = _args(planner)
    planner.check()
    planner.reply = planner.op("toolStep", **planner.batch((plans.PREPARE, args)))
    assert planner.reply["mode"] == "continue"
    output = json.loads(planner.reply["toolSession"]["groups"][-1]["results"][0]["content"])
    assert output["status"] == "confirmation_required"
    assert decide(planner, decision="reject")["state"] == "rejected"
    assert not planner.rows("SELECT * FROM task_plans") and not planner.rows("SELECT * FROM operations")


@pytest.mark.parametrize("message", ["请启动2026-08-30的OA已办任务计划",
    "2026-08-30的OA已办，请执行任务计划", "请运行OA已办任务计划，汇总2026-08-30的记录"])
def test_direct_plan_command_binds_date_in_any_position(planner, monkeypatch, message):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(planner.rule, autonomy=True)]))
    with patch.object(planner, "open", side_effect=lambda _prompt, original=planner.open: original(message)):
        args = _args(planner)
    report = confirm(planner, (plans.PREPARE, args))
    assert report["result"]["plan"]["state"] == "succeeded"
    assert len(planner.rows("SELECT * FROM task_plans")) == 1


def _select(lab, tmp_path, monkeypatch):
    from agentbridge.core.mcp_identities import McpIdentityTokenStore
    from agentbridge.workspace.telegram_pilot_links import TelegramPilotLinks
    from tests.test_pi_workspace import private_json
    lab.route.update(autonomy=True)
    service = lab.service
    with service.tasks._connect() as db:
        account, = db.execute("SELECT account_id FROM workspace_accounts WHERE user_subject=?", (OWNER,)).fetchone()
    endpoint, _ = service.tasks.ensure_endpoint(user_subject=OWNER, token_id=lab.credential,
        agent_host="openclaw", endpoint_key="telegram:default:503", client_type="telegram", external_subject="503",
        conversation_ref="agent:main:telegram:direct:503", account_id="default", capabilities=["direct_status"],
        route={"channel": "telegram", "to": "503", "accountId": "default"})
    hosts = service.workspace.hosts
    hosts.save_instance("nano-office", host_type="nanobot", display_name="NanoBot test",
        route_ref="nano-route", adapter_version="0.3.3", state="enabled", subjects=[OWNER],
        expected_revision=0, actor="test", reason="watch route")
    token = McpIdentityTokenStore(service.db_path).issue(user_subject=OWNER, expected_principal_ref=OWNER,
        label="workspace-nanobot:nano-office:nano-a", ttl_seconds=600)["token_id"]
    web, _ = service.tasks.ensure_endpoint(user_subject=OWNER, token_id=token, agent_host="nanobot",
        endpoint_key="workspace:nano-office:test-a", client_type="web", external_subject=account,
        account_id=account, conversation_ref="workspace-nano-conversation-a")
    hosts.bind(account, "nano-office", endpoint_id=web["endpoint_id"], credential_ref="nano-a")
    path = tmp_path / "watch-routes.json"
    private_json(path, {"routes": {"nano-route": {"instanceId": "nano-office", "adapterVersion": "0.3.3",
        "subjects": {OWNER: "nano-a"}, "telegram": {"botId": "8001", "username": "synthetic_nano_bot"}}}})
    monkeypatch.setenv("AGENTBRIDGE_NANOBOT_ROUTES_FILE", str(path))
    links = TelegramPilotLinks(service)
    # The fixture's existing OpenClaw Telegram peer is the owner's
    # authenticated sender on both host instances.
    nano = links.ensure_endpoint(OWNER, token, "nano-office", "8001", "503")
    selected = {"openclaw": endpoint["endpoint_id"], "nanobot": nano["endpointId"]}
    lab.follow(f"每小时检查一次，关注《{TITLE}》7天，仅在OpenClaw和NanoBot私聊提醒" + CONSENT)
    items = lab.call(watches.LIST)["result"]["endpoints"]
    prefs = dict(interval_seconds=3600, expires_in_days=7,
                 endpointRefs=[e["endpointRef"] for e in items if e["host"] in selected])
    assert len(prefs["endpointRefs"]) == 2
    return selected, prefs


def test_watch_host_choices_rechecked_at_delivery_and_resume(watcher, tmp_path, monkeypatch):
    lab = watcher
    selected, prefs = _select(lab, tmp_path, monkeypatch)
    first = lab.call(watches.CREATE, rowRef=lab.ref, preview=prefs)["result"]["preview"]
    assert not first["changed"] and not first["markReadConsent"] and not first["sent"]
    for wrong in (dict(interval_seconds=900), dict(endpointRefs=prefs["endpointRefs"][:1])):
        rejected = lab.call(watches.CREATE, rowRef=lab.ref, proposal={**prefs, **wrong})
        assert rejected["status"] == "confirmation_required"
    lab.observe.assert_not_called()
    result = lab.authorized(watches.CREATE, rowRef=lab.ref, proposal=prefs)
    assert result["result"]["watch"]["pushCount"] == 2
    watch, = lab.watches.list(OWNER)["items"]
    assert set(watch["endpoint_ids"]) == set(selected.values())
    initial = datetime.now(timezone.utc)
    lab.watches.store.clock = lambda: initial + timedelta(minutes=61)
    lab.observe.side_effect = lambda *a, **kw: snapshot(name="合成复核")
    assert lab.watches.run_due_checks()["changed"] == 1
    outbox = lab.service.tasks.list_outbox(user_subject=OWNER, limit=100)
    assert {d["endpoint_id"] for d in outbox} == set(selected.values()) and len(outbox) == 2
    assert not lab.service.tasks.list_outbox(user_subject="other", limit=100)
    assert all(validate_watch_delivery(lab.service, d) for d in outbox)
    grant_permissions(lab.service.user_grants, OWNER, set(PERMISSIONS) - {"oa.workflow.watch"})
    assert not any(validate_watch_delivery(lab.service, d) for d in outbox)
    lab.watches.store.clock = lambda: initial + timedelta(minutes=122)
    assert lab.watches.run_due_checks()["paused"] == 1
    grant_permissions(lab.service.user_grants, OWNER, PERMISSIONS)
    lab.follow("查看我的关注")
    current, = lab.call(watches.LIST)["result"]["items"]
    assert current["state"] == "paused"
    args = dict(watchRef=current["watchRef"], expected_version=current["version"], action="resume")
    lab.follow(f"恢复关注《{TITLE}》")
    assert lab.call(watches.UPDATE, **args)["status"] == "confirmation_required"
    lab.follow(f"恢复关注《{TITLE}》" + CONSENT)
    assert lab.authorized(watches.UPDATE, **args)["result"]["watch"]["state"] == "active"
    watch, = lab.watches.list(OWNER)["items"]
    assert set(watch["endpoint_ids"]) == set(selected.values())


def test_watch_proposal_cannot_replay_across_turn_or_confer_consent(watcher, tmp_path, monkeypatch):
    lab = watcher
    _, prefs = _select(lab, tmp_path, monkeypatch)
    lab.row["prompt"] = lab.row["prompt"].removesuffix(CONSENT)
    assert lab.call(watches.CREATE, rowRef=lab.ref, proposal=prefs)["status"] == "confirmation_required"
    lab.follow(lab.row["prompt"] + CONSENT)
    with pytest.raises(ValueError):
        lab.authorized(watches.CREATE, rowRef=lab.ref, proposal=prefs)
    lab.observe.assert_not_called()


def test_recipient_rebind_invalidates_turn_choice(watcher, tmp_path, monkeypatch):
    from agentbridge.core.mcp_identities import McpIdentityTokenStore
    lab = watcher
    selected, prefs = _select(lab, tmp_path, monkeypatch)
    replacement = McpIdentityTokenStore(lab.service.db_path).issue(
        user_subject=OWNER, expected_principal_ref=OWNER, ttl_seconds=600)
    with lab.service.tasks._connect() as db:
        db.execute("UPDATE client_endpoints SET token_id=? WHERE endpoint_id=?",
                   (replacement["token_id"], selected["openclaw"]))
    assert lab.authorized(watches.CREATE, rowRef=lab.ref, proposal=prefs)["status"] == "stale"
    assert not lab.watches.list(OWNER)["items"]
    lab.observe.assert_not_called()


def test_multiturn_revision_trial_report_then_separate_synthetic_admin_decision(editor, monkeypatch):
    c = editor
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(c.rule, autonomy=True)]))
    drafts = c.service.skill_authoring

    def complete(owner, recorded, system, prompt):
        assert owner == OWNER and recorded["telegram_origin"]["channel"] == "workspace"
        return dict(text="合成汇总", execution="tool_free_completion")

    monkeypatch.setattr(drafts.workbench, "_bound_completion", complete)
    c.open("请新建助手草稿“汇总演练”")
    first = confirm(c, (author.SAVE, dict(proposal=PROPOSAL)))
    target = dict(draft_id=first["result"]["draft_id"])
    sid = first["result"]["skill_id"]
    c.open("请修改助手草稿“汇总演练”")
    c.call((author.GET, target))
    revised = confirm(c, (author.SAVE, dict(**target, expected_revision=1,
                                proposal=dict(PROPOSAL, instructions="仅输出核对过的合成汇总。"))))
    assert revised["result"]["revision"] == 2
    c.open("请试用和评测助手草稿“汇总演练”第二版")
    args = dict(**target, expected_revision=2)
    case = dict(profile="use", prompt="合成数据")
    pending, = c.call((author.EVALUATE, dict(**args, cases=[dict(**case, contains=["合成汇总"])])))
    trial, = c.call((author.SAMPLE, dict(**args, **case)))
    assert pending["status"] == trial["status"] == "confirmation_required"
    c.finish("评测与试用均需本人确认。")
    (_, first), (_, second) = present(c.service, OWNER)
    queued = post(c.service, OWNER, first, decision="confirm")["result"]
    sampled = post(c.service, OWNER, second, decision="confirm")["result"]
    assert sampled["result"]["output"] == "合成汇总"
    assert drafts.workbench.run_once(None, bound_completion=complete)
    c.open("请送审助手草稿“汇总演练”")
    inspected, = c.call((author.INSPECT, target))
    report = inspected["result"]
    assert report["evaluation"]["passed"] and report["expected_report_job_id"] == queued["result"]["job_id"]
    reviewed = confirm(c, (author.SUBMIT, dict(**args, reason="合成复核", expected_report_job_id=report["expected_report_job_id"])))
    request = reviewed["result"]
    assert not request["published"]
    assert sid not in {item["id"] for item in skill_catalog(c.service, OWNER)["items"]}
    drafts.decide(actor={"username": "reviewer", "role": "admin"}, request_id=request["request_id"],
                  decision="approve", reason="已复核", reviewed_tests=True, manual_quality_reason="合成输入与结果核对通过")
    assert sid in {item["id"] for item in skill_catalog(c.service, OWNER)["items"]}
    assert sid not in {item["id"] for item in skill_catalog(c.service, "other")["items"]}
    assert not c.rows("SELECT * FROM operations")


@pytest.mark.parametrize("prompt", ["请先试用助手草稿“汇总演练”再评测", "请试用助手草稿“汇总演练”然后评测"])
def test_even_ordered_trial_requires_independent_authorization(editor, prompt, monkeypatch):
    from tests.test_native_authoring import seed
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(editor.rule, autonomy=True)]))
    target = seed(editor)
    monkeypatch.setattr(editor.service.skill_authoring.workbench, "_bound_completion",
                        lambda *_: pytest.fail("rejected evaluation must never execute"))
    editor.open(prompt)
    args = dict(**target, cases=[dict(profile="use", prompt="合成数据", contains=["合成汇总"])])
    pending, = editor.call((author.EVALUATE, args))
    assert pending["status"] == "confirmation_required"
    assert decide(editor, decision="reject")["state"] == "rejected"
    assert not editor.rows("SELECT * FROM skill_jobs")


def test_window_failure_preserves_first_plan_and_never_replays(planner, monkeypatch):
    from agentbridge.workspace.stores import WorkspaceConflictError

    args = _windows(planner, monkeypatch, "两个不同时段")
    result, = planner.call((plans.PREPARE, args))
    assert result["status"] == "confirmation_required"
    planner.finish("请核对时间窗。")
    (item, body), = present(planner.service, OWNER)
    assert "窗口：" in item["summary"] and item["summary"].count("日期口径") == 2
    assert len(set(part for part in item["summary"].split("、") if "start：" in part)) == 2
    assert not planner.rows("SELECT 1 FROM task_plans")
    start, attempts = plans._start, []

    def interrupt(*a):
        attempts.append(a[-1])
        if len(attempts) == 2:
            raise TimeoutError
        return start(*a)

    with patch.object(plans, "_start", side_effect=interrupt):
        accepted = post(planner.service, OWNER, body, decision="confirm")
        assert accepted["state"] == "unknown"
        partial = accepted["result"]["result"]
        assert partial["unknownWindow"] == 1 and len(partial["plans"]) == 1
        with pytest.raises(WorkspaceConflictError):
            post(planner.service, OWNER, body, decision="confirm")
    assert len(attempts) == 2
    pid = partial["plans"][0]["planId"]
    planner.open("核对已有的计划进度")
    result, = planner.call((plans.GET, {"plan_id": pid}))
    assert result["result"]["plan"]["planId"] == pid
    assert len(planner.rows("SELECT 1 FROM task_plans")) == 1


def test_watch_model_changes_rules_and_recipients_then_stops(watcher, tmp_path, monkeypatch):
    lab = watcher
    _, proposal = _select(lab, tmp_path, monkeypatch)
    create = dict(rowRef=lab.ref, proposal=proposal)
    assert set(watches.summary(lab.state, create)["proposal"]["telegram"]) == {"openclaw", "nanobot"}
    first = lab.authorized(watches.CREATE, **create)["result"]["watch"]
    options = dict(interval_seconds=2700, event_types=["handlers"], expires_in_days=12, endpointRefs=[])
    update = dict(watchRef=first["watchRef"], expected_version=first["version"], action="configure", proposal=options)
    snapshot = watches.summary(lab.state, update)["proposal"]
    assert snapshot["telegram"] == [] and snapshot["event_types"] == ["handlers"]
    assert lab.call(watches.UPDATE, **update)["status"] == "confirmation_required"
    current = lab.authorized(watches.UPDATE, **update)["result"]["watch"]
    assert current["pushCount"] == 0 and current["interval_seconds"] == 2700
    assert current["event_types"] == ["handlers"]
    stop = dict(action="stop", watchRef=current["watchRef"], expected_version=current["version"])
    with pytest.raises(ValueError):
        lab.call(watches.UPDATE, **stop, proposal=options)
    assert lab.authorized(watches.UPDATE, **stop)["result"]["watch"]["state"] == "stopped"


@pytest.mark.parametrize("count", [10, 12])
def test_every_frozen_window_survives_direct_confirmation_and_execution(planner, monkeypatch, count):
    from tests.support.native_display import direct

    c = planner
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(c.rule, autonomy=True)]))
    args = _args(c, period="按天分别处理")
    args.pop("constraints")
    days = [f"2026-09-{n:02d}" for n in range(1, count + 1)]
    args["windows"] = [dict(temporal=dict(kind="absolute_range", start=d, end=d)) for d in days]
    result, = c.call((plans.PREVIEW, args))
    if "result" in result:
        preview = result["result"]
    else:
        page, = c.call(("read_result", dict(resultRef=result["resultRef"], fields=["previewRef"])))
        preview = json.loads(page["text"])
    args = dict(args, previewRef=preview["previewRef"])
    direct(c, c.op, c.reply, plans.PREPARE, args, False, display="card")
    (item, body), = present(c.service, OWNER)
    assert f"窗口：共 {count} 项" in item["overview"]
    assert item["summary"].count("日期口径") == count and " 等" not in item["summary"]
    assert all(day in item["summary"] for day in days)
    assert not c.rows("SELECT * FROM task_plans")
    with patch.object(c.service.task_plan_runtime, "start", side_effect=lambda plan_id, *, user_subject:
                      c.service.get_task_plan(plan_id=plan_id, user_subject=user_subject)):
        response = post(c.service, OWNER, body, decision="confirm")
    assert len(response["result"]["result"]["plans"]) == count
    assert len(c.rows("SELECT * FROM task_plans")) == count


def test_nested_scope_does_not_collapse_last_member_or_namesakes():
    from agentbridge.core.conversation_actions import _format_summary
    formatted = _format_summary([], dict(组=[{"人": [dict(name="同名", 编号=f"合成-{i}") for i in range(12)]}]))
    assert formatted.count("同名") == 12 and "〔12〕" in formatted and "合成-11" in formatted


def test_generated_draft_effect_is_visible_before_decision(editor, monkeypatch):
    from tests.test_native_evaluations import MATERIAL, GENERATE
    monkeypatch.setattr(editor.service.skill_authoring.workbench, "_bound_completion", lambda *_: None)
    editor.open(GENERATE)
    editor.call((author.evaluations.GENERATE, dict(material=MATERIAL)))
    editor.finish("请核对。")
    (item, body), = present(editor.service, OWNER)
    assert "自动新建私有草稿" in item["title"]
    assert post(editor.service, OWNER, body, decision="reject")["state"] == "rejected"
    assert not editor.rows("SELECT * FROM skill_jobs")


def test_old_generation_offer_without_draft_disclosure_requires_fresh_review(editor, monkeypatch):
    from agentbridge.core import conversation_actions as actions
    from agentbridge.workspace.stores import WorkspaceConflictError
    from tests.test_native_evaluations import MATERIAL, GENERATE
    monkeypatch.setattr(editor.service.skill_authoring.workbench, "_bound_completion", lambda *_: None)
    editor.open(GENERATE)
    with monkeypatch.context() as legacy:
        legacy.setattr(actions, "_risk", lambda *_: "提交生成任务")
        legacy.setattr(actions, "_confirmation_hash", lambda p: catalog.digest([p["key"], p["args"]]))
        editor.call((author.evaluations.GENERATE, dict(material=MATERIAL)))
        editor.finish("请核对。")
    (item, body), = present(editor.service, OWNER)
    assert "自动新建私有草稿" not in item["title"]
    with pytest.raises(WorkspaceConflictError):
        post(editor.service, OWNER, body, decision="confirm")
    assert not editor.rows("SELECT * FROM skill_jobs")
