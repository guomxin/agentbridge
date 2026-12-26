"""Shared work-log planning uses real central stores with synthetic downstreams."""

import json
from datetime import date
from unittest.mock import patch

import pytest

from agentbridge.core import conversation_worklog as worklog
from agentbridge.workspace.application import WorkspaceApplication
from tests import test_plan_write_boundaries as boundaries
from tests.test_conversation_openclaw import HOST, ROOT
from tests.test_workspace import FakeGateway, _create_account

OWNER = "user-a"
TODAY = date(2026, 8, 31)
FILL = boundaries.PlanWriteBoundaryTests.repeat_request


@pytest.fixture
def case():
    runner = boundaries.PlanWriteBoundaryTests()
    runner.setUp()
    try:
        service = runner.service
        runner.account = account = _create_account(
            service, user_subject=OWNER, username="alice", endpoint_key="telegram:*:alice"
        )
        profile = json.loads((ROOT / "schemas/agent-host/v1/test-vectors.json").read_text())["profiles"][0][
            "value"
        ]
        profile.update(
            hostInstanceId=HOST["hostInstanceId"],
            implementation={"name": "openclaw", "version": HOST["hostVersion"]},
        )
        service.host_contract.negotiate(
            user_subject=OWNER, token_id=runner.origin["token_id"], profile=profile
        )
        registration = service.require_host_registration(
            user_subject=OWNER,
            agent_host="openclaw",
            host_instance_id=HOST["hostInstanceId"],
            host_version=HOST["hostVersion"],
            minimum_level="L3",
        )
        service.skills.save(
            "user:" + OWNER,
            {"oa-work-log": {"profiles": ["fill", "preview"]}},
            expected_revision=0,
            actor="fixture",
            reason="synthetic",
        )
        runner.task, _ = service.tasks.ensure_task(
            user_subject=OWNER,
            agent_host="openclaw",
            origin_endpoint_id=account["endpoint_id"],
            host_task_key="shared",
            active_conversation_ref=account["openclaw_session_key"],
            title="合成工作日志",
        )
        runner.task_id = runner.task["task_id"]
        lease = service.acquire_host_coordinator_lease(
            user_subject=OWNER, task_id=runner.task_id, registration=registration
        )
        runner.options = {
            "today": TODAY,
            "token": runner.origin["token_id"],
            "lease_version": lease["version"],
            "still_active": lambda: True,
        }
        with patch.object(service.adapter, "invoke_capability", side_effect=runner.read):
            yield runner
    finally:
        runner.doCleanups()


def start(case, message=FILL, *, profile="fill", **options):
    service = case.service
    if not hasattr(case, "binding"):
        binding_id = service.skills.bind(OWNER, "oa-work-log", profile)
        service.skills.attach(OWNER, case.task_id, binding_id)
        case.binding = service.skills.for_task(OWNER, case.task_id)
    result = worklog.start(service, OWNER, case.task, case.binding, message, **{**case.options, **options})
    case.plan_id = result["plan"]["planId"]
    case.waiting = result
    return result["status"]


def public(case):
    return worklog.public_reply(case.service, OWNER, case.task_id)


def test_parse_single_date_and_profile():
    assert worklog.parse("查一下我的 OA 已办", today=TODAY) is None
    assert worklog.parse(FILL + "项目：AB-01。", today=TODAY) == {
        "profile": "fill",
        "log_date": "2026-08-30",
        "hours": 1,
        "collections": ("done", "sent"),
        "project": "AB-01",
    }
    assert worklog.parse("把昨天的 OA 已发整理成工作日志草稿，不填写。", today=TODAY) == {
        "profile": "preview",
        "log_date": "2026-08-30",
        "collections": ("sent",),
    }
    assert worklog.parse("今天的 OA 已办，准备填写工作日志", today=TODAY) == {
        "profile": "fill",
        "log_date": "2026-08-31",
        "collections": ("done",),
    }
    assert worklog.parse(
        "请根据昨天的 OA 已办和已发准备填写工作日志，工时 1.5，先核对，不要提交。", today=TODAY
    ) == {"profile": "fill", "log_date": "2026-08-30", "collections": ("done", "sent"), "hours": 1.5}
    with pytest.raises(worklog.WorkLogRequestError):
        worklog.parse("把昨天的 OA 已发整理成工作日志草稿，不填写。", "fill", today=TODAY)
    with pytest.raises(worklog.WorkLogRequestError):
        worklog.parse("预览昨天的 OA 已办工作日志草稿。", "fill", today=TODAY)
    request = worklog.parse("根据昨天的 OA 已办和已发预览工作日志草稿。", today=TODAY)
    assert request == {"profile": "preview", "collections": ("done", "sent"), "log_date": "2026-08-30"}
    refresh = worklog.proposal_request("根据昨天的 OA 已办和已发重新预览工作日志草稿。", today=TODAY)
    assert refresh == {**request, "refresh": True}
    assert worklog.parse(worklog.proposal_message(refresh, today=TODAY), today=TODAY) == refresh


