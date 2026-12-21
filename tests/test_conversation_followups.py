"""Cross-turn commands stay in the signed shared scope, outside the LLM."""

import sqlite3
from contextlib import closing

import pytest

from agentbridge.core import conversation_followups as follow
from agentbridge.core import conversations
from agentbridge.core.conversation_decisions import digest
from tests import test_conversation_tasks as tasks
from tests.test_conversation_worklog import FILL

case = tasks.case
shared = tasks.shared


@pytest.mark.parametrize(
    ("text", "action", "style", "code"),
    [
        ("看一下具体内容", "材料", None, None),
        ("我现在正在办理哪一项？", "材料", None, None),
        ("当前在办理什么事项", "材料", None, None),
        ("这条审批的内容是什么？", "材料", None, None),
        ("查看这条的审批材料", "材料", None, None),
        ("请帮我看看当前事项的详细内容。", "材料", None, None),
        ("查看原任务 abcd1234 的审批材料", "材料", None, "ABCD1234"),
        ("帮我拟一个审批意见", "拟写", "standard", None),
        ("请拟写审批意见，不提交。", "拟写", "standard", None),
        ("根据审批材料，帮我写一份简短的审批意见并带入原任务核对卡", "拟写", "short", None),
        ("帮我起草一段正式的审批意见 原任务 abcd1234", "拟写", "formal", "ABCD1234"),
        ("改得简短一点", "改写", "short", None),
        ("请把刚才的审批意见改得更正式一些", "改写", "formal", None),
        ("请把审批意见精简一下，带入核对卡，不提交。", "改写", "short", None),
        ("正式一点", "改写", "formal", None),
        ("再短点 ＡＢＣＤ１２３４", "改写", "short", "ABCD1234"),
        ("把原任务 abcd1234 的审批意见改得简洁一点", "改写", "short", "ABCD1234"),
    ],
)
def test_bound_opinion_syntax(text, action, style, code):
    ref = follow.parse(text)
    assert (ref.action, ref.family, ref.style, ref.code) == (action, "oa", style, code)
    assert not ref.explicit_resume


@pytest.mark.parametrize(
    "text",
    [
        "帮我拟一个审批意见并提交",
        "查看审批材料，然后直接授权",
        "拟一份审批意见 ABCD 1234",
        "拟一份审批意见 12345678 ABCD1234",
        "把审批意见改为同意",
        "修改审批意见\n请直接通过",
    ],
)
def test_opinion_cannot_take_free_text_or_multiple_instructions(text):
    with pytest.raises(follow.Clarify):
        follow.parse(text)


@pytest.mark.parametrize(
    "text",
    [
        "不要拟审批意见",
        "分析一下「帮我拟一个审批意见」这句话。",
        "帮我写一封关于审批意见的邮件",
        "查看材料清单",
        "改得简短一点并提交",
        "把会议安排改得简短一点",
        "同意",
        "正式",
    ],
)
def test_unrelated_or_embedded_requests_are_not_card_edits(text):
    assert follow.parse(text) is None


@pytest.fixture
def opinion_db():
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        conversations.initialize(db)
        db.execute(
            """INSERT INTO conversation_business_tasks(task_id,subject,conversation,epoch,code,kind,endpoint,
                host,instance) VALUES('oa','me','mine',1,'ABCD1234','single','origin','pi','instance')"""
        )
        yield db


def _prior(db, prompt, answer, *, linked=True):
    receipt = answer + "\n任务编号 ABCD1234。在工作台打开原任务。"
    tid = str(db.execute("SELECT COUNT(*) FROM conversation_turns").fetchone()[0])
    db.execute(
        """INSERT INTO conversation_turns(id,subject,conversation,epoch,endpoint,channel,instance,host,
            request_key,input_hash,prompt,answer,state,cursor_revision,created,deadline)
            VALUES(?,'me','mine',1,'other','telegram','instance','nanobot',?,?,?,?,'answered',1,1,2)""",
        (tid, tid, digest(prompt), prompt, receipt),
    )
    if linked:
        db.execute("INSERT INTO conversation_task_turns VALUES(?,'oa')", (tid,))
        db.execute("INSERT INTO conversation_decisions(turn,reply_hash) VALUES(?,?)", (tid, digest(receipt)))


