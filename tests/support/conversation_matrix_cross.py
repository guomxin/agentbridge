"""Six by six isolated pending tasks. Pause at the trusted draft for every pair."""

import json
import re
import time

from tests.support.conversation_matrix import view
from tests.support.conversation_matrix_skills import dispatch


def _choose_private(suite, labels, source, a, b, previous, other):
    """Resolve ambiguity on each private transport, then change Bot for the operation."""
    bots = [name for name in labels if name.endswith("-telegram")]
    target = bots[(bots.index(source) + 1) % len(bots)]
    before = suite.task_ids()
    time.sleep(1.02 - time.time() % 1)
    _, menu = dispatch(suite.user, suite.bots, source, "继续刚才那个")
    assert "只定位" in menu and "补签" not in menu
    assert all(
        task["code"] not in menu and task["taskId"] not in menu for task in (a, b)
    )
    first, second = re.findall(r"选 (\d{4})$", menu, re.MULTILINE)
    assert first != second and before == suite.task_ids()
    # A has just been edited. Select the less recent B to rule out latest-task fallback.
    for other_bot in bots:
        if other_bot != source:
            time.sleep(1.02 - time.time() % 1)
            _, denied = dispatch(suite.user, suite.bots, other_bot, "选 " + second)
            assert "选择已失效" in denied and suite.task_ids() == before
            assert not view(suite.user)["messages"][-1].get("task")
            print("Rejected copied choice", source, other_bot)
    # A choice is valid only on the immediately following message.
    time.sleep(1.02 - time.time() % 1)
    _, new_menu = dispatch(suite.user, suite.bots, source, "选择事项")
    first, second = re.findall(r"选 (\d{4})$", new_menu, re.MULTILINE)
    suite.check_turn(source, "选 " + second, "single", original=b)
    suite.check_turn(target, "继续原任务", "single", original=b)
    for task, initial in ((a, previous), (b, other)):
        with suite.draft(task) as (_, _, current):
            assert all(
                current[key] == initial[key]
                for key in ("draftId", "revision", "values")
            )
        assert not suite.resumptions(task)
    print("Private choice and original task handoff", source, target)


def run_opinions(suite, labels):
    assert not suite.oa.data["affairs"] and suite.effects() == (0, 0)
    pairs = []
    for i, source in enumerate(labels):
        suite.create(f"原卡接续{i}")
        # Only the fixture owns these two temporary affairs. Use distinct,
        # stable source identities even though the visible titles are alike.
        keys = [str(9800011 + 10 * i + n) for n in range(2)]
        for key in keys:
            suite.oa.add_affair(key, profile="missed_punch")
        query = suite.check_turn(source, "查询我的 OA 待办", "query")
        assert query["status"] == "succeeded"
        listing = view(suite.user)["messages"][-1]["text"]
        first, second = re.findall(
            r"^第 (\d+) 项\s+.*补签申请单", listing, re.MULTILINE
        )
        a = suite.check_turn(source, f"办理第{first}项待办", "single")
        b = suite.check_turn(labels[(i + 1) % 6], f"办理第{second}项待办", "single")
        assert a["taskId"] != b["taskId"]
        with suite.draft(b) as (_, _, other):
            assert not other["values"]["opinion"]
        previous = None
        for j, target in enumerate(labels):
            located = suite.check_turn(
                target, f"回到刚才第{first}条", "single", original=a
            )
            assert located["cardRevision"] == a["cardRevision"]
            print("Located original row", source, target)
            # Explicitly pin A after B. Let a short, implicit revision follow
            # the observed receipt issued by each distinct source.
            suite.check_turn(
                source,
                "拟一版审批意见，提醒核对时间 原任务 " + a["code"],
                "single",
                original=a,
            )
            with suite.draft(a) as (_, _, start):
                assert start["ui"]["opinionBasis"]["style"] == "标准"
                assert "起止时间" in start["values"]["opinion"]
            if previous is not None:
                assert (
                    start["draftId"] == previous["draftId"]
                    and start["revision"] == previous["revision"] + 1
                )
            short = j % 2 == 0
            task = suite.check_turn(
                target,
                "改得简短一点" if short else "保留时间，改得正式些",
                "single",
                original=a,
            )
            assert (
                task["status"] == "waiting_user"
                and task["cardRevision"] == a["cardRevision"]
            )
            with suite.draft(a) as (_, _, previous):
                assert (
                    previous["draftId"] == start["draftId"]
                    and previous["revision"] == start["revision"] + 1
                )
                assert previous["ui"]["opinionBasis"]["style"] == (
                    "精简" if short else "正式"
                )
                assert (
                    "13:30" in previous["values"]["opinion"] and not previous["preview"]
                )
                assert previous["values"]["opinion"] not in json.dumps(
                    view(suite.user), ensure_ascii=False
                )
            with suite.draft(b) as (_, _, untouched):
                assert (
                    untouched["revision"] == other["revision"]
                    and not untouched["values"]["opinion"]
                )
            assert not suite.resumptions(a) and suite.effects() == (0, 0)
            pairs.append((source, target))
            print("Original card edited with sibling unchanged", source, target)
        if source.endswith("-telegram"):
            _choose_private(suite, labels, source, a, b, previous, other)
        result = suite.cancel_card(source, a)
        assert result["status"] == "canceled"
        for target in labels:
            result = suite.check_turn(
                target, "恢复原任务 " + a["code"], "single", original=a
            )
            assert result["status"] == "canceled" and not result["canRestore"]
            with suite.draft(b) as (_, _, untouched):
                assert all(
                    untouched[k] == other[k] for k in ("draftId", "revision", "values")
                )
            print("Canceled task did not resume", source, target)
        assert suite.cancel_card(source, b)["status"] == "canceled"
        for key in keys:
            del suite.oa.data["affairs"][key]
        suite.oa.persist()
    assert len(set(pairs)) == 36
    assert suite.effects() == (0, 0) and not view(suite.other)["messages"]
    with suite.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
        assert not db.execute("SELECT 1 FROM business_draft_decisions").fetchone()
    return pairs


