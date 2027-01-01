"""Durable central plans driven by synthetic OA fixtures, without business writes."""
from copy import deepcopy
import json
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_plans as plans
from agentbridge.core.conversation_worklog import proposal_for
from tests.support.native_tool_scenarios import OWNER, grant_permissions, workspace
from tests.support.native_actions import confirm, decide
from tests.support.skill_host_acceptance import SyntheticWorker
from tests.support.skill_three_host_scenarios import DAY, DONE
from tests.test_native_tool_protocol import Host


@pytest.fixture
def client(tmp_path, monkeypatch):
    with workspace(tmp_path) as lab:
        c = Host(lab, monkeypatch)
        # The synthetic adapter still runs inside the OA session worker.
        monkeypatch.setitem(c.service._worker_factories_by_system, "oa",
                            lambda session, adapter: SyntheticWorker(session))
        session = c.service.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref=OWNER)
        c.service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
        c.service.session_states.save(session["session_id"], {"cookies": []})
        c.rule.update(oa=True, plans=True, planManage=True)
        monkeypatch.setenv(catalog.ROUTES, json.dumps([c.rule]))
        yield c


def _open(c, prompt):
    c.open(prompt)
    if plans.CATALOG not in [t["name"] for t in c.reply["toolSession"]["tools"]]:
        c.call(("describe", {"keys": list(plans.KEYS)}))


def _args(c, *, legacy=False, history=False, consent=True, period=DAY, temporal=None, basis=""):
    prompt = "请启动任务计划，" + basis + "汇总 " + period + " 的 OA 已办"
    if history:
        prompt += "历史报告" + ("，我同意本次查询将事项标为已读" if consent else "")
    _open(c, prompt)
    summary, = c.call((plans.CATALOG, {}))
    if "text" in summary:
        summary = json.loads(summary["text"])
    result = summary["result"]
    assert {entry["name"] for entry in result["entries"]} == {
        "oa.workflow.done.list", "oa.workflow.sent.list", "oa.workflow.history.query", "merge_work_items.v1",
        "work_items_to_log_draft.v1", "work_items_to_log_draft.v2", "oa_history_report.v1"}
    revision = result["catalogRevision"]
    proposal = proposal_for(dict(profile="preview", collections=["done"], log_date=DAY))
    if temporal is not None:
        proposal["constraints"]["temporal"] = temporal
    if legacy:
        proposal.pop("constraints")
        proposal.update(schemaVersion=plans._V1, steps=[
            dict(kind="capability", stepKey="done", capabilityName="oa.workflow.done.list",
                 arguments={"start_date": DAY, "end_date": DAY}),
            dict(kind="transform", stepKey="draft", transformName="work_items_to_log_draft.v1", dependsOn=["done"],
                 bindings={"items": dict(step="done", pointer="/items")})])
    if history:
        proposal["steps"] = [
            dict(kind="capability", stepKey="query", capabilityName=plans._HISTORY,
                 arguments={"collection": "done", "temporal": proposal["constraints"]["temporal"]}),
            dict(kind="transform", stepKey="report", transformName="oa_history_report.v1", dependsOn=["query"],
                 bindings={"report": dict(mode="single", step="query", pointer="")})]
    for step in proposal["steps"]:
        name = step.get("capabilityName") or step["transformName"]
        args = dict(view="detail", kind=step["kind"], name=name, expected_revision=revision)
        sections = ["all"] if step["kind"] == "capability" else ["input", "output", "planning"]
        c.call(*[(plans.CATALOG, dict(args, section=section)) for section in sections])
    proposal["expected_revision"] = revision
    proposal["schema_version"] = proposal.pop("schemaVersion")
    return proposal


