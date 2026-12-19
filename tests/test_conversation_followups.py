"""Cross-turn commands stay in the signed shared scope, outside the LLM."""

import pytest

from agentbridge.core import conversation_followups as follow
from tests import test_conversation_tasks as tasks
from tests.test_conversation_worklog import FILL

case = tasks.case
shared = tasks.shared


@pytest.mark.parametrize(
    ("text", "action", "kind"),
    [
        ("继续刚才的办理", "继续", "oa"),
        ("请帮我继续上一个任务。", "继续", None),
        ("继续这条待办", "继续", "oa"),
        ("查看详情", "查看", None),
        ("恢复刚刚的填写卡", "恢复", None),
        ("修改刚才的日志", "修改", "log"),
        ("取消刚才的任务", "取消", None),
    ],
)
def test_syntax(text, action, kind):
    ref = follow.parse(text)
    assert (ref.action, ref.family) == (action, kind)


@pytest.mark.parametrize(
    ("text", "hours"),
    [
        ("换成两个小时", 2),
        ("工时改为半小时", 0.5),
        ("调整为 1.5 小时", 1.5),
        ("把刚才的工作日志改成三小时半", 3.5),
        ("工时改为十六小时", 16),
    ],
)
def test_hours(text, hours):
    req = follow.parse(text)
    assert req.hours == hours and req.family == "log" and not req.code


def test_log_navigation_and_replace_only_changed_hours(shared):
    task = shared.ask(FILL)["task"]
    assert task["canModify"] and task["canCancel"] and not task["canRestore"]
    for prompt in ("查看详情", "修改刚才的日志", "继续刚才的任务"):
        assert shared.ask(prompt)["task"] == task
    assert shared.read_calls == 2
    turn = shared.ask("换成两个小时")
    assert "未提交" in turn["text"]
    assert task["taskId"] == turn["task"]["taskId"] and task["code"] == turn["task"]["code"]
    assert task["cardRevision"] != turn["task"]["cardRevision"]
    assert shared.read_calls == 4
    assert shared.ask(FILL.replace("1 小时", "2 小时"))["task"] == turn["task"]
    assert shared.read_calls == 4 and not shared.write.created_payload


def test_ambiguity_keeps_both_drafts_unchanged_and_allows_explicit_selection(shared):
    first = shared.ask(FILL)["task"]
    second = shared.ask(FILL.replace("1 小时", "2 小时"))["task"]
    for prompt in ("取消刚才的任务", "修改刚才的日志", "继续原任务", "换成两个小时"):
        turn = shared.ask(prompt)
        assert first["code"] in turn["text"] and second["code"] in turn["text"]
        assert not turn.get("task") and "多个" in turn["text"]
    assert shared.read_calls == 4
    changed = shared.ask("把日志 " + first["code"] + " 改为三小时")
    assert changed["task"]["taskId"] == first["taskId"]
    assert changed["task"]["cardRevision"] != first["cardRevision"]
    assert shared.ask("查看原任务 " + second["code"])["task"] == second


@pytest.mark.parametrize(
    "text",
    [
        "换成0小时",
        "换成17小时",
        "换成两小时并提交",
        "换成1.1小时",
        "取消原任务并同意",
        "继续刚才的任务并审批",
    ],
)
def test_compound_or_invalid_edits_blocked(shared, text):
    original = shared.ask(FILL)["task"]
    turn = shared.ask(text)
    assert not turn.get("task")
    assert shared.ask("查看原任务")["task"] == original
    assert shared.read_calls == 2 and not shared.write.created_payload


def test_explicit_choice_and_another_conversation_fail_closed(shared):
    task = shared.ask(FILL)["task"]
    assert not shared.ask("换成两个小时", {"disabled": True}).get("task")
    shared.new()
    for prompt in (
        "换成两个小时",
        "修改刚才的日志",
        "取消原任务 " + task["code"],
        "恢复原任务 " + task["code"],
    ):
        turn = shared.ask(prompt)
        assert not turn.get("task") and task["code"] not in turn["text"]
    assert shared.read_calls == 2 and not shared.write.created_payload


def test_material_change_does_not_replace_or_move_duplicate_guard(shared, monkeypatch):
    task = shared.ask(FILL)["task"]
    original = shared.read

    def changed(*args):
        page = original(*args)
        page["items"][0]["title"] = "仅测试材料变化"
        return page

    monkeypatch.setattr(shared.service.adapter, "invoke_capability", changed)
    result = shared.ask("换成两个小时")
    assert "材料" in result["text"] and "仅测试材料变化" not in result["text"]
    assert shared.ask("查看原任务 " + task["code"])["task"] == task
    assert shared.ask(FILL)["task"] == task
    assert not shared.write.created_payload


def test_adjacent_explicit_edit_can_name_one_of_two_logs(shared):
    first = shared.ask(FILL)["task"]
    second = shared.ask(FILL.replace("1 小时", "4 小时"))["task"]
    assert "多个" in shared.ask("换成两个小时")["text"]
    shared.ask("修改原任务 " + first["code"])
    edited = shared.ask("换成两个小时")["task"]
    assert first["taskId"] == edited["taskId"] and first["cardRevision"] != edited["cardRevision"]
    assert shared.ask("查看详情")["task"] == edited
    assert shared.ask("取消原任务 " + first["code"])["task"]["status"] == "canceled"
    assert "task" not in shared.ask("取消刚才的任务")
    assert shared.ask("查看原任务 " + second["code"])["task"] == second


def test_natural_continuation_cannot_consume_approved_interaction(shared):
    task = shared.ask(FILL)["task"]
    tasks.submit_input(shared, task["taskId"])
    shared.ask("继续原任务")
    tasks.approve(shared, task["taskId"])
    assert "仅查看" in shared.ask("继续刚才的日志")["text"]
    assert shared.write.created_payload is None
