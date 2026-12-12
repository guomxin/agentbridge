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


@pytest.mark.parametrize("size", [25, 50, 100])
def test_runtime_ranks_before_shortlisting_and_scopes_to_available_assignments(size):
    import json
    from agentbridge.core.skill_selection import runtime_selection

    target = skill("summarize", "群星进度汇总")
    target["settings"] = {"source_id": "demo"}
    target["selection"] = {"use_when": "复盘群星进度", "not_for": "仅查原文", "output": "进度摘要"}
    items = [skill(f"other-{i}", f"整理方法{i}") for i in range(size-1)]
    catalog = {"items": [*items, target], "has_more": False}
    question = "请复盘群星进度并给出进度摘要。"
    result = runtime_selection(catalog, question, exclusive_selection(question, catalog))
    candidates = json.loads(result["context"].splitlines()[-1])
    assert result["total"] == size and result["has_more"]
    assert len(candidates) == 20 and candidates[0]["id"] == "summarize"
    assert candidates[0]["source_id"] == "demo"
    assert "空参数查完整目录" in result["context"]
    target["status"] = "disabled"
    assert "summarize" not in runtime_selection(catalog, question, {"status": "ordinary"})["context"]
    target["assigned"] = False
    assert "summarize" not in runtime_selection(catalog, "请用群星进度汇总", {"status": "ordinary"})["context"]


@pytest.mark.parametrize("text", [
    "只列我在 2026 年 8 月 30 日 OA 已办中的事项标题。",
    "只列合成库里郑平的工作日志原文，不总结。",
    "只列我在当天 OA 已发的标题，不整理日志。",
    "列出我目前 OA 待办的标题，只查看，不办理。",
])
def test_direct_reads_do_not_inject_skill_candidates(text):
    from agentbridge.core.skill_selection import runtime_selection

    catalog = {"items": [EXACT]}
    assert runtime_selection(catalog, text, exclusive_selection(text, catalog))["kind"] == "direct"
    combined = "只列摘要并分析来源标题。"
    assert runtime_selection(catalog, combined, exclusive_selection(combined, catalog))["kind"] == "ordinary"


def test_directory_and_structured_one_turn_controls(monkeypatch):
    from agentbridge.core.skill_selection import runtime_selection

    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "integrations/nanobot-agentbridge"))
    from nanobot_agentbridge.skill_context import selection_request, skill_context
    from nanobot_agentbridge.skill_scope import SkillRun

    selected = skill("report", "记录核对助手")
    selected["profiles"] = {"review": {"needs_source": True, "sources": ["records", "extra"]}}
    catalog = {"items": [selected, {**NEAR, "name": "report", "status": "disabled"}], "has_more": False}
    command = "只使用技能 ID：report@1.0.1，模式：review，来源：records，请求：" + "甲" * 20000
    decision = exclusive_selection(command, catalog)
    assert decision == {"status": "selected", "id": "report", "version": "1.0.1",
                        "profile": "review", "source_id": "records"}
    assert exclusive_selection("只使用技能 ID：report，请求：文字", catalog)["status"] == "selected"
    for changed in ("report@2.0.0", "report@1.0.1，模式：other", "report@1.0.1，来源：other", "report@bad"):
        assert exclusive_selection(f"只使用技能 ID：{changed}，请求：文字", catalog)["status"] == "stop"

    async def run(message):
        req = selection_request(message)
        assert req and "甲" not in req
        result = exclusive_selection(req, catalog)
        data = {**catalog, "exclusive_selection": result, "routing": runtime_selection(catalog, req, result)}
        session = AsyncMock()
        session.call_tool.return_value = SimpleNamespace(isError=False, structuredContent=data)
        scope = SkillRun(session, AsyncMock())
        prompt = await skill_context(session, request=req, skill_run=scope, prompt=message)
        return scope, prompt

    async def exercise():
        scope, prompt = await run(command)
        assert "report" in prompt and "review" in prompt and "records" in prompt and "usr-text-weekly" not in prompt
        params = {"skill_id": "report", "expected_version": "1.0.1", "profile": "review", "source_id": "records"}
        for changed in ({"source_id": "extra"}, {"profile": "other"}, {"expected_version": "2.0.0"}):
            assert (await scope.call("agentbridge_skill_get", {**params, **changed})).isError
        scope.task.assert_not_awaited()
        plain, _ = await run("本轮不使用任何助手，请求：原样输出。")
        assert plain.permits("oa_workflow_pending_list")
        assert not plain.permits("agentbridge_skill_get") and not plain.permits("agentbridge_skill_authoring")
        directory, prompt = await run("查看可用助手")
        assert not prompt and "report@1.0.1" in directory.exclusive_stop and NEAR["id"] not in directory.exclusive_stop
        directory.task.assert_not_awaited()

    asyncio.run(exercise())


def test_pending_precheck_distinguishes_handling_intent_from_simple_reads():
    from agentbridge.core.skill_selection import runtime_selection
    target = {**skill("oa-pending", "待办办理"),
              "profiles": {"single": {"available": True}, "batch": {"available": True}}}
    catalog = {"items": [EXACT, target]}
    def hint(text):
        return runtime_selection(catalog, text, {"status": "ordinary"})["context"]
    for request, profile in [("我打算逐项办理所有待办，先只查有没有匹配。", "batch"),
                             ("请审批一份 OA 待办。先核对标题，不生成审批卡。", "single")]:
        response = hint(request)
        assert response.startswith("本轮已表达办理意图")
        assert f'"profile": "{profile}"' in response.splitlines()[0]
        assert "禁止生成审批卡" in response
    assert "办理意图" not in hint("只查目前的待办，不办理。")
    assert "办理意图" not in hint("请审批待办，先核对标题，再生成审批卡，不提交。")
    assert "oa_workflow_history_query" in hint("只列 OA 已发的标题。")
    target["profiles"]["batch"]["available"] = False
    assert "办理意图" not in hint("请逐项办理待办，先核对标题。")


def test_python_pending_precheck_requires_bound_mode_and_excludes_approval(monkeypatch):
    from agentbridge.core.skill_selection import runtime_selection
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"))
    from nanobot_agentbridge.skill_context import skill_context
    from nanobot_agentbridge.skill_scope import SkillRun
    message = "我打算办理全部 OA 待办，先只查标题。"
    catalog = {"items": [{**skill("oa-pending", "待办办理"), "profiles":{"batch":{"available":True}}}]}
    catalog["routing"] = runtime_selection(catalog, message, {"status":"ordinary"})
    session = AsyncMock()
    session.call_tool.return_value = SimpleNamespace(isError=False, structuredContent=catalog)
    run = SkillRun(session, AsyncMock())
    asyncio.run(skill_context(session, prompt=message, skill_run=run))
    assert run.exclusive_id == "oa-pending" and run.exclusive_profile == "batch"
    assert run.permits("agentbridge_skill_get") and not run.permits("oa_workflow_pending_list")
    run.binding = "sample"
    assert run.permits("oa_workflow_pending_list")
    assert not run.permits("agentbridge_task_plan_prepare")


def test_plain_source_availability_check_is_not_an_assistant_lookup():
    from agentbridge.core.skill_selection import runtime_selection
    request = "我想使用“私有日志库”总结本人工作。先只核对来源是否可用，找不到就停下，不读日志，不换库。"
    catalog = {"items": [EXACT]}
    result = runtime_selection(catalog, request, exclusive_selection(request, catalog))
    assert result["kind"] == "direct"
    assert "database_capabilities" in result["context"] and EXACT["name"] not in result["context"]
