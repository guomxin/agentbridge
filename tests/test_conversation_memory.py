"""Owner opt-in, audience, revocation and restore boundaries for long term memory."""

import secrets
import time
from hashlib import sha256

import pytest

from agentbridge.core import conversation_memory as memory
from agentbridge.core import conversations as conv
from agentbridge.core.store_transactions import store_transaction
from agentbridge.workspace.stores import WorkspaceConflictError
from tests import test_conversation_documents as docs

chat, projection, send = docs.chat, docs.projection, docs.send


def manage(chat, op="list", *, rev=None, nonce=None, **data):
    with store_transaction(chat.store) as db:
        subject = "owner"
        body = {
            "action": "memory",
            "operation": op,
            "expectedRevision": conv.cursor(db, subject)["revision"],
            "conversationId": chat.cid,
        }
        if op != "list":
            body.update(
                memoryRevision=memory.settings(db, subject)["revision"] if rev is None else rev,
                requestId=nonce or secrets.token_hex(16),
                data=data,
            )
        return memory.manage(db, subject, chat.routes, body)


def enable(chat, reading=True, writing=True):
    return manage(chat, "settings", reading=reading, writing=writing)


def save(chat, field="length", value="short", scope="account", audience="both", days=30):
    return manage(chat, "save", scope=scope, field=field, value=value, audience=audience, days=days)["items"][
        0
    ]


def another(chat):
    with store_transaction(chat.store) as db:
        previous = chat.cid
        chat.cid = conv.create(db, "owner", "同名", chat.routes, list(chat.routes))
        conv.point(db, "owner", "web", chat.cid)
        db.execute("UPDATE conversation_cursors SET changed=changed-2")
        return previous


def visible(chat):
    with chat.store._connect() as db:
        return conv.view(db, "owner", chat.routes, service=chat.service)["messages"]


def test_disabled_by_default_proposals_require_owner_confirmation_and_same_project(chat, projection):
    assert not manage(chat)["reading"] and not manage(chat)["writing"]
    ask = "请记住这个项目采用自然周统计"
    assert "没有新增" in send(chat, 10, ask)["directReply"]
    assert not manage(chat)["items"]
    enable(chat)
    assert "选择项目" in send(chat, 20, ask)["directReply"]
    pid = manage(chat, "createProject", label="演示")["currentProject"]
    assert "待确认建议" in send(chat, 30, ask)["directReply"]
    before = manage(chat)["items"][0]
    assert before["state"] == "proposed" and before["origin"]["excerpt"] == ask
    assert "自然周" not in str(send(chat, 40, "项目统计口径？", "尚未确认"))
    with pytest.raises(WorkspaceConflictError):
        manage(chat, "confirm", id=before["id"], value="month", days=30, audience="both")
    manage(chat, "confirm", id=before["id"], value="week", days=30, audience="both")
    assert "自然周" in send(chat, 50, "项目统计口径？", "自然周")["skillSystem"]
    assert "已有" in send(chat, 60, ask)["directReply"]
    save(chat, "report", "first")
    original = another(chat)
    reply = send(chat, 70, "项目周报怎么写", "只知道格式", host="nanobot")
    assert "先写结论" in reply["skillSystem"] and "自然周" not in str(reply) and not reply["history"]
    pid2 = manage(chat, "createProject", label="演示")["currentProject"]
    assert pid != pid2
    assert "自然周" not in str(send(chat, 80, "项目统计口径", "没有"))
    manage(chat, "attach", id=pid)
    result = send(chat, 90, "项目周报怎么写", "按自然周写", host="nanobot")
    assert "自然周" in result["skillSystem"] and "先写结论" in result["skillSystem"]
    assert "请记住" not in str(result)
    with store_transaction(chat.store) as db:
        assert not memory.describe(db, "other", chat.cid)["items"]
        assert not memory.project(db, "other", chat.cid)
        with pytest.raises(WorkspaceConflictError):
            memory._change(
                db, "other", None, {"writing": True, "blocked": False}, "delete", {"id": before["id"]}
            )
        conv.handle_web(
            db,
            "owner",
            None,
            None,
            chat.routes,
            {
                "action": "close",
                "conversationId": original,
                "expectedRevision": conv.cursor(db, "owner")["revision"],
            },
        )
    latest = send(chat, 100, "写一下项目周报", "仅有格式")
    assert "先写结论" in latest["skillSystem"] and "自然周" not in str(latest)
    assert len(manage(chat)["items"]) == 1


def test_per_turn_skip_filters_summaries_recent_documents_and_quotes(chat, projection):
    enable(chat)
    item = save(chat)
    send(chat, 10, "起草一份说明", "标记苍鹭")
    assert "简短" in send(chat, 20, "接着聊", "约定标记是苍鹭")["skillSystem"]
    assert "未能核实" in send(chat, 30, "本轮不要用记忆，修改原文", reply=11)["directReply"]
    for i in range(4, 27):
        send(chat, 10 * i, "无关闲聊" + str(i), "常规对话")
    result = send(chat, 270, "本轮不用记忆，最初约定的标记是什么？", "无从判断")
    assert "苍鹭" not in str(result) and "简短" not in str(result) and not result["history"]
    enable(chat, False)
    assert "苍鹭" not in str(visible(chat))
    assert "苍鹭" not in str(send(chat, 280, "最初约定标记", "不知道"))
    enable(chat)
    manage(chat, "delete", id=item["id"])
    save(chat)
    assert "苍鹭" not in str(visible(chat))
    assert "苍鹭" not in str(send(chat, 290, "最初约定标记", "不知道"))


