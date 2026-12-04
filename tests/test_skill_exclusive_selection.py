"""An exclusive name refers to an assigned identity; ordinary recommendations stay ranked."""
import asyncio
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentbridge.core.skill_selection import exclusive_selection


def skill(sid, name):
    return {"id": sid, "name": name, "assigned": True, "version": "1.0.1", "status": "enabled",
            "profiles": {"use": {"available": True}}}


EXACT = skill("usr-weekly", "周报整理助手")
NEAR = skill("usr-text-weekly", "纯文本周报整理助手")
QUESTION = "只用我账号里的周报整理助手写周报：联调已完成，测试还没补。如果这个助手没分给我就停下。"


@pytest.mark.parametrize(("question", "items", "status"), [
    (QUESTION, [NEAR], "stop"),
    (QUESTION, [NEAR, EXACT], "selected"),
    (QUESTION, [NEAR, {**EXACT, "assigned": False}], "stop"),
    (QUESTION, [EXACT, {**EXACT, "id": "usr-second"}], "stop"),
    (QUESTION, [NEAR, {**EXACT, "status": "disabled"}], "stop"),
    (QUESTION, [{**EXACT, "profiles": {"use": {"available": False}}}], "stop"),
    ("仅使用「周报整理助手」处理这段话。", [EXACT], "selected"),
    ("只用“这两句”写周报。", [EXACT], "ordinary"),
    ("只用“春山归档”整理。", [{**EXACT, "name": "春山归档"}], "selected"),
    ("请用周报整理助手处理；如果没有分配就停下。", [NEAR], "stop"),
    ("只用 usr-weekly 处理以下材料。", [EXACT], "selected"),
    ("只用资料整理助手或周报整理助手。", [EXACT], "stop"),
    ("只用周报整理助手增强版写周报。", [EXACT], "stop"),
    ("只用这两句写周报：联调已完成，测试还没补。", [NEAR], "ordinary"),
    ("只用这两句写周报：某助手已发布。", [NEAR], "ordinary"),
    ("写周报时希望用到一个助手。", [NEAR], "ordinary"),
    ("用周报整理助手写一下。", [NEAR], "ordinary"),
    ("请总结下面这段话：只用周报整理助手。", [NEAR], "ordinary"),
])
def test_exclusive_request(question, items, status):
    result = exclusive_selection(question, {"items": items, "has_more": False})
    assert result["status"] == status
    if status == "selected":
        assert result["id"] == EXACT["id"]


def test_catalog_must_cover_all_assigned_names_before_choosing():
    assert exclusive_selection(QUESTION, {"items": [EXACT], "has_more": True})["status"] == "stop"


def test_python_host_handles_near_name_before_model_and_pins_match_beyond_prompt_limit(monkeypatch):
    asyncio.run(exercise_python_host(monkeypatch))


async def exercise_python_host(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "integrations/nanobot-agentbridge"))
    from nanobot_agentbridge.skill_context import selection_request, skill_context
    from nanobot_agentbridge.skill_scope import SkillRun

    items = [skill(f"usr-{i}", f"可选文字助手{i}") for i in range(22)] + [NEAR]
    session = AsyncMock()
    def catalog(name, args, *, meta):
        assert name == "agentbridge_skill_catalog" and meta == {"endpoint": "A"}
        data = {"items": deepcopy(items), "has_more": False}
        data["exclusive_selection"] = exclusive_selection(args["selection_request"], data)
        return SimpleNamespace(isError=False, structuredContent=data)
    session.call_tool.side_effect = catalog
    blocked = SkillRun(session, AsyncMock())
    req = selection_request(QUESTION)
    assert not selection_request("只用这两句写周报：联调已完成，测试还没补。")
    assert not selection_request("只回复收到本轮公开文字：PI-a1b2c3d4")
    assert not selection_request("只列出材料中的助手名")
    assert selection_request("仅允许使用周报整理助手")
    assert await skill_context(session, {"endpoint": "A"}, request=req, skill_run=blocked) == ""
    assert blocked.exclusive_stop and not blocked.permits("agentbridge_skill_get")
    items.append(EXACT)
    selected = SkillRun(session, AsyncMock())
    prompt = await skill_context(session, {"endpoint": "A"}, request=req, skill_run=selected)
    assert selected.exclusive_id == EXACT["id"] and EXACT["id"] in prompt and NEAR["id"] not in prompt
    assert not selected.permits("database_execute")
    assert selected.permits("agentbridge_skill_get")
    for key, version in [(NEAR["id"], "1.0.1"), (EXACT["id"], "1.0.2")]:
        rejected = await selected.call("agentbridge_skill_get", {"skill_id": key, "profile": "use", "expected_version": version})
        assert rejected.isError
    selected.task.assert_not_awaited()
