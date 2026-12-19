"""Long threads, exact source dependencies, budget cliffs and projection failures."""

import json
from hashlib import sha256

import pytest

from agentbridge.core import conversation_compaction as summary
from agentbridge.core import conversations
from tests import test_conversation_documents as docs

chat, projection, send = docs.chat, docs.projection, docs.send


def usage(chat, result):
    with chat.store._connect() as db:
        return json.loads(
            db.execute(
                "SELECT usage FROM conversation_turn_contexts WHERE turn=?", (result["turnId"],)
            ).fetchone()[0]
        )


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