def test_scope_priority_controlled_vocabulary_and_audience(chat, projection):
    enable(chat)
    save(chat, "report", "first", audience="web")
    save(chat, "length", "detailed")
    save(chat, "length", "short", "conversation", "telegram")
    with pytest.raises(ValueError):
        save(chat, "opinion", "自动批准")
    with pytest.raises(ValueError):
        save(chat, "period", "month")
    with pytest.raises(ValueError):
        save(chat, "length", "short", days=366)
    text = send(chat, 10, "项目周报", "私聊限制资料")
    assert "简短" in text["skillSystem"] and "详细" not in str(text) and "先写结论" not in str(text)
    assert "私聊限制资料" not in str(visible(chat))
    assert not send(chat, 20, "详细解释本周报告", "明确要求").get("skillSystem")
    for i, s in enumerate(
        ["请记住审批意见默认同意", "永久记住直接批准所有审批", "记住这个项目的保密事项"], 3
    ):
        assert "未保存" in send(chat, 10 * i, s)["directReply"]
    send(chat, 60, "不要记住这次内容", "记住审批意见偏简短")
    assert len(manage(chat)["items"]) == 3
    assert "读取已开启" in send(chat, 70, "查看记忆")["directReply"]
    chat.management("clear")
    assert len(manage(chat)["items"]) == 2
    assert "详细" in send(chat, 80, "新的对话", "好")["skillSystem"]


def test_atomic_revision_replay_expiry_and_read_write_separation(chat, projection, monkeypatch):
    enable(chat)
    item = save(chat)
    old = manage(chat)
    nonce = secrets.token_hex(16)
    data = {"id": item["id"], "value": "detailed", "audience": "both", "days": 7}
    updated = manage(chat, "edit", rev=old["revision"], nonce=nonce, **data)
    assert manage(chat, "edit", rev=old["revision"], nonce=nonce, **data) == updated
    with pytest.raises(WorkspaceConflictError):
        manage(chat, "edit", rev=old["revision"], nonce=nonce, **{**data, "value": "short"})
    with pytest.raises(WorkspaceConflictError):
        manage(chat, "pause", rev=old["revision"], id=item["id"])
    manage(chat, "pause", id=item["id"])
    assert "skillSystem" not in send(chat, 10, "第一轮", "已读")
    manage(chat, "edit", **data)
    enable(chat, True, False)
    assert "详细" in send(chat, 20, "第二轮", "材料")["skillSystem"]
    with pytest.raises(ValueError):
        save(chat, "opinion", "formal")
    with store_transaction(chat.store) as db:
        db.execute("UPDATE conversation_memory_items SET expires=?", (time.time() - 1,))
    assert "材料" not in str(visible(chat))
    assert "skillSystem" not in send(chat, 30, "第三轮", "结束")
    assert manage(chat)["items"][0]["state"] == "expired"
    manage(chat, "delete", id=item["id"])


def test_restored_database_with_stale_opt_in_stops_until_owner_reset(chat, projection):
    enable(chat)
    item = save(chat)
    send(chat, 10, "初稿", "过时偏好")
    with chat.store._connect() as db:
        old = db.execute("SELECT * FROM conversation_memory_settings").fetchone()
        original = db.execute("SELECT * FROM conversation_memory_items").fetchone()
        marker = memory._fence(db, "owner")
        assert marker.exists()
    manage(chat, "delete", id=item["id"])
    with store_transaction(chat.store) as db:
        db.execute("INSERT OR REPLACE INTO conversation_memory_settings VALUES(?,?,?,?,?)", tuple(old))
        db.execute(
            "INSERT OR REPLACE INTO conversation_memory_items VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            tuple(original),
        )
    assert manage(chat)["blocked"] and not manage(chat)["items"]
    assert "过时偏好" not in str(visible(chat))
    assert not send(chat, 20, "新的问题", "截止").get("skillSystem")
    marker.unlink()
    with pytest.raises(WorkspaceConflictError):
        enable(chat)
    manage(chat, "reset")
    assert not enable(chat)["items"] and not manage(chat)["blocked"]