def test_approved_plan_executes_real_transform_and_replay_never_restarts(client):
    args = _args(client)
    client.check()
    batch = client.batch((plans.PREPARE, args))
    client.reply = client.op("toolStep", **batch)
    assert client.reply["mode"] == "continue"
    assert client.op("toolStep", **batch) == client.reply
    result = json.loads(client.reply["toolSession"]["groups"][-1]["results"][0]["content"])
    assert result["status"] == "confirmation_required" and not client.rows("SELECT * FROM task_plans")
    result = decide(client)["result"]
    plan = result["result"]["plan"]
    assert plan["state"] == "succeeded" and plan["effectOutcome"] == "preview_ready"
    assert [step["state"] for step in plan["steps"]] == ["succeeded"] * 3
    assert DONE not in json.dumps(plan, ensure_ascii=False) and "resultProjection" not in plan
    _open(client, "查看我的任务计划 " + plan["planId"])
    same, = client.call((plans.GET, {"plan_id": plan["planId"]}))
    assert same == result
    assert len(client.rows("SELECT * FROM task_plans")) == 1
    assert not client.rows("SELECT * FROM operations WHERE capability_name LIKE '%.prepare'")
    client.finish("任务计划已生成只读预览。")


def test_catalog_hides_ungranted_sources_and_management(client, monkeypatch):
    grant_permissions(client.service.user_grants, OWNER, [])
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, planManage=False)]))
    opened = client.open("查看可编排动作和计划目录")
    assert not set(t["name"] for t in opened["toolSession"]["tools"]) & plans.SINGLE_ONLY
    summary, = client.call((plans.CATALOG, {}))
    assert summary["result"]["entries"] == []
    assert summary["result"]["prepareInputGuide"]["stepsExamples"] == []
    assert "oa.workflow." not in json.dumps(summary)


def test_plan_rejects_hidden_commit_and_incompatible_source(client):
    args = _args(client)
    for name in ["oa.workflow.history.query", "taihua.work_log.create.prepare",
                 "taihua.work_log.create.commit", "oa.addressbook.export", "oa.workflow.detail.get"]:
        changed = deepcopy(args)
        changed["steps"][0]["capabilityName"] = name
        client.check()
        denied = client.op("toolStep", **client.batch((plans.PREPARE, changed)))
        assert denied.get("allowed") is False
        assert not client.rows("SELECT * FROM task_plans")


def test_plan_get_is_owner_scoped(client):
    pid = str(uuid4())
    _open(client, "查看任务计划 " + pid)
    unknown, = client.call((plans.GET, {"plan_id": pid}))
    assert unknown == {"status": "not_found"}


def test_rolling_days_are_anchored_and_visible_without_private_projection(client, monkeypatch):
    monkeypatch.setattr(client.service.task_plan_runtime, "start",
                        lambda plan_id, *, user_subject: client.service.get_task_plan(
                            user_subject=user_subject, plan_id=plan_id))
    args = _args(client, period="最近 3 天", temporal=dict(kind="rolling_days", days=3))
    started = confirm(client, (plans.PREPARE, args))
    plan = started["result"]["plan"]
    assert plan["state"] == "validated" and [s["stepKey"] for s in plan["steps"]] == ["done", "merge", "draft"]
    original = client.service.get_task_plan(user_subject=OWNER, plan_id=plan["planId"])["plan"]
    assert plan["temporalContext"]["absoluteRange"] == original["temporalContext"]["absoluteRange"]
    assert plan["temporalContext"]["stepDateBasis"] == {"done": "processed_at"}
    assert not set(plan) & {"taskId", "goal", "resultProjection", "riskSummary"}
    _open(client, "查一下计划 " + plan["planId"] + " 的进度")
    found, = client.call((plans.GET, dict(plan_id=plan["planId"])))
    assert found == started and not client.rows("SELECT * FROM operations")


def test_rolling_range_normalized_at_acceptance_not_execution():
    for temporal in (dict(kind="rolling_days", days=3),
                     dict(kind="absolute_range", start="2026-08-30", end="2026-09-01")):
        proposal = proposal_for(dict(profile="preview", collections=["done"], log_date=DAY))
        proposal["constraints"]["temporal"] = temporal
        _, context = plans.compile_temporal_constraints(proposal, accepted_at="2026-08-31T16:00:00+00:00")
        assert context["absoluteRange"] == {"start": "2026-08-30", "end": "2026-09-01"}


@pytest.mark.parametrize("period", ["上星期三", "这周一", "上周末", "上周三到周五", "上周的最后一天",
                                    "上月下旬", "昨天上午", "最近三天中的一天", "近三天的第二天",
                                    "2026-08-28 和 2026-08-30", "昨天（仅上午）", "上周“只要周三”"])
