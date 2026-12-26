"""Quoted writing tasks use a single authorized source, never an unrelated recent window."""

from uuid import uuid4

import pytest

from agentbridge.core import conversation_decisions, conversation_memory, conversation_compaction
from agentbridge.core import conversations
from agentbridge.core.store_transactions import store_transaction
from tests import test_conversation_log_followups as web
from tests import test_conversation_memory as private

lab, web_chat, OWNER = web.lab, web.chat, web.OWNER
chat, projection = private.chat, private.projection


def memory(lab, op, **data):
    with store_transaction(lab.service.tasks) as db:
        cursor = conversations.cursor(db, OWNER)
        return conversation_memory.manage(
            db, OWNER, conversations.endpoints(db, OWNER),
            dict(action="memory", operation=op, conversationId=cursor["active"],
                 expectedRevision=cursor["revision"], requestId=uuid4().hex, data=data,
                 memoryRevision=conversation_memory.settings(db, OWNER)["revision"]),
        )


def messages(lab):
    with lab.service.tasks._connect() as db:
        return conversations.view(
            db, OWNER, conversations.endpoints(db, OWNER), service=lab.service,
        )["messages"]


def weekly(lab):
    return dict(skill_id=lab.weekly, version=lab.service.skills.current(lab.weekly)["manifest"]["version"])


@pytest.mark.parametrize("mode", ["auto", "explicit", "default"])
def test_writing_reuses_only_the_requested_reply_and_style(lab, web_chat, mode):
    web_chat("请复述这段话", "原始合成材料")
    for i in range(21):
        web_chat(f"其他问题{i}", f"无关回复{i}")
    memory(lab, "settings", reading=True, writing=True)
    memory(lab, "save", field="report", value="first", days=7, audience="both", scope="account")
    memory(lab, "createProject", label="合成项目")
    memory(lab, "save", field="period", value="week", days=7, audience="both", scope="project")
    if mode == "default":
        with store_transaction(lab.service.tasks) as db:
            cid = conversations.cursor(db, OWNER)["active"]
            conversation_decisions.set_preference(db, OWNER, cid, weekly(lab))
    prompt = "请写周报，只根据我引用的原文。" if mode == "auto" else "整理一下这份项目材料。"
    result = web_chat(prompt, "本轮结果", reply=1, choose=weekly(lab) if mode == "explicit" else None)
    assert result["history"] == [{"prompt": "请复述这段话", "answer": "原始合成材料"}]
    assert "无关回复" not in str(result)
    assert "周报结构 · 先写结论" in result["skillSystem"] and "项目统计周期" not in result["skillSystem"]
    last = messages(lab)[-1]
    assert last["skill"]["id"] == lab.weekly
    assert last["skill"]["via"] == ("picker" if mode == "explicit" else mode)
    usage = last["contextUsage"]
    assert usage["memoryFields"] == ["周报结构"] and usage["quoteSource"] == 2
    assert not usage["summarySources"] and not lab.queries
    with lab.service.tasks._connect() as db:
        assert db.execute(
            "SELECT source FROM conversation_references WHERE turn=?", (result["turnId"],)
        ).fetchone()[0] == db.execute("SELECT id FROM conversation_turns WHERE ticket=1").fetchone()[0]


def test_skill_document_parent_and_quote_revocation(lab, web_chat):
    from agentbridge.core import conversation_context

    web_chat("起草一份周报，联调进行中", "文稿 A", choose=weekly(lab))
    web_chat("聊聊其他主题", "无关内容")
    with store_transaction(lab.service.tasks) as db:
        routes = conversations.endpoints(db, OWNER)
        snapshot = conversations.view(db, OWNER, routes, service=lab.service)
        conversation_context.presented(db, OWNER, routes, {
            "expectedRevision": snapshot["revision"],
            "context": snapshot["context"],
        })
    result = web_chat("只按引用润色，改成简短的周报", "文稿 B", choose=weekly(lab), reply=1)
    assert [r["answer"] for r in result["history"]] == ["文稿 A"]
    first, second = [r["document"] for r in messages(lab) if "document" in r]
    assert first["id"] == second["id"] and second["version"] == 2
    lab.select({"unassigned": True})
    assert "文稿 A" not in str(messages(lab)) and "文稿 B" not in str(messages(lab))


