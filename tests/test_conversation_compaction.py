"""Long threads, exact source dependencies, budget cliffs and projection failures."""

import json
from hashlib import sha256

import pytest

from agentbridge.core import conversation_compaction as summary
from agentbridge.core import conversations
from tests import test_conversation_documents as docs
from tests import test_conversation_memory as memory

chat, projection, send = docs.chat, docs.projection, docs.send


def usage(chat, result):
    with chat.store._connect() as db:
        return json.loads(
            db.execute(
                "SELECT usage FROM conversation_turn_contexts WHERE turn=?", (result["turnId"],)
            ).fetchone()[0]
        )


def test_dense_projects_follow_the_user_correction_and_pending_issue_in_200_turns(chat, projection):
    original = "星桥项目北区二期联调交付截止日期约定为周三。"
    earlier = "星桥项目北区二期联调交付时间改为周四。"
    current = "更正星桥项目北区二期联调交付日为周五。"
    pending = "星桥项目对接人待确认。"
    facts = {
        1: original,
        9: "星桥项目例会日确定为周一。",
        20: earlier,
        100: pending,
        150: current,
        160: "不要记住这个约定，星桥项目交付日改为周日。",
        175: "星桥项目交付日改为周六吗？",
    }
    for n in range(1, 200):
        prompt = facts.get(n, f"过渡{n}")
        if 30 <= n < 65:
            prompt = f"星桥{n}项目北区二期联调交付截止日期已确定为下月{n % 28 + 1}日。"
        answer = "结论：更正星桥项目交付日为周六。" if n == 175 else "好"
        send(chat, n * 10, prompt, answer, host="pi" if n % 2 else "nanobot")
    now = send(chat, 2000, "星桥项目北区二期联调交付截止日期在哪天，还有什么待确认？", "现状", host="nanobot")
    stats = usage(chat, now)
    assert stats["compacted"] and stats["inputBytes"] <= stats["budgetBytes"]
    assert stats["summarySources"] == [200, 300]
    assert all(now["skillSystem"].count(text) == 1 for text in (current, pending))
    assert all(text not in str(now) for text in (original, earlier, "星桥30", "周日", "周六"))

    history = send(chat, 2010, "星桥项目北区二期联调交付日最初和现在分别是什么，按沿革列出。", "沿革")
    assert usage(chat, history)["summarySources"] == [2, 40, 300]
    text = history["skillSystem"]
    assert text.index(original) < text.index(earlier) < text.index(current)
    first = send(chat, 2020, "星桥项目北区二期联调交付日最初是什么？", "最初")
    assert usage(chat, first)["summarySources"] == [2]
    assert original in first["skillSystem"]
    quote = send(chat, 2030, "请仅引用这条原话", "原话", reply=11)
    assert quote["history"] == [{"prompt": original, "answer": "好"}]
    with chat.store._connect() as db:
        db.execute("UPDATE conversation_turns SET answer='已失效' WHERE ticket=150")
    assert not chat.call(
        "deliver", 2000, host="nanobot", answerHash=sha256("现状".encode()).hexdigest()
    ).get("allowed")
    assert current not in str(send(chat, 2040, "星桥项目北区二期联调交付日是哪天？", "请核实"))


def test_recent_user_correction_and_resolved_pending_item_override_older_summary(chat, projection):
    send(chat, 10, "星桥项目约定交付日为周三。", "好")
    send(chat, 20, "星桥项目对接人待确认。", "好")
    send(chat, 30, "新星桥项目对接人待确认。", "好")
    for n in range(4, 26):
        send(chat, n * 10, "过渡" + str(n), "好")
    send(chat, 260, "更正星桥项目交付时间为周五。星桥项目对接人已确定为小李。", "好")
    result = send(chat, 270, "请问星桥项目的交付日和对接人？", "答")
    assert "周五" in str(result["history"]) and "小李" in str(result["history"])
    assert not usage(chat, result)["summarySources"]
    assert "周三" not in str(result) and "待确认" not in str(result)


def test_project_comparison_and_followup_without_question_mark_do_not_replace_facts(chat, projection):
    for n, prompt in enumerate((
        "星桥项目交付日约定为周一。",
        "新星桥项目交付日约定为周二。",
        "更正星桥项目交付日为周三。",
        "星桥二期项目交付日约定为周四。",
        "假设星桥项目交付日改为周六。",
    ), 1):
        send(chat, n * 10, prompt, "好")
    for n in range(6, 27):
        send(chat, n * 10, "过渡" + str(n), "好")
    result = send(chat, 270, "请回忆星桥项目交付日的约定", "答复")
    assert usage(chat, result)["summarySources"] == [6]
    compared = send(chat, 280, "请比较星桥项目与新星桥项目的交付日。", "比较")
    assert usage(chat, compared)["summarySources"] == [4, 6]