def test_incomplete_dates_never_authorize_a_calendar_period(client, period):
    args = _args(client, period=period, temporal=dict(kind="previous_calendar_week"))
    result, = client.call((plans.PREPARE, args))
    assert result["status"] == "confirmation_required"
    assert decide(client, decision="reject")["state"] == "rejected"
    assert not client.rows("SELECT * FROM task_plans")


@pytest.mark.parametrize("period,kind,basis,model_basis", [
    ("上星期三", "previous_calendar_week", "", None),
    ("最近三天中的一天", "rolling_days", "", None),
    ("昨天", "previous_day", "按处理日期", "initiated_at"),
    ("昨天", "previous_day", "按发起时间", "processed_at"),
    ("昨天", "previous_day", "按处理日期和发起日期", "processed_at"),
    ("昨天", "previous_day", "", "initiated_at"),
])
def test_history_consent_cannot_widen_dates_or_substitute_a_date_basis(client, period, kind, basis, model_basis):
    temporal = {"kind": kind}
    if kind == "rolling_days":
        temporal["days"] = 3
    if model_basis:
        temporal["date_basis"] = model_basis
    args = _args(client, history=True, period=period, basis=basis, temporal=temporal)
    proposal, = client.call((plans.PREPARE, args))
    assert proposal["status"] == "confirmation_required"
    assert decide(client, decision="reject")["state"] == "rejected"
    assert not client.rows("SELECT * FROM task_plans") and not client.rows("SELECT * FROM operations")


@pytest.mark.parametrize("label,basis", [("按发起日期", "initiated_at"), ("按处理日期", "processed_at")])
def test_history_keeps_requested_date_basis_through_both_compilations(client, monkeypatch, label, basis):
    monkeypatch.setattr(client.service.task_plan_runtime, "start",
                        lambda plan_id, *, user_subject: client.service.get_task_plan(
                            user_subject=user_subject, plan_id=plan_id))
    args = _args(client, history=True, period="昨天", basis=label,
                 temporal={"kind": "previous_day", "date_basis": basis})
    started = confirm(client, (plans.PREPARE, args))
    plan = started["result"]["plan"]
    assert plan["state"] == "validated"
    assert plan["temporalContext"]["stepDateBasis"] == {"query": basis}
    assert not client.rows("SELECT * FROM operations")


@pytest.mark.parametrize("period", ["最近3天", "最近三天和上周", "昨天和最近两天", "过去3天以前", "近7天和近3天"])
def test_rolling_plan_ambiguous_period_requires_owner_confirmation(client, period):
    args = _args(client, period=period, temporal=dict(kind="rolling_days", days=7))
    proposal, = client.call((plans.PREPARE, args))
    assert proposal["status"] == "confirmation_required"
    assert decide(client, decision="reject")["state"] == "rejected"
    assert not client.rows("SELECT * FROM task_plans")


@pytest.mark.parametrize("unsafe", [{"idempotency_key":"forged"}, {"task_id":"foreign"},
                                    {"schema_version":"agentbridge.task-plan.proposal.v1"}])
def test_plan_envelope_cannot_override_origin_or_version(unsafe):
    proposal = proposal_for(dict(profile="preview", collections=["done"], log_date=DAY))
    proposal.pop("schemaVersion")
    with pytest.raises(ValueError):
        plans.validate(plans.PREPARE, dict(**proposal, **unsafe, expected_revision="sha256:" + "a"*64))


def _pending(client, monkeypatch):
    def held(plan_id, *, user_subject):
        assert user_subject == OWNER
        return client.service.get_task_plan(user_subject=user_subject, plan_id=plan_id)

    monkeypatch.setattr(client.service.task_plan_runtime, "start", held)
    args = _args(client)
    result = confirm(client, (plans.PREPARE, args))
    plan = result["result"]["plan"]
    assert plan["state"] == "validated"
    return plan["planId"]


def test_cancel_explicit_personal_plan(client, monkeypatch):
    pid = _pending(client, monkeypatch)
    _open(client, "请取消任务计划 " + pid)
    result = confirm(client, (plans.CANCEL, dict(plan_id=pid)))
    assert result["result"]["plan"]["state"] == "canceled"
    assert not client.rows("SELECT * FROM operations")


