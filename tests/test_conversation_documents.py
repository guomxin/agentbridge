"""Exact source versioning and scoped Telegram replies across isolated host intakes."""

import time
from hashlib import sha256

from agentbridge.core import conversations as conv
from tests import test_conversation_turns as queue

chat, projection, _answer = queue.chat, queue.projection, queue._answer


def send(chat, n, prompt, answer=None, *, host="pi", reply=None, delivered=True, stamp=None):
    raw = sha256(prompt.encode()).hexdigest()
    assert (
        chat.call(
            "receive",
            n,
            host=host,
            inputHash=raw,
            receivedAt=stamp or int(time.time()) + 2,
            **({"replyTo": reply} if reply else {}),
        )["mode"]
        == "shared"
    )
    result = chat.call("open", n, host=host, message=prompt, skillProtocol=1)
    return finish(chat, n, result, answer, host=host, delivered=delivered)


def finish(chat, n, result, answer, *, host="pi", delivered=True):
    assert result["mode"] == "shared"
    pin = {k: result[k] for k in ("turnId", "snapshotId")}
    if answer is None:
        answer = result["directReply"]
        assert chat.call("finish", n, answer=answer, host=host, **pin)["allowed"]
    else:
        assert "directReply" not in result
        _answer(chat, n, result, pin, answer, host=host)
    if delivered:
        assert chat.call(
            "present",
            n,
            host=host,
            answerHash=sha256(answer.encode()).hexdigest(),
            complete=True,
            messageIds=[n + 1],
        )["allowed"]
    return result


def versions(chat):
    with chat.store._connect() as db:
        return [
            m["document"]
            for m in conv.view(db, "owner", chat.routes, service=chat.service)["messages"]
            if m.get("document")
        ]


def test_change_host_and_select_the_exact_root(chat, projection):
    send(chat, 10, "起草一份周报", "文稿 A")
    second = send(chat, 20, "把上一版缩成三点", "文稿 B", host="nanobot")
    assert [p["answer"] for p in second["history"]] == ["文稿 A"]
    third = send(chat, 30, "第二点补上日期", "文稿 C")
    assert [p["answer"] for p in third["history"]] == ["文稿 B"]
    root = send(chat, 40, "将最初版本改写成两点", "文稿 D", host="nanobot")
    assert [p["answer"] for p in root["history"]] == ["文稿 A"]
    listed = versions(chat)
    assert len({r["id"] for r in listed}) == 1
    assert [r["version"] for r in listed] == [1, 2, 3, 4]
    assert [r["state"] for r in listed] == ["previous"] * 3 + ["current"]
    restored = send(chat, 50, "撤回这次修改")
    assert restored["directReply"] == "文稿 A" and restored["history"] == []
    assert versions(chat)[-1]["version"] == 5


def test_telegram_quote_requires_a_matching_whole_receipt(chat, projection):
    send(chat, 10, "写一封邮件", "原文")
    send(chat, 20, "另一件事", "不应出现在引用中")
    actual = send(chat, 30, "加上说明", "新原文", reply=11)
    assert actual["history"] == [{"prompt": "写一封邮件", "answer": "原文"}]
    missing = send(chat, 40, "加上说明", reply=11, host="nanobot")
    assert "未能核实" in missing["directReply"]
    send(chat, 50, "另一件事", "未交付的回复", delivered=False)
    assert "未能核实" in send(chat, 60, "再改写", reply=51)["directReply"]
    assert "文稿" in send(chat, 70, "查看文稿版本")["directReply"]


def test_concurrent_rewrites_keep_both_versions_until_explicit_selection(chat, projection):
    send(chat, 10, "起草备忘", "A")
    for i in (20, 30):
        assert (
            chat.call("receive", i, inputHash=sha256("缩短上一版".encode()).hexdigest())["mode"] == "shared"
        )
    for i, answer in ((20, "B"), (30, "C")):
        result = chat.call("open", i, message="缩短上一版", skillProtocol=1)
        assert result["history"] == [{"prompt": "起草备忘", "answer": "A"}]
        finish(chat, i, result, answer)
    a, b, c = versions(chat)
    assert b["state"] == "current" and c["state"] == "alternative"
    assert "并行" in send(chat, 40, "修改上一版")["directReply"]
    assert "切回" in send(chat, 50, "切回文稿 " + a["id"] + " 第 3 版")["directReply"]
    edited = send(chat, 60, "缩短上一版", "D")
    assert [h["answer"] for h in edited["history"]] == ["C"]
    assert versions(chat)[-1]["state"] == "current"


def test_never_quote_a_revoked_version_or_reuse_a_cleared_reference(chat, projection):
    projection["selection"] = {
        "skill": {"id": "review"}, "proof": {"binding_id": "record"}, "instructions": "private", "clearHistory": True
    }
    send(chat, 10, "读取", "受限原文")
    projection["selection"] = {}
    send(chat, 20, "重写", "受限稿", reply=11)
    projection["granted"] = False
    assert versions(chat) == []
    assert "核实" in send(chat, 30, "修改", reply=21)["directReply"]
    chat.management("clear")
    with chat.store._connect() as db:
        for table in ("conversation_documents", "conversation_references"):
            assert db.execute("SELECT count(*) FROM " + table).fetchone()[0] == 0


def test_regular_text_can_be_kept_manually(chat, projection):
    send(chat, 10, "谈谈这个问题", "普通回复")
    assert not versions(chat)
    assert "已保留" in send(chat, 20, "保留为文稿", reply=11)["directReply"]
    assert len(versions(chat)) == 1
    assert send(chat, 30, "改短上一版", "短稿")["history"] == [{"prompt": "谈谈这个问题", "answer": "普通回复"}]