def test_attached_project_defaults_ignore_similar_project_changes(chat, projection):
    memory.enable(chat)
    memory.manage(chat, "createProject", label="星桥项目")
    memory.save(chat, "period", "week", "project")
    send(chat, 10, "更正星桥二期项目的统计周期为自然月。", "好")
    for n in range(2, 23):
        send(chat, n * 10, "过渡" + str(n), "好")
    result = send(chat, 230, "项目统计周期如何约定？", "答复")
    assert "自然周" in result["skillSystem"] and "自然月" not in str(result)
    corrected = send(chat, 240, "更正当前项目统计周期为自然季度。", "已知悉")
    assert "自然周" not in str(corrected) and not usage(chat, corrected).get("memoryFields")
    assert "项目统计周期 · 自然周" == send(chat, 250, "我保存的项目统计周期是什么？")["directReply"]


def test_many_revisions_reserve_the_original_and_latest_even_when_both_are_short(chat, projection):
    send(chat, 10, "白鹭项目北区联调交付日是周一。", "好")
    for n in range(2, 30):
        send(chat, n * 10, f"白鹭项目北区联调交付截止日期更正为第{n}周。", "好")
    send(chat, 300, "更正白鹭项目北区联调交付日为周五。", "好")
    for n in range(31, 51):
        send(chat, n * 10, f"闲聊{n}", "好")
    result = send(chat, 510, "白鹭项目北区联调交付截止日期的沿革？", "沿革")
    sources = usage(chat, result)["summarySources"]
    assert len(sources) <= 24 and sources[0] == 2 and sources[-1] == 60


def test_corrections_override_only_the_matching_project_defaults_without_changing_memory(chat, projection):
    memory.enable(chat)
    memory.manage(chat, "createProject", label="星桥")
    memory.save(chat, "delivery", "3", "project")
    memory.save(chat, "weekday", "2", "project")
    memory.save(chat, "length", "short")
    update = "更正星桥项目交付日为周五。"
    first = send(chat, 10, update, "已知悉")
    assert "周三" not in str(first)
    # M04 records only fields used. A delivery correction does not ask for
    # the meeting day. The two-field questions below must still receive it.
    assert usage(chat, first)["memoryFields"] == ["对话详略"]
    assert "周二" not in str(first)
    for n in range(2, 26):
        if n in (2, 25):
            result = send(chat, n * 10, "星桥项目交付日和例会日分别是哪天？", "答复", host="nanobot")
            assert update in str(result) and "周二" in str(result) and "周三" not in str(result)
            assert set(usage(chat, result)["memoryFields"]) == {"对话详略", "项目例会日"}
        else:
            send(chat, n * 10, "过渡" + str(n), "好")
    other = send(chat, 260, "新星桥项目交付日是哪天？", "未知")
    assert usage(chat, other)["memoryFields"] == ["对话详略"]
    assert "周三" not in str(other["skillSystem"]) and "周五" not in str(other["skillSystem"])
    assert "项目交付日 · 周三" == send(chat, 270, "我保存的项目交付日是什么？")["directReply"]


def test_current_correction_before_a_question_only_masks_the_declared_field(chat, projection):
    memory.enable(chat)
    memory.manage(chat, "createProject", label="星桥")
    memory.save(chat, "delivery", "3", "project")
    memory.save(chat, "weekday", "2", "project")
    result = send(chat, 10, "更正星桥项目交付日为周五，例会日是哪天？", "答复")
    assert usage(chat, result)["memoryFields"] == ["项目例会日"]
    assert "周二" in result["skillSystem"] and "周三" not in result["skillSystem"]
    with chat.store._connect() as db:
        recorded = db.execute(
            """SELECT m.field FROM conversation_memory_sources s
               JOIN conversation_memory_items m ON m.id=s.item WHERE s.turn=?""",
            (result["turnId"],),
        )
        assert [r["field"] for r in recorded] == ["weekday"]