@pytest.mark.parametrize("prompt", ["如何取消任务计划 ", "别取消任务计划 ", "查询任务计划 ", "取消其他任务计划 "])
def test_cancel_requires_single_explicit_target(client, monkeypatch, prompt):
    pid = _pending(client, monkeypatch)
    _open(client, prompt + pid)
    client.check()
    client.reply = client.op("toolStep", **client.batch((plans.CANCEL, {"plan_id": pid})))
    assert client.reply["mode"] == "continue"
    assert decide(client, decision="reject")["state"] == "rejected"
    assert client.service.get_task_plan(user_subject=OWNER, plan_id=pid)["plan"]["state"] == "validated"


def test_permission_revoked_between_catalog_and_launch(client):
    args = _args(client)
    grant_permissions(client.service.user_grants, OWNER, [])
    assert not client.op("check", **dict(client.proof(), attempt=client.attempt + 1)).get("allowed")
    assert not client.rows("SELECT * FROM task_plans")


@pytest.mark.parametrize("history", [False, True])
def test_original_read_only_terminal(client, history):
    args = _args(client, history=history, legacy=not history)
    result = confirm(client, (plans.PREPARE, args))
    plan = result["result"]["plan"]
    assert plan["state"] == "succeeded", plan
    assert plan["steps"][-1]["transformName"] == ("oa_history_report.v1" if history else "work_items_to_log_draft.v1")
    assert all(s["effect"] == "read" for s in plan["steps"])
    if history:
        assert plan["report"]["delivery_complete"] is False and "cursor" not in json.dumps(plan)
        before = len(client.rows("SELECT * FROM operations"))
        _open(client, "查看原计划报告")
        reply, = client.call((plans.GET, {"plan_id": plan["planId"], "view": "report"}))
        if "text" in reply:
            reply = json.loads(reply["text"])
        original = reply["result"]["plan"]["savedResult"]
        assert original["available"] and original["total"] == plan["report"]["total"]
        assert not any(private in str(original) for private in ("cursor", "target_ref", "query_id"))
        assert len(client.rows("SELECT * FROM operations")) == before
    assert not client.rows("SELECT * FROM operations WHERE capability_name LIKE '%.prepare'")


@pytest.mark.parametrize("history", [False, True])
def test_history_consent_and_v1_source_pointer_required(client, history):
    args = _args(client, history=history, legacy=not history, consent=False)
    if not history:
        args["steps"][1]["bindings"]["items"]["pointer"] = ""
    client.check()
    denied = client.op("toolStep", **client.batch((plans.PREPARE, args)))
    if history:
        assert denied["mode"] == "continue"
        assert "confirmation_required" in denied["toolSession"]["groups"][-1]["results"][0]["content"]
    else:
        assert denied.get("allowed") is False
    assert not client.rows("SELECT * FROM task_plans")


def test_compile_independent_windows_without_starting_or_relaxing_prepare(client, monkeypatch):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    args = _args(client)
    constraints = args.pop("constraints")
    args["windows"] = [dict(constraints, temporal={"kind": k}) for k in ("previous_day", "current_day")]
    preview, = client.call((plans.PREVIEW, args))
    result = preview["result"]
    assert result["compiled"] and result["independent"] and not result["started"]
    first, second = result["windows"]
    assert first["dateRange"] != second["dateRange"] and not first["started"] and not second["started"]
    assert not client.rows("SELECT * FROM task_plans")
    with pytest.raises(ValueError):
        plans.validate(plans.PREPARE, args)
    with pytest.raises(ValueError):
        plans.validate(plans.PREVIEW, dict(args, constraints=constraints))