@pytest.mark.parametrize(
    "text",
    [
        "填写今天的工作日志",
        "今天和昨天已发填写工作日志",
        "2026-02-29已办工作日志草稿",
        "今天的已办或已发填写工作日志",
        "用昨天的已发和待办填报工作日志",
        "今天只预览已办工作日志，打开填写卡",
        "今天重新预览已办工作日志，打开填写卡",
        "今天的OA已办填写工作日志 1.2 小时",
        "已办填写工作日志",
        "别查询今天的 OA 已办填报工作日志",
        "怎么用今天的 OA 已办填报工作日志？",
        "请复述这句话“今天的 OA 已办填报工作日志”",
        "先不查今天的 OA 已办填报工作日志",
        "帮我从今天 OA 已办中筛选合同事项填工作日志",
        "请根据昨天张三的 OA 已办填写工作日志",
        "把今天的 OA 已办填成工作日志，工时 1.5 至 2 小时",
        "今天的 OA 已办填写工作日志，工时 1，工时 2",
    ],
)
def test_ambiguous_requests_need_clarification(text):
    with pytest.raises(worklog.WorkLogRequestError):
        worklog.parse(text, today=TODAY)


def test_fill_waits_for_independent_authorization_then_verifies_once(case):
    with patch.object(
        case.service, "_task_plan_authority_resolver", wraps=case.service._task_plan_authority_resolver
    ) as resolver:
        assert start(case) == "requires_user_action"
        assert resolver.call_args_list[0].args[1] == {"oa:read", "taihua:write:worklog"}
    assert case.read_calls == 2
    assert "等待" in public(case) and "离线" not in public(case)
    assert case.write.created_payload is None
    case.authorize()
    assert case.write.created_payload is None
    assert case.resume(case.authorization)["status"] == "succeeded"
    assert case.write.created_payload and case.write.read_count >= 2
    assert "回读核验" in public(case)
    with patch.object(case.service, "prepare_task_plan", side_effect=AssertionError):
        start(case)
    assert case.read_calls == 2


def test_only_requested_source_is_read_and_preview_is_private(case):
    text = "请将昨天 OA 已发整理成工作日志草稿，仅预览。"
    assert start(case, text, profile="preview") == "succeeded"
    plan = case.service.task_plans.get(case.plan_id, user_subject=OWNER)
    assert [s["step_key"] for s in plan["steps"]] == ["sent", "merge", "draft"]
    assert "离线事项" in plan["result_projection"]["result"]["draft"]
    assert case.read_calls == 1 and not case.write.read_count
    assert "草稿已生成" in public(case) and "离线" not in public(case)
    app = WorkspaceApplication(service=case.service, gateway=FakeGateway())
    try:
        detail = app.task_detail(case.account, case.task_id)
        assert (
            detail["plan"]["resultProjection"]["result"]["draft"]
            == plan["result_projection"]["result"]["draft"]
        )
        assert not detail["interactions"]
    finally:
        app.close()


def test_rejected_authority_cannot_start(case):
    for override in (
        {"token": case.other["token_id"]},
        {"lease_version": 2000},
        {"still_active": lambda: False},
    ):
        with pytest.raises(PermissionError):
            start(case, **override)
    case.tokens.revoke(case.origin["token_id"])
    with pytest.raises(PermissionError):
        start(case)
    assert not case.read_calls and case.write.created_payload is None


def test_unknown_commit_is_not_replayed(case):
    assert start(case) == "requires_user_action"
    case.authorize()

    def lose_response(*_, enter_commit_boundary):
        enter_commit_boundary()
        raise ConnectionError("response lost")

    with patch(
        "agentbridge.core.write_catalog.commit_taihua_work_log_create", side_effect=lose_response
    ) as effect:
        assert case.resume(case.authorization)["status"] == "outcome_unknown"
        start(case)
        assert "勿重复提交" in public(case)
        assert effect.call_count == 1
    assert case.read_calls == 2


@pytest.mark.parametrize(
    "empty,profile,expected",
    [
        (True, "fill", "未生成填写卡"),
        (True, "preview", "草稿为空"),
        (False, "fill", "来源不完整"),
        (False, "preview", "来源不完整"),
    ],
)
def test_incomplete_or_empty_sources_never_open_a_card(case, empty, profile, expected):
    def source(*args):
        result = case.read(*args)
        if empty:
            result["items"] = []
            result["coverage"].update(scannedCount=0, matchedCount=0)
        else:
            result["coverage"].update(status="partial", hasMore=True)
        return result

    text = FILL if profile == "fill" else "根据昨天的已办和已发预览工作日志草稿。"
    with patch.object(case.service.adapter, "invoke_capability", side_effect=source):
        start(case, text, profile=profile)
    assert "interaction" not in case.waiting
    assert not case.write.read_count and not case.write.created_payload
    assert expected in public(case)


def test_fields_require_the_original_grants_and_current_skill_assignment(case):
    from agentbridge.core.business_skills import SkillRejected

    assert start(case) == "requires_user_action"
    case.service.skills.save(
        "user:" + OWNER, {}, expected_revision=1, actor="fixture", reason="synthetic revoke"
    )
    with pytest.raises(SkillRejected):
        public(case)
    with pytest.raises(SkillRejected):
        start(case)
    assert case.read_calls == 2 and case.write.created_payload is None
