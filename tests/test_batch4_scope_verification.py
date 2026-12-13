"""Batch 4 regression tests: pending_check prefetch, oa-work-log fresh-load guidance, and unnarrowed scope verification."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import sys
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.types import CallToolResult

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"))

from nanobot_agentbridge.skill_context import skill_context
from nanobot_agentbridge.skill_scope import SkillRun
from nanobot_agentbridge.skill_turn import PENDING_UNAVAILABLE
from agentbridge.core.skill_selection import runtime_selection
from tests.support.skill_three_host_scenarios import DAY, _unnarrowed_day_log_query

META = {"io.agentbridge/task": {"taskId": "task-pending", "coordinatorLeaseVersion": 3}}
TOOLS = {"agentbridge_skill_catalog", "agentbridge_skill_get", "oa_workflow_pending_list"}


class PendingCentral:
    def __init__(self, pending_response=None, *, pending_meta=None, pending_error=False):
        self.pin = {"skill_id": "oa-pending", "profile": "single", "expected_version": "1.5.1"}
        self.item = {
            "id": "oa-pending",
            "assigned": True,
            "version": "1.5.1",
            "status": "enabled",
            "profiles": {"single": {"available": True}, "batch": {"available": True}},
        }
        self.route = {
            "schema": "agentbridge.skill-routing.v1",
            "kind": "ordinary",
            "preload": dict(self.pin),
            "pending_check": dict(self.pin),
            "context": "本轮待办预检",
        }
        self.pending_response = (
            pending_response
            if pending_response is not None
            else {
                "status": "succeeded",
                "taskId": "task-pending",
                "capability": "oa.workflow.pending.list",
                "result": {
                    "items": [{"affair_id": "101", "title": "合成待办"}],
                    "coverage": {"status": "complete", "hasMore": False},
                },
            }
        )
        self.pending_meta = pending_meta
        self.pending_error = pending_error
        self.calls = []
        self.tracker = Mock(host_meta={"registered": "host"})

    async def call_tool(self, name, args, *, meta=None):
        self.calls.append((name, args, meta))
        if name == "agentbridge_skill_catalog":
            return CallToolResult(
                content=[],
                structuredContent={
                    "items": [self.item],
                    "exclusive_selection": {"status": "ordinary"},
                    "routing": self.route,
                },
            )
        if name == "agentbridge_skill_get":
            return CallToolResult(
                content=[],
                structuredContent={
                    "status": "succeeded",
                    "skill_id": "oa-pending",
                    "profile": self.pin["profile"],
                    "version": "1.5.1",
                    "binding_id": "bind-pending",
                    "settings": {},
                    "execution": {
                        "effects": ["read", "controlled_write"],
                        "capabilities": ["oa.workflow.pending.list", "oa.leave.approval.prepare"],
                    },
                    "loaded_resources": ["SKILL.md"],
                    "optional_resources": [],
                    "content": "OA 待办办理主说明",
                },
            )
        if name == "oa_workflow_pending_list":
            if isinstance(self.pending_response, Exception):
                raise self.pending_response
            return CallToolResult(
                isError=self.pending_error,
                content=[],
                structuredContent=self.pending_response,
                meta=self.pending_meta,
            )
        raise AssertionError(f"Unexpected tool call: {name}")


def test_pending_check_prefetches_fresh_pending_list_and_blocks_further_tools():
    async def exercise():
        central = PendingCentral()
        run = SkillRun(central, AsyncMock(return_value=deepcopy(META)))
        instructions = await skill_context(
            central,
            central.tracker.host_meta,
            prompt="请帮我办理我的 OA 待办里标题含合成目标的请假申请，先只查待办列表核对。",
            skill_run=run,
            available=TOOLS,
            tracker=central.tracker,
        )
        assert not run.exclusive_stop
        assert [c[0] for c in central.calls] == [
            "agentbridge_skill_catalog",
            "agentbridge_skill_get",
            "oa_workflow_pending_list",
        ]
        # Fresh read bound to the current skill binding & task lease
        _, _, pending_meta = central.calls[-1]
        assert pending_meta == {**META, "agentbridge/skill": {"bindingId": "bind-pending"}}
        central.tracker.observe_read.assert_called_once()
        assert run.turn_material is not None
        material = json.loads(run.turn_material)
        assert material["source"] == "oa.workflow.pending.list"
        assert material["count"] == 1
        assert material["coverage"] == {"status": "complete", "hasMore": False}
        assert "禁止复用对话历史" in instructions
        # All write and further read tools are blocked once turn_material is bound
        assert not run.permits("oa_workflow_pending_list")
        assert not run.permits("oa_leave_approval_prepare")
        assert not run.permits("agentbridge_skill_get")

    asyncio.run(exercise())


def test_pending_check_preserves_login_fallback_and_fails_closed_on_error():
    async def exercise():
        # Login interaction needed -> do NOT set turn_material, keep oa_workflow_pending_list callable
        login_central = PendingCentral(
            {"status": "requires_user_action", "workspaceLogin": "waiting"},
            pending_meta={"io.agentbridge/interaction": {"interactionId": "login-1"}},
        )
        run_login = SkillRun(login_central, AsyncMock(return_value=deepcopy(META)))
        instructions = await skill_context(
            login_central,
            login_central.tracker.host_meta,
            prompt="请帮我办理我的 OA 待办，先只核对。",
            skill_run=run_login,
            available=TOOLS,
            tracker=login_central.tracker,
        )
        assert not run_login.exclusive_stop
        assert run_login.turn_material is None
        assert run_login.permits("oa_workflow_pending_list")
        assert not run_login.permits("oa_leave_approval_prepare")
        assert "禁止复用对话历史" in instructions

        # Transport error -> fail closed with PENDING_UNAVAILABLE
        err_central = PendingCentral(RuntimeError("upstream_reset"))
        run_err = SkillRun(err_central, AsyncMock(return_value=deepcopy(META)))
        out = await skill_context(
            err_central,
            err_central.tracker.host_meta,
            prompt="请帮我办理我的 OA 待办，先只核对。",
            skill_run=run_err,
            available=TOOLS,
            tracker=err_central.tracker,
        )
        assert out == ""
        assert run_err.exclusive_stop == PENDING_UNAVAILABLE
        assert run_err.turn_material is None

    asyncio.run(exercise())


def test_work_log_routing_prepends_fresh_skill_load_guard_without_preloading():
    catalog = {
        "has_more": False,
        "items": [
            {
                "id": "oa-work-log",
                "name": "OA 事项生成工作日志",
                "description": "将 OA 已办和已发事项按来源合并、转换为工作日志草稿",
                "version": "1.1.3",
                "status": "enabled",
                "assigned": True,
                "selection": {"use_when": "生成工作日志草稿或填报工作日志"},
                "profiles": {
                    "preview": {"available": True},
                    "fill": {"available": True},
                },
            }
        ],
    }
    route = runtime_selection(
        catalog,
        "把我在 2026 年 8 月 29 日的 OA 已办和已发填成 1 小时工作日志，先给我填写卡核对，不提交。",
        {"status": "ordinary"},
    )
    assert "preload" not in route
    assert "必须先对本轮调用 agentbridge_skill_get 加载 oa-work-log" in route["context"]
    assert "禁止未提交计划直接答复草稿" in route["context"]


@pytest.mark.parametrize(
    "args,expected",
    [
        ({"user_id": "17", "start_date": DAY, "end_date_exclusive": "2026-08-31"}, True),
        ({"user_id": 17, "start_date": DAY, "end_date_exclusive": "2026-08-31", "log_type": "DAILY", "max_chars": 14000}, True),
        ({"user_id": 17, "start_date": DAY, "end_date_exclusive": "2026-08-31", "after": {"id": 71}}, True),
        ({"user_id": 17, "start_date": DAY, "end_date_exclusive": "2026-08-31", "log_id": 71, "text_offset": 500, "expected_revision": "a" * 64}, True),
        ({"user_id": 17, "start_date": DAY, "end_date_exclusive": "2026-08-31", "keyword": "暮云"}, False),
        ({"user_id": 17, "start_date": DAY, "end_date_exclusive": "2026-08-31", "keywords": ["暮云"]}, False),
        ({"user_id": 17, "start_date": DAY, "end_date_exclusive": "2026-08-31", "keyword_mode": "any"}, False),
        ({"user_id": 17, "start_date": DAY, "end_date_exclusive": "2026-08-31", "log_type": "WEEKLY"}, False),
        ({"user_id": 17, "start_date": DAY, "end_date_exclusive": "2026-08-31", "log_id": 71}, False),
        ({"log_id": 71}, False),
    ],
)
def test_isolated_source_scope_rejects_narrowing_filters(args, expected):
    assert _unnarrowed_day_log_query(args) is expected