def test_model_graph_uses_the_real_compiler_without_a_canned_source_or_detail_walk(client, monkeypatch):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    client.open("试一下我这个组合")
    summary, = client.call((plans.CATALOG, {}))
    args = dict(goal="合成材料整理", expected_revision=summary["result"]["catalogRevision"],
                constraints={"temporal": {"kind": "absolute_range", "start": DAY, "end": DAY}},
                steps=[dict(stepKey="requests", kind="capability", capabilityName="oa.workflow.sent.list",
                            arguments={"limit": 3}),
                       dict(stepKey="outline", kind="transform", transformName="merge_work_items.v1",
                            dependsOn=["requests"], bindings={"sources": dict(mode="many", items=[
                                dict(step="requests", pointer="")])})])
    preview, = client.call((plans.PREVIEW, args))
    assert preview["result"]["compiled"] and not client.rows("SELECT * FROM task_plans"), preview
    approved = confirm(client, (plans.PREPARE, args))
    plan = approved["result"]["plan"]
    assert plan["state"] == "succeeded"
    assert [step["stepKey"] for step in plan["steps"]] == ["requests", "outline"]


def _preview_page(client, monkeypatch):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    opened = client.open("核对只读计划的编译结果，不启动。", turn_limits={"previewOnly": True})
    visible = {t["name"] for t in opened["toolSession"]["tools"]}
    assert {plans.CATALOG, plans.PREVIEW} <= visible and not visible & plans.SINGLE_ONLY
    for tool in opened["toolSession"]["tools"]:
        if tool["name"] == "oa_workflow_history_query":
            assert "list_only" in tool["parameters"]["required"]
            assert tool["parameters"]["properties"]["list_only"]["enum"] == [True]
            assert "selection" not in tool["parameters"]["properties"]
    spec = next(t["parameters"] for t in opened["toolSession"]["tools"] if t["name"] == plans.PREVIEW)
    for window in (spec["properties"]["constraints"], spec["properties"]["windows"]["items"]):
        assert window["required"] == ["temporal"]
        assert "$ref" in window["properties"]["temporal"]
    summary, = client.call((plans.CATALOG, {}))
    assert "text" not in summary and not summary["result"]["hasMore"]
    guide = summary["result"]["prepareInputGuide"]
    assert guide["requiredFields"] == spec["required"]
    assert guide["v2RequireOneOf"] == ["constraints.temporal", "windows[].temporal"]
    assert guide["untilExample"]["constraints"]["temporal"] == dict(
        kind="until", end="YYYY-MM-DD", date_basis="processed_at")
    return summary["result"]


@pytest.mark.parametrize("source,basis", [
    ("oa.workflow.done.list", "processed_at"),
    ("oa.workflow.history.query", "processed_at"),
    ("oa.workflow.sent.list", "initiated_at"),
])
def test_preview_only_one_catalog_one_compile_with_no_oa_read(client, monkeypatch, source, basis):
    page = _preview_page(client, monkeypatch)
    examples = page["prepareInputGuide"]["stepsExamples"]
    steps = next(graph for graph in examples if graph[0]["capabilityName"] == source)
    temporal = dict(kind="until", end="2026-11-30", date_basis=basis)
    args = dict(goal="核对日期", expected_revision=page["catalogRevision"],
                steps=steps, constraints=dict(temporal=temporal))
    reply, = client.call((plans.PREVIEW, args))
    result = reply["result"]
    assert result["compiled"] and not result["started"] and result["timeZone"] == "Asia/Shanghai"
    assert result["dateRange"] == {"start": None, "end": "2026-11-30"}
    assert result["dateBasis"] == {steps[0]["stepKey"]: basis}
    assert not client.rows("SELECT * FROM task_plans") and not client.rows("SELECT * FROM operations")