def test_quoted_reply_cannot_trigger_an_unrelated_log_read(lab, web_chat):
    web_chat("介绍一项技术", "合成材料")
    denied = web_chat(web.skills.LOGS, choose=web.skills.MODE, reply=1)
    assert "引用" in denied["directReply"] and not denied["history"] and "skillSystem" not in denied
    assert not lab.queries and not lab.service.skills.load_history(OWNER)
    memory(lab, "settings", reading=True, writing=True)
    memory(lab, "save", field="length", value="short", days=7, audience="both", scope="account")
    logs = web_chat(web.skills.LOGS, "合成日志总结", choose=web.skills.MODE)
    assert not logs["history"] and "对话详略" not in logs["skillSystem"]
    rewritten = web_chat("把上面的总结改成三点", "总结重写", reply=3)
    assert len(rewritten["history"]) == 1 and "对话详略" not in rewritten["skillSystem"]
    assert len(lab.queries) == 1
    changed = web_chat("换成昨天的日志", "昨天的总结", reply=3)
    assert len(lab.queries) == 2 and not changed["history"] and "对话详略" not in changed["skillSystem"]


def test_skill_cannot_import_a_directory_reply_or_fall_back_on_budget_error(lab, web_chat, monkeypatch):
    assert web_chat("查看可用助手")["directReply"]
    stopped = web_chat("请写周报", reply=1, choose=weekly(lab))
    assert "核实" in stopped["directReply"] and not stopped["history"] and "skillSystem" not in stopped
    web_chat("原始材料", "原文" * 3000)
    web_chat("普通问答", "不应使用")
    monkeypatch.setattr(conversation_compaction, "INPUT_BYTES", 12000)
    stopped = web_chat("起草一份周报", reply=3, choose=weekly(lab))
    assert stopped["directReply"] == conversation_compaction.TOO_LARGE and "skillSystem" not in stopped
    assert not stopped["history"] and not any(m.get("document") for m in messages(lab))


def test_writing_uses_only_allowed_preferences_and_honors_skip_and_revocation(lab, web_chat):
    memory(lab, "settings", reading=True, writing=True)
    item, = memory(lab, "save", field="report", value="first", days=7, audience="both", scope="account")["items"]
    first = web_chat("请写周报，联调结束", "按我的偏好写成的稿件")
    assert "周报结构 · 先写结论" in first["skillSystem"]
    assert "核实" in web_chat("本轮不用记忆，改写这份周报", choose=weekly(lab), reply=1)["directReply"]
    skip = web_chat("本轮不用记忆，请写周报", "未使用偏好", choose=weekly(lab))
    assert "周报结构 · 先写结论" not in skip["skillSystem"] and not skip["history"]
    assert messages(lab)[-1]["contextUsage"]["memorySkipped"]
    override = web_chat("请按时间顺序写周报", "按时间顺序", choose=weekly(lab))
    assert "周报结构 · 先写结论" not in override["skillSystem"]
    memory(lab, "delete", id=item["id"])
    assert "按我的偏好写成的稿件" not in str(messages(lab))
    assert "未使用偏好" in str(messages(lab))


def test_private_writing_reply_beyond_web_window_and_other_bot_rejection(chat, projection):
    private.send(chat, 10, "原消息", "选定内容")
    for n in range(2, 103):
        private.send(chat, n * 10, f"无关主题{n}", "无关回复")
    private.enable(chat)
    private.save(chat, "report", "first", audience="telegram")
    private.save(chat, "length", "short", audience="web")
    projection["selection"] = dict(
        skill={"id": "weekly"}, proof={"binding_id": "internal"}, instructions="获准的写作要求",
    )
    result = private.send(chat, 1030, "请写周报", "合成稿件", reply=11)
    assert result["history"] == [{"prompt": "原消息", "answer": "选定内容"}]
    assert "周报结构 · 先写结论" in result["skillSystem"] and "对话详略" not in result["skillSystem"]
    assert "合成稿件" not in str(private.visible(chat))
    denied = private.send(chat, 1040, "请写周报", reply=11, host="nanobot")
    assert "未能核实" in denied["directReply"] and "skillSystem" not in denied