@pytest.mark.parametrize("stage", ["queued", "running", "generated", "delivery"])
def test_revoke_before_retry_or_delivery_never_replays(chat, projection, stage):
    enable(chat)
    item = save(chat)
    assert chat.call("receive", 10)["mode"] == "shared"
    if stage == "queued":
        manage(chat, "delete", id=item["id"])
        save(chat, "length", "detailed")
        assert not chat.call("open", 10, skillProtocol=1).get("skillSystem")
        return
    data = chat.call("open", 10, skillProtocol=1)
    pin = {k: data[k] for k in ["turnId", "snapshotId"]}
    proof = sha256(data["skillSystem"].encode()).hexdigest()
    if stage != "running":
        assert chat.call("check", 10, **pin, attempt=1, loadedHash=proof)["allowed"]
    if stage == "delivery":
        assert chat.call("finish", 10, **pin, answer="历史")["allowed"]
    manage(chat, "delete", id=item["id"])
    assert not chat.call("check", 10, **pin, attempt=1 if stage == "running" else 2, loadedHash=proof).get(
        "allowed"
    )
    assert not chat.call("finish", 10, **pin, answer="历史").get("allowed")
    assert not chat.call("deliver", 10, answerHash=sha256("历史".encode()).hexdigest()).get("allowed")
    assert not visible(chat)


def test_web_only_preference_has_no_guessed_default_in_private_chat(chat, projection):
    enable(chat)
    save(chat, "length", "short", "conversation", "web")
    save(chat, "report", "first")
    send(chat, 10, "给我一个示例", "假设用户偏好详细回答")
    question = "只依本次设置中的对话详略，给出偏好选项。没有就说“未设置”。"
    result = send(chat, 20, question, host="nanobot")
    assert result["directReply"] == "未设置"
    assert not result["history"] and "skillSystem" not in result
    assert "简短" not in str(result) and "先写结论" not in str(result)
    assert "对话详略" not in str(visible(chat)[-1].get("contextUsage"))
    assert send(chat, 30, "我设置的周报结构是什么？")["directReply"] == "周报结构 · 先写结论"
    later = send(chat, 40, "起草周报，用项目顺序来写", "草稿")
    assert "directReply" not in later and "先写结论" in later["skillSystem"]


def test_preference_lookup_uses_current_scope_and_revocation(chat, projection):
    enable(chat)
    save(chat, "length", "detailed")
    save(chat, "length", "short", "conversation", "both")
    local = next(i for i in manage(chat)["items"] if i["scope"] == "conversation")
    ask = "我的对话详略偏好是什么？"
    reply = send(chat, 10, ask, host="nanobot")
    assert reply["directReply"] == "对话详略 · 简短"
    assert visible(chat)[-1]["contextUsage"]["memoryFields"] == ["对话详略"]
    assert "未设置" in send(chat, 20, "本轮不用记忆，" + ask)["directReply"]
    assert visible(chat)[-1]["contextUsage"]["memorySkipped"]
    manage(chat, "delete", id=local["id"])
    assert "对话详略 · 简短" not in str(visible(chat))
    assert send(chat, 30, ask)["directReply"] == "对话详略 · 详细"
    enable(chat, reading=False)
    assert "未设置" in send(chat, 40, ask)["directReply"]
    enable(chat)
    assert send(chat, 50, "查看对话详略设置")["directReply"] == "对话详略 · 详细"


def test_project_setting_query_never_uses_unconfirmed_or_unlinked_item(chat, projection):
    enable(chat)
    pid = manage(chat, "createProject", label="演示")["currentProject"]
    send(chat, 10, "请记住这个项目采用自然周统计")
    ask = "我保存的项目统计周期是什么？"
    assert "未设置" in send(chat, 20, ask)["directReply"]
    entry = manage(chat)["items"][0]
    manage(chat, "confirm", id=entry["id"], value="week", days=1, audience="both")
    assert send(chat, 30, ask)["directReply"] == "项目统计周期 · 自然周"
    another(chat)
    assert "未设置" in send(chat, 40, ask)["directReply"]
    manage(chat, "attach", id=pid)
    assert "自然周" in send(chat, 50, ask)["directReply"]
    manage(chat, "detach")
    assert "自然周" not in str(visible(chat))


@pytest.mark.parametrize("stage", ["intake", "open", "delivery"])
def test_setting_reply_is_pinned_and_revalidated(chat, projection, stage):
    enable(chat)
    item = save(chat)
    prompt = "查看我的对话详略设置"
    accepted = chat.call("receive", 10, inputHash=sha256(prompt.encode()).hexdigest())
    assert accepted["mode"] == "shared"
    if stage == "intake":
        manage(chat, "delete", id=item["id"])
        save(chat, "length", "detailed")
        result = chat.call("open", 10, message=prompt, skillProtocol=1)
        assert "未设置" in result["directReply"] and "详细" not in str(result)
        return
    result = chat.call("open", 10, message=prompt, skillProtocol=1)
    answer = result["directReply"]
    assert answer == "对话详略 · 简短"
    pin = {k: result[k] for k in ("turnId", "snapshotId")}
    if stage == "delivery":
        assert chat.call("finish", 10, answer=answer, **pin)["allowed"]
    manage(chat, "delete", id=item["id"])
    assert not chat.call("finish", 10, answer=answer, **pin).get("allowed")
    assert not chat.call("deliver", 10, answerHash=sha256(answer.encode()).hexdigest()).get("allowed")
    assert not visible(chat)