@pytest.mark.parametrize("invalid,reason,fields,hint", [
    ("single", "step_schema", ["steps"], "stepsExamples"),
    ("camel", "temporal_schema", ["constraints"], "date_basis"),
    ("missing", "temporal_schema", ["constraints", "windows"], "windows"),
    ("null", "temporal_schema", ["constraints"], "temporal"),
    ("both", "temporal_schema", ["constraints", "windows"], "不能同时"),
    ("version", "missing_fields", ["expected_revision"], "catalogRevision"),
    ("revision", "revision_format", ["expected_revision"], "catalogRevision"),
    ("schema", "version_format", ["schema_version"], "省略"),
    ("extra", "unknown_field", [], "顶层字段"),
])
def test_preview_schema_hints_allow_repair_without_fetching_catalog_again(
        client, monkeypatch, invalid, reason, fields, hint):
    page = _preview_page(client, monkeypatch)
    args = dict(goal="核对范围", expected_revision=page["catalogRevision"],
                steps=page["prepareInputGuide"]["stepsExamples"][0],
                constraints=dict(temporal=dict(kind="until", end="2026-11-30", date_basis="processed_at")))
    bad = deepcopy(args)
    if invalid == "single":
        bad["steps"].pop()
    elif invalid == "camel":
        bad["constraints"]["temporal"]["dateBasis"] = "private-fixture"
    elif invalid == "missing":
        bad.pop("constraints")
    elif invalid == "null":
        bad["constraints"]["temporal"] = None
    elif invalid == "both":
        bad["windows"] = [bad["constraints"]]
    elif invalid == "version":
        bad.pop("expected_revision")
    elif invalid == "revision":
        bad["expected_revision"] = "private-fixture"
    elif invalid == "schema":
        bad["schema_version"] = "v2"
    else:
        bad["private-fixture"] = "private-fixture"
    failed, = client.call((plans.PREVIEW, bad))
    assert failed["status"] == "invalid_arguments" and not failed["executed"]
    assert failed["reason"] == reason and failed["reviseFields"] == fields
    assert (page["previewRevision"] in failed["constraint"]) == ("expected_revision" in fields)
    assert hint in failed["constraint"] and "private-fixture" not in str(failed)
    preview, = client.call((plans.PREVIEW, args))
    assert preview["result"]["compiled"] and not preview["result"]["started"]
    assert not client.rows("SELECT * FROM task_plans") and not client.rows("SELECT * FROM operations")


def test_catalog_error_hints_only_return_revision_seen_this_turn(client, monkeypatch):
    page = _preview_page(client, monkeypatch)
    invalid = (plans.CATALOG, dict(expected_revision="private-fixture"))
    broken, = client.call(invalid)
    assert broken["reason"] == "revision_format" and page["catalogRevision"] in broken["constraint"]
    assert "private-fixture" not in str(broken)
    wrong, = client.call((plans.CATALOG, dict(view="private-fixture")))
    assert wrong["reason"] == "catalog_schema" and wrong["reviseFields"] == ["view"]
    assert "private-fixture" not in str(wrong)
    client.finish("尚未执行。")
    client.open("新的任务计划预览，不启动。", turn_limits={"previewOnly": True})
    fresh, = client.call(invalid)
    assert fresh["reason"] == "revision_format" and page["catalogRevision"] not in str(fresh)
    assert not client.rows("SELECT * FROM task_plans") and not client.rows("SELECT * FROM operations")


def test_preview_revision_is_turn_local_and_only_accepted_for_preview(client, monkeypatch):
    page = _preview_page(client, monkeypatch)
    ref = page["previewRevision"]
    assert ref.startswith("ref:") and ref != page["catalogRevision"]
    args = dict(goal="仅核对时间", expected_revision=ref, steps=page["prepareInputGuide"]["stepsExamples"][0],
                constraints=dict(temporal=dict(kind="until", end="2026-11-30")))
    with pytest.raises(ValueError):
        plans.validate(plans.PREPARE, args)
    with pytest.raises(ValueError):
        plans.validate(plans.CATALOG, dict(expected_revision=ref))
    reply, = client.call((plans.PREVIEW, args))
    assert reply["result"]["compiled"] and reply["result"]["dateRange"] == {"start": None, "end": "2026-11-30"}
    same, = client.call((plans.CATALOG, {}))
    assert same["result"]["previewRevision"] == ref
    client.finish("已核对，计划没有启动。")
    other = _preview_page(client, monkeypatch)
    assert other["previewRevision"] != ref
    denied, = client.call((plans.PREVIEW, args))
    assert not denied["result"]["compiled"] and denied["result"]["reason"] == "catalog_changed"
    assert not client.rows("SELECT * FROM task_plans") and not client.rows("SELECT * FROM operations")