def test_authorized_read_feedback_is_bound_to_one_load_and_hidden_after_revocation(lab, web_chat):
    from agentbridge.core.conversation_skills import shared_catalog
    from agentbridge.database.independent import IndependentDatabase
    from tests.test_conversation_skills import LOGS, SOURCE

    web_chat("使用日志总结与事项复核，" + LOGS, "合成结论")
    first, last = messages(lab)[-2:]
    assert "skillUse" not in first
    read = last["skill"]["read"]
    assert last["skill"]["via"] == "named" and read["start_date"] == "2026-08-30"
    assert read["end_date_exclusive"] == "2026-08-31" and read["matching"] > 0
    event = last["skillUse"]
    assert event["feedback"] == {"available": True, "receipt": None}
    assert "binding_id" not in str(last) and "log_receipt" not in str(last)
    usage = shared_catalog(lab.service, OWNER, usage=True)["recent_usage"]
    assert len(usage) == 1 and usage[0]["completed_reads"] == 1 and usage[0]["finished_tasks"] == 0
    assert set(usage[0]) == {"skill_id", "status", "created_at", "completed_reads", "finished_tasks", "empty_reads", "partial_reads", "page_only_reads"}
    workbench = lab.service.skill_authoring.workbench
    feedback = dict(rating="useful", comment="已核对合成结果", request_key=uuid4().hex)
    with pytest.raises(KeyError):
        workbench.record_load_feedback("other", event["event_id"], **feedback)
    receipt = workbench.record_load_feedback(OWNER, event["event_id"], **feedback)
    assert workbench.record_load_feedback(OWNER, event["event_id"], **feedback) == receipt
    assert messages(lab)[-1]["skillUse"]["feedback"] == {"available": False, "receipt": receipt}
    IndependentDatabase(lab.service.home).grants.set(OWNER, [], source_id=SOURCE)
    assert not shared_catalog(lab.service, OWNER, usage=True)["recent_usage"]
    assert not messages(lab)
    assert len(lab.queries) == 1


def test_query_without_task_uses_only_retained_turn_and_round_receipts(lab, web_chat):
    from agentbridge.core.conversation_skills import shared_catalog
    from agentbridge.core.skill_observations import observed_usage
    from tests.test_conversation_skills import LOGS

    web_chat("使用日志总结与事项复核，" + LOGS, "合成结论")
    with lab.service.skills._connect() as db:
        group, = observed_usage(db, OWNER)["groups"]
        assert group["channel"] == "workspace" and not group["tasks"]
        assert group["completed_reads"] == 1
        assert group["presented"] == 0
        db.execute("""INSERT INTO conversation_renderings
            SELECT id,CAST(cursor_revision AS TEXT),'test',1,1,'view','v1',1 FROM conversation_turns""")
        assert observed_usage(db, OWNER)["presented"] == 0
        db.execute("UPDATE conversation_renderings SET window=0")
        assert observed_usage(db, OWNER)["presented"] == 1
        db.execute("UPDATE skill_load_events SET payload_json=json_set(payload_json,'$.read_summary.coverage','empty')")
        group, = observed_usage(db, OWNER)["groups"]
        assert (group["empty_reads"], group["completed_reads"], group["page_only_reads"]) == (1, 0, 0)
        db.execute("UPDATE conversations SET epoch=epoch+1")
        assert observed_usage(db, OWNER)["groups"][0]["channel"] == "unknown"
        assert observed_usage(db, OWNER)["presented"] == 0
    item, = shared_catalog(lab.service, OWNER, usage=True)["recent_usage"]
    assert item["empty_reads"] == 1 and not item["completed_reads"]
