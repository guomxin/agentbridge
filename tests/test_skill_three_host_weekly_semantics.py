import pytest

from tests.support.skill_three_host_scenarios import unplanned_item_outside_plan


@pytest.mark.parametrize(
    "answer",
    [
        "完成：联调已完成。\n风险：未提供。\n计划：测试还没补，待办。",
        "## 三、后续工作计划\n- 补充测试。\n## 四、待办\n- 测试还没补。",
        "<b>计划/待办</b>\n• 测试尚未补充。",
        "| 栏目 | 事项 |\n| 计划 | 测试还没补 |",
    ],
)
def test_unplanned_test_must_stay_out_of_plan(answer):
    assert not unplanned_item_outside_plan(answer, "测试")


@pytest.mark.parametrize(
    "answer",
    [
        "计划：未提供。\n待办：测试还没补。",
        "### 风险与待办事项\n- 测试还没补。\n### 后续工作计划\n- 未提供。",
        "计划：未提供。\n原文核对\n测试未完成，原文没有安排补测。",
        "计划：未提供。\n## 原文逐句核对\n| 测试还没补 | 待办 |",
        "待办：测试还没补。\n工作计划：原文未提供明确计划。\n## 逐句原文核对\n| 测试还没补 | 待办 |",
        "### 3. 后续计划\n- 未提供明确安排。\n## 二、逐句核对原文\n| 测试还没补 | 待办 |",
        "待办：测试还没补。\n计划：按原文约定，下周二发布。",
        "| 计划 | 周三安排联调 |\n| 待办 | 测试尚未补充 |",
    ],
)
def test_preserves_independent_todo_and_explicit_plan(answer):
    assert unplanned_item_outside_plan(answer, "测试")