def test_preview_reference_does_not_authorize_a_changed_catalog(client, monkeypatch):
    page = _preview_page(client, monkeypatch)
    discover = plans.discover_planning_catalog
    monkeypatch.setattr(plans, "discover_planning_catalog",
                        lambda catalog, **kw: dict(discover(catalog, **kw), catalogRevision="sha256:" + "a" * 64))
    args = dict(goal="检查换版", expected_revision=page["previewRevision"],
                steps=page["prepareInputGuide"]["stepsExamples"][0],
                constraints=dict(temporal=dict(kind="until", end="2026-11-30")))
    blocked, = client.call((plans.PREVIEW, args))
    assert not blocked["result"]["compiled"] and blocked["result"]["reason"] == "catalog_changed"
    newer, = client.call((plans.CATALOG, {}))
    assert newer["result"]["previewRevision"] != page["previewRevision"]
    assert not client.rows("SELECT * FROM task_plans") and not client.rows("SELECT * FROM operations")


def test_preview_rechecks_catalog_and_preserves_incompatible_date_basis(client, monkeypatch):
    page = _preview_page(client, monkeypatch)
    args = dict(goal="核对范围", expected_revision=page["catalogRevision"],
                steps=next(graph for graph in page["prepareInputGuide"]["stepsExamples"]
                           if graph[0]["capabilityName"] == "oa.workflow.sent.list"),
                constraints=dict(temporal=dict(kind="until", end="2026-11-30", date_basis="processed_at")))
    stale, = client.call((plans.PREVIEW, dict(args, expected_revision="sha256:" + "0" * 64)))
    assert not stale["result"]["compiled"] and stale["result"]["reason"] == "catalog_changed"
    incompatible, = client.call((plans.PREVIEW, args))
    assert not incompatible["result"]["compiled"] and "date_basis" in incompatible["result"]["constraint"]
    assert not client.rows("SELECT * FROM task_plans") and not client.rows("SELECT * FROM operations")


@pytest.mark.parametrize("legacy", [False, True])
def test_draft_body_reuses_private_plan_without_a_second_source_read(client, legacy, monkeypatch):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    args = _args(client, legacy=legacy)
    started = confirm(client, (plans.PREPARE, args))["result"]["plan"]
    assert started["state"] == "succeeded" and DONE not in str(started)
    before = len(client.rows("SELECT * FROM operations"))
    _open(client, "核对这个计划的原始日志草稿")
    params = dict(plan_id=started["planId"], view="draft")
    result, = client.call((plans.GET, params))
    body = result["result"]["plan"]["savedResult"]
    assert body["available"] and DONE in body["text"] and body["nextOffset"] is None
    assert "operationId" not in str(body) and "taskId" not in str(body)
    wrong, = client.call((plans.GET, dict(params, result_version="1" * 64)))
    assert wrong["result"]["plan"]["savedResult"]["reason"] == "result_version_changed"
    assert len(client.rows("SELECT * FROM operations")) == before
    assert len(client.rows("SELECT * FROM task_plans")) == 1


@pytest.mark.parametrize("kind,temporal,end", [
    ("until", {"end": "2026-11-30"}, "2026-11-30"),
    ("since", {"start": "2025-12-29"}, "2026-01-01"),
    ("rolling_days", {"days": 3}, "2026-01-01"),
])
def test_unilateral_dates_survive_recompilation_after_new_year(kind, temporal, end):
    from datetime import datetime
    proposal = proposal_for(dict(profile="preview", collections=["done","sent"], log_date=DAY))
    proposal["constraints"]["temporal"] = {"kind": kind, **temporal}
    frozen, context = plans._window({"created": datetime.fromisoformat("2025-12-31T16:00:00+00:00").timestamp()},
                                    proposal, proposal["constraints"])
    assert context["absoluteRange"]["end"] == end and context["timeZone"] == "Asia/Shanghai"
    compiled, again = plans.compile_temporal_constraints(frozen, accepted_at="2026-01-02T17:00:00+00:00")
    assert again["stepDateBasis"] == {"done": "processed_at", "sent": "initiated_at"}
    assert again["absoluteRange"] == context["absoluteRange"]
    assert compiled["steps"] == frozen["steps"]
    if kind == "until":
        assert frozen["constraints"]["temporal"] == {"kind": "until", "end": end}
        assert "start_date" not in compiled["steps"][0]["arguments"]