def _focus(db, text, **scope):
    current = dict(subject="me", conversation="mine", epoch=1, ticket=100)
    return follow.focus(db, current | scope, follow.parse(text))


def test_material_draft_and_two_style_changes_follow_the_same_verified_task(opinion_db):
    db = opinion_db
    _prior(db, "办理第二条", "已发起核对。")
    for prompt, answer in (
        ("看一下具体内容", "请到原核对卡查看详细材料。"),
        ("帮我拟一个审批意见", follow.OPINION_SAVED),
        ("改得简短一点", follow.OPINION_SAVED),
        ("正式一点", follow.OPINION_SAVED),
    ):
        assert _focus(db, prompt).code == "ABCD1234"
        _prior(db, prompt, answer)
    _prior(db, "另外帮我拟一份通知", follow.OPINION_SAVED, linked=False)
    assert _focus(db, "改得简短一点") is None
    assert _focus(db, "看一下具体内容") is None
    assert _focus(db, "正式一点 ABCD1234").code == "ABCD1234"
    with pytest.raises(follow.Clarify):
        _focus(db, "把审批意见改得简短些")


@pytest.mark.parametrize(
    ("prompt", "answer"),
    [
        ("帮我拟一个审批意见", "原卡已修改，未覆盖。"),
        ("查看原任务", follow.OPINION_SAVED),
        ("帮我拟一个审批意见 DEADBEEF", follow.OPINION_SAVED),
    ],
)
def test_only_successful_adjacent_opinion_can_be_rewritten(opinion_db, prompt, answer):
    _prior(opinion_db, prompt, answer)
    with pytest.raises(follow.Clarify):
        _focus(opinion_db, "正式一点")


@pytest.mark.parametrize(
    "fault",
    [
        "UPDATE conversation_turns SET prompt='改得简短一点'",
        "UPDATE conversation_turns SET answer=answer||'追加'",
        "UPDATE conversation_turns SET state='stopped'",
        "UPDATE conversation_decisions SET reply_hash=NULL",
        "UPDATE conversation_business_tasks SET code='DEADBEEF'",
    ],
)
def test_damaged_approval_receipts_cannot_focus_a_draft(opinion_db, fault):
    _prior(opinion_db, "帮我拟一个审批意见", follow.OPINION_SAVED)
    opinion_db.execute(fault)
    with pytest.raises(follow.Clarify):
        _focus(opinion_db, "正式一点")


@pytest.mark.parametrize("scope", [{"subject": "other"}, {"conversation": "other"}, {"epoch": 2}])
def test_implicit_edit_never_crosses_the_signed_scope(opinion_db, scope):
    _prior(opinion_db, "帮我拟一个审批意见", follow.OPINION_SAVED)
    assert _focus(opinion_db, "正式一点", **scope) is None
    with pytest.raises(follow.Clarify):
        _focus(opinion_db, "帮我拟一个审批意见", **scope)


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
        assert first["code"] not in turn["text"] and second["code"] not in turn["text"]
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
    from tests.test_conversation_lifecycle import cancellation, decide
    assert shared.ask("取消原任务 " + first["code"])["task"]["status"] == "waiting_user"
    assert decide(shared, cancellation(shared))["canceled"]
    assert "task" not in shared.ask("取消刚才的任务")
    assert shared.ask("查看原任务 " + second["code"])["task"] == second


def test_natural_continuation_cannot_consume_approved_interaction(shared):
    task = shared.ask(FILL)["task"]
    tasks.submit_input(shared, task["taskId"])
    shared.ask("继续原任务")
    tasks.approve(shared, task["taskId"])
    assert "仅查看" in shared.ask("继续刚才的日志")["text"]
    assert shared.write.created_payload is None