def run_logs(suite, labels):
    """New log on each origin, committed only to a synthetic draft. Never authorize."""
    pairs = []
    before = suite.effects()
    for i, source in enumerate(labels):
        suite.create(f"工时范围{i}")
        day = f"2026-08-{10 + i}"
        task = suite.check_turn(
            source,
            f"把我在 {day} 的 OA 已办和已发填成 1 小时工作日志，先给我填写卡核对，不提交。",
            "fill",
        )
        assert sorted(suite.oa.history[-2:]) == [
            ("getDoneList", day),
            ("getSentList", day),
        ]
        with suite.draft(task) as (_, _, state):
            assert (
                state["values"]["log_date"] == day
                and float(state["values"]["hours"]) == 1
            )
            assert all(
                t in state["values"]["content"]
                for t in ("合成联调验收", "合成回归安排")
            )
        previous = task
        for j, target in enumerate(labels):
            selected = suite.check_turn(
                target, "查看原任务 " + task["code"], "fill", original=task
            )
            assert (
                selected["canModify"]
                and selected["cardRevision"] == previous["cardRevision"]
            )
            edited = suite.check_turn(
                target, f"工时改为{j + 2}小时", "fill", original=task
            )
            assert edited["cardRevision"] != selected["cardRevision"]
            previous = edited
            with suite.draft(edited) as (_, _, updated):
                values = updated["values"]
                assert values["log_date"] == day and float(values["hours"]) == j + 2
                assert values["content"] == state["values"]["content"]
            assert not suite.resumptions(task) and suite.effects() == before
            print("Retained log day and material", source, target)
        with suite.draft(task) as (client, url, draft):
            saved = (
                client.post(
                    url + "/draft/values",
                    json={
                        "expectedRevision": draft["revision"],
                        "values": {**draft["values"], "content": "本人修改的合成材料"},
                    },
                )
                .raise_for_status()
                .json()
            )
        for target in labels:
            current_task = suite.check_turn(
                target, "查看原任务 " + task["code"], "fill", original=task
            )
            assert current_task["cardRevision"] == previous["cardRevision"]
            if target.endswith("telegram"):
                time.sleep(1.02 - time.time() % 1)
            prior = suite.task_ids()
            _, reply = dispatch(suite.user, suite.bots, target, "工时改为2小时")
            assert (
                "未替换原卡" in reply
                and suite.task_ids() == prior
                and suite.effects() == before
            )
            with suite.draft(task) as (_, _, current):
                assert all(
                    saved[k] == current[k] for k in ("draftId", "revision", "values")
                )
            print("Preserved changed material", source, target)
        assert suite.cancel_card(source, task)["status"] == "canceled"
        for target in labels:
            prior = suite.task_ids()
            _, reply = dispatch(
                suite.user, suite.bots, target, "把日志 " + task["code"] + " 改为三小时"
            )
            assert reply and "已修改" not in reply
            assert suite.task_ids() == prior and suite.effects() == before
            current = suite.check_turn(
                target, "查看原任务 " + task["code"], "fill", original=task
            )
            assert current["status"] == "canceled" and not current["canModify"]
            pairs.append((source, target))
            print("Inactive log change refused", source, target)
    assert len(set(pairs)) == 36
    return pairs