def test_until_through_native_preview_confirmation_and_actual_request(client, monkeypatch):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    args = _args(client, temporal={"kind":"until","end":"2026-11-30"}, period="截至十一月底")
    preview, = client.call((plans.PREVIEW, args))
    dates = {"start": None, "end":"2026-11-30"}
    assert preview["result"]["dateRange"] == dates and not preview["result"]["started"]
    assert not client.rows("SELECT * FROM task_plans")
    plan = confirm(client, (plans.PREPARE, args))["result"]["plan"]
    assert plan["state"] == "succeeded" and plan["temporalContext"]["absoluteRange"] == dates
    row, = client.rows("SELECT input_summary_json FROM operations WHERE capability_name='oa.workflow.done.list'")
    actual = json.loads(row["input_summary_json"])
    assert actual["end_date"] == dates["end"] and "start_date" not in actual


@pytest.mark.parametrize("use_reference", [False, True])
def test_overlapping_windows_recover_and_late_progress_never_restart(client, monkeypatch, use_reference):
    from unittest.mock import patch
    from agentbridge.core.task_plan_runtime import TaskPlanRuntime

    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    args = _args(client)
    args.pop("constraints")
    args["windows"] = [dict(temporal=dict(kind="absolute_range", start=start, end=end))
                       for start, end in (("2026-08-29", DAY), (DAY, "2026-08-31"))]
    preview_args = args
    if use_reference:
        page, = client.call((plans.CATALOG, {}))
        preview_args = dict(args, expected_revision=page["result"]["previewRevision"])
    preview, = client.call((plans.PREVIEW, preview_args))
    args = dict(args, previewRef=preview["result"]["previewRef"])
    service = client.service
    start = service.task_plan_runtime.start
    launches = []

    def interrupt(plan_id, *, user_subject):
        launches.append(plan_id)
        if len(launches) == 1:
            return start(plan_id, user_subject=user_subject)
        return service.get_task_plan(plan_id=plan_id, user_subject=user_subject)

    with patch.object(service.task_plan_runtime, "start", side_effect=interrupt):
        first, last = confirm(client, (plans.PREPARE, args))["result"]["plans"]
    assert first["state"] == "succeeded" and last["state"] == "validated"
    service.task_plan_runtime = TaskPlanRuntime(service=service, plans=service.task_plans, transforms=service.transforms)
    service.cancel_task_plan(user_subject=OWNER, plan_id=last["planId"])
    assert not service.task_plan_runtime.recover()["advanced"]
    late = service.task_plan_runtime.advance(last["planId"], user_subject=OWNER)
    assert late["plan"]["state"] == "canceled"
    assert len(client.rows("SELECT 1 FROM operations WHERE capability_name='oa.workflow.done.list'")) == 1
    for _ in range(2):
        _open(client, "查两项原计划进度")
        statuses = client.call(*[(plans.GET, dict(plan_id=pid)) for pid in launches])
        assert [r["result"]["plan"]["state"] for r in statuses] == ["succeeded", "canceled"]
        client.finish("第一项完成，第二项已取消。")
    assert len(client.rows("SELECT 1 FROM operations WHERE capability_name='oa.workflow.done.list'")) == 1
    assert len(client.rows("SELECT 1 FROM task_plans")) == 2


def test_original_draft_rejected_after_oa_principal_replacement(client):
    from agentbridge.core.conversation_plan_results import read_saved
    started = confirm(client, (plans.PREPARE, _args(client)))["result"]["plan"]
    service = client.service
    view = service.get_task_plan(user_subject=OWNER, plan_id=started["planId"])["plan"]
    assert read_saved(service, OWNER, view, dict(view="draft"))["available"]
    sid = service.sessions.find(user_subject=OWNER, system_id="oa")["session_id"]
    service.sessions.rebind_expected_principal(sid, expected_principal_ref="other", reason="synthetic replacement")
    service.sessions.activate(sid, observed_principal_ref="other")
    with pytest.raises(PermissionError):
        read_saved(service, OWNER, view, dict(view="draft"))


@pytest.mark.parametrize("args", [{"view": "report", "offset": 1}, {"view": "draft", "offset": False},
                                   {"view": "status", "result_version": "a" * 64}, {"view": "raw"}])
def test_saved_pages_reject_unversioned_or_unsupported_inputs(args):
    with pytest.raises(ValueError):
        plans.validate(plans.GET, dict(plan_id=uuid4().hex, **args))