def test_200_turns_preserve_current_and_superseded_agreements_not_full_history(chat, projection):
    facts = {
        1: "最初约定蓝鹊项目按自然周，每周三交付。",
        21: "运输上限确定为二十箱。",
        100: "第二期代号为云杉。",
        150: "更正蓝鹊交付时间，改为周五，不再使用周三。",
        160: "不要记住这个临时约定，边界标记为紫鹭。",
    }
    full = 0
    for i in range(1, 200):
        prompt = facts.get(i, "闲聊" + str(i))
        send(chat, i * 10, prompt, "好" + "乐" * 48, host="pi" if i % 2 else "nanobot")
        full += summary.cost(prompt) + summary.cost("好" + "乐" * 48)
    result = send(
        chat, 2000, "最初和现在怎么约定的，运输上限和第二期代号是什么？", "有据可查", host="nanobot"
    )
    system = result["skillSystem"]
    assert all(system.count(facts[n]) == 1 for n in (1, 21, 100, 150))
    assert system.index(facts[1]) < system.index(facts[150]) and "紫鹭" not in str(result)
    assert len(result["history"]) == 20 and result["history"][-1]["prompt"] == "闲聊199"
    stats = usage(chat, result)
    assert stats["compacted"] and len(stats["summarySources"]) == 4
    assert stats["inputBytes"] < full and stats["inputBytes"] <= stats["budgetBytes"]
    with chat.store._connect() as db:
        recent = conversations.view(db, "owner", chat.routes, service=chat.service)
        assert recent["earlier"] == 101 and len(recent["messages"]) == 200
        assert recent["messages"][-1]["contextUsage"] == stats
        older = conversations.view(db, "owner", chat.routes, service=chat.service, before=recent["earlier"])
        assert not older.get("earlier") and older["messages"][0]["text"] == facts[1]
        assert older["context"]["seen"][0][0] == 1
        assert not conversations.view(db, "another", {}, service=chat.service, before=101)["messages"]
        data = db.execute("SELECT spans FROM conversation_summaries").fetchall()
        assert len(data) == 4 and "云杉" not in str([x[0] for x in data])
    original = send(chat, 2005, "请只按原话再说一次", "已说明", reply=11)
    assert original["history"] == [{"prompt": facts[1], "answer": "好" + "乐" * 48}]
    with chat.store._connect() as db:
        db.execute("UPDATE conversation_turns SET prompt='合成失效' WHERE ticket=1")
    assert not chat.call(
        "deliver", 2000, host="nanobot", answerHash=sha256("有据可查".encode()).hexdigest()
    ).get("allowed")
    fresh = send(chat, 2010, "回查项目约定", "已查")
    assert "自然周" not in str(fresh) and "有据可查" not in str(fresh)
    chat.management("clear")
    with chat.store._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_summaries").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_dependencies").fetchone()


@pytest.mark.parametrize("limit", [3200, 6000, 16000])
def test_input_limit_is_final_and_never_cuts_the_current_prompt(chat, projection, monkeypatch, limit):
    monkeypatch.setattr(summary, "INPUT_BYTES", limit)
    for i in range(1, 25):
        result = send(chat, 10 * i, "日常测试" + "汉字𠀀" * 30, "答复" * 40)
        data = usage(chat, result)
        assert data["inputBytes"] <= limit
        assert all(r["answer"] == "答复" * 40 for r in result["history"])
    text = "很长的必要原文" * 1300
    stopped = send(chat, 300, text)
    assert stopped["directReply"] == summary.TOO_LARGE
    assert not stopped["history"] and "skillSystem" not in stopped


def test_optional_extractor_failure_is_local_and_guarded_history_never_reappears(
    chat, projection, monkeypatch
):
    with monkeypatch.context() as mp:

        def reject(*args):
            raise TimeoutError()

        mp.setattr(summary, "_positions", reject)
        send(chat, 10, "项目约定为甲", "明白")
    send(chat, 20, "项目约定为乙", "好的")
    for i in range(3, 25):
        send(chat, i * 10, "过渡" + str(i), "无关")
    real = send(chat, 250, "回查项目约定", "结果")
    assert "项目约定为乙" in real["skillSystem"] and "项目约定为甲" not in str(real)
    projection["selection"] = {
        "skill": {"id": "review"}, "proof": {"binding_id": "record"}, "instructions": "限定专用范围", "clearHistory": True
    }
    isolated = send(chat, 260, "查看限定数据", "结果二")
    assert isolated["history"] == [] and "项目约定" not in str(isolated)
    projection["selection"] = {}
    with chat.store._connect() as db:
        db.execute("UPDATE conversation_summaries SET spans='[]'")
    assert "项目约定为乙" not in str(send(chat, 270, "回查项目约定", "无可用摘要"))


def test_reference_too_large_does_not_fall_through_to_recent_text(chat, projection, monkeypatch):
    send(chat, 10, "起草一份说明", "中文原稿" * 400)
    send(chat, 20, "另一条", "不要引用")
    monkeypatch.setattr(summary, "INPUT_BYTES", 3000)
    result = send(chat, 30, "把这一版缩短", reply=11)
    assert result["directReply"] == summary.TOO_LARGE
    assert len(docs.versions(chat)) == 1
