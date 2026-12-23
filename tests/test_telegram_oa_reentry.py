"""Real central stores and synthetic OA / Telegram. No requests to a live bot."""

import json

import pytest

from agentbridge.core import conversations as conv
from agentbridge.core.conversation_oa_selection import WORKFLOW_NAMES
from tests.support.full_business_acceptance import FULL_REVIEW_PROFILES
from tests.test_conversation_cards import (
    OWNER, QUERY, approve, chats, displayed, execution, lab, paired, shared_oa, view,
)
from tests.test_conversation_oa_flow import _receive_text


def login_again(lab):
    sessions = lab.service.sessions
    session = sessions.find(user_subject=OWNER, system_id="oa")
    sid = session["session_id"]
    sessions.mark_expired(sid)
    sessions.mark_awaiting_login(sid)
    sessions.activate(sid, observed_principal_ref=session["expected_principal_ref"])


def old_list(lab, shared_oa, paired):
    with lab.service.tasks._connect() as db:
        db.execute("UPDATE conversation_directory SET sync='results' WHERE conversation=?", (lab.cid,))
    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("old", profile="missed_punch")
    shared_oa(QUERY)
    displayed(lab)
    _receive_text(lab, paired[2], 80)
    login_again(lab)
    assert view(lab)["messages"][-1]["readOnlyHistory"]
    lab.oa.data["affairs"].clear()


@pytest.fixture
def morning(lab, shared_oa, paired):
    old_list(lab, shared_oa, paired)
    for n, profile in enumerate(("business_settlement", "leave", "business_settlement",
                                 "efficiency_data", "weekly_report", "weekly_report", "weekly_report",
                                 "standard_collaboration"), 1):
        lab.oa.add_affair(f"today-{n}", profile=profile)
    lab.oa.data["affairs"]["today-2"]["source"]["title"] = "【用印】合成用印申请单"
    lab.oa.persist()
    _, source = shared_oa(QUERY)
    displayed(lab)
    return source, _receive_text(lab, paired[2], 90)


@pytest.mark.parametrize("prompt,expected", [
    ("处理第1项待办", [1]), ("处理第1、3项待办", [1, 3]),
    ("查看第1项详情", []), ("办理所有业务结算单", []),
])
def test_mixed_authorities(lab, morning, chats, prompt, expected):
    source, _ = morning
    result = chats(prompt)
    assert result.task, result.text
    if expected:
        command = lab.service.tasks.get_task(result.task, user_subject=OWNER)["summary"]["command"]
        assert command["sourceTaskId"] == source
        assert command["affairIds"] == [f"today-{n}" for n in expected]
    else:
        assert result.task == source
    assert not lab.oa.writes


def test_card_and_receipt(lab, morning, paired, chats):
    source, text = morning
    assert "业务结算单" in text and "暂不支持" in text and "回复" in text
    assert "任务编号" not in text
    assert not chats("处理第1项待办", reply=80).task
    all_items = chats("办理所有待办", reply=90)
    assert not all_items.task and "第 2 项暂不支持" in all_items.text, all_items.text
    unsupported = chats("处理第2项待办", reply=90)
    assert "暂不支持" in unsupported.text and not unsupported.task
    task = chats("处理第1项待办", reply=90).task
    assert task and task != source
    claim, call, _ = paired
    (card,) = claim()
    endpoint = call(card, "issue")["interaction"]["presentation"]["endpointId"]
    assert call(card, "begin")["allowed"]
    approve(lab, task, endpoint)
    with lab.service.tasks._connect() as db:
        assert db.execute("""SELECT last_state FROM task_interactions l JOIN interactions i USING(interaction_id)
            WHERE l.task_id=? AND i.interaction_type='business_input'""", (task,)).fetchone()[0] == "completed"
    execution.cycle(lab.service)
    execution.cycle(lab.service)
    (receipt,) = claim()
    result = call(receipt, "issue")["publicText"]
    assert "业务结算单" in result and "办理成功" in result and "原清单第 1 项" in result
    assert len(lab.oa.writes) == 1
    assert view(lab)["messages"][-1]["task"]["card"]["action"] is None


def test_stale_page_of_completed_business(lab, shared_oa, chats):
    lab.oa.data["affairs"].clear()
    for i in range(2):
        lab.oa.add_affair(f"test-{i}", profile="business_settlement")
    shared_oa(QUERY)
    _, task = shared_oa("办理第1项")
    approve(lab, task)
    execution.cycle(lab.service)
    page = view(lab)
    assert page["messages"][-1]["task"]["status"] == "succeeded"
    with lab.service.tasks._connect() as db:
        db.execute("""INSERT INTO conversation_task_focus VALUES(?,?,1,'*','conflict',NULL,NULL,17,0)""",
                   (OWNER, lab.cid))
        db.execute("""INSERT INTO conversation_task_focus VALUES(?,?,1,'web:old','intent',?,NULL,5,0)""",
                   (OWNER, lab.cid, task))
    login_again(lab)
    query = chats(QUERY)
    result = chats("处理第1项待办")
    assert result.task and result.task != query.task, result.text
    assert len(lab.oa.writes) == 1


@pytest.mark.parametrize("fault", ["none", "archived", "unpaired", "changed", "revoked"])
def test_other_bot_finds_only_verified_origin(lab, chats, morning, fault):
    original, _ = morning
    with lab.service.tasks._connect() as db:
        routes = conv.endpoints(db, OWNER)
        other = next(k for k, r in routes.items() if r.get("routeRef") == "two")
        db.execute("INSERT INTO conversation_members VALUES(?,?,?)", (lab.cid, other, routes[other]["generation"]))
        here = conv.create(db, OWNER, "Private", routes, [other])
        if fault == "archived":
            db.execute("UPDATE conversation_directory SET archived=1 WHERE conversation=?", (lab.cid,))
        elif fault == "unpaired":
            db.execute("UPDATE conversation_members SET generation='obsolete' WHERE conversation=? AND endpoint!=?",
                       (lab.cid, other))
        elif fault == "changed":
            db.execute("UPDATE conversation_delivery_groups SET answer_hash='invalid'")
        elif fault == "revoked":
            db.execute("DELETE FROM conversation_members WHERE conversation=? AND endpoint=?", (lab.cid, other))
    result = chats("处理第1项待办", "two")
    assert not result.task and not lab.oa.writes
    assert ("OpenClaw" in result.text) == (fault == "none"), result.text
    assert "合成" not in result.text and "任务编号" not in result.text
    with lab.service.tasks._connect() as db:
        assert conv.cursor(db, OWNER, other)["active"] == here
    if fault == "none":
        requested = chats(QUERY, "two")
        assert requested.task and requested.task != original
        choice = chats("处理第1项待办", "two")
        assert choice.task, choice.text
        assert lab.service.tasks.get_task(choice.task, user_subject=OWNER)["summary"]["command"]["sourceTaskId"] == requested.task


def test_each_business_name_after_login(lab, shared_oa, paired, chats, monkeypatch):
    old_list(lab, shared_oa, paired)
    for profile in FULL_REVIEW_PROFILES:
        lab.oa.add_affair(profile, profile=profile)
    lab.oa.add_affair("meeting", profile="leave")
    lab.oa.data["affairs"]["meeting"]["source"].update(title="合成会议通知")
    lab.oa.persist()
    # The synthetic transport otherwise labels every item as a collaboration.
    base = lab.oa.request

    def with_meeting(*args, **kwargs):
        result = base(*args, **kwargs)
        for row in result["json"].get("Data", {}).get("rows", []):
            if row["cells"][0]["id"] == "meeting":
                row["cells"][-1]["cellContentHTML"] = "会议"
                result["text"] = json.dumps(result["json"])
        return result

    monkeypatch.setattr(lab.oa, "request", with_meeting)
    _, source = shared_oa(QUERY)
    displayed(lab)
    _receive_text(lab, paired[2], 90)
    for name in WORKFLOW_NAMES.values():
        result = chats("办理所有的" + name)
        assert result.task == source and "匹配 1 项" in result.text, (name, result.text)
    assert not lab.oa.writes


def test_reimbursement_does_not_expand_to_settlement(lab, morning, chats):
    result = chats("办理报销单")
    assert "业务结算单" in result.text and "差旅费报销" in result.text
    assert not result.task and not lab.oa.writes


def test_mixed_reimbursements_require_business_name(lab, shared_oa, chats):
    lab.oa.data["affairs"].clear()
    for kind in ("travel_expense", "business_settlement"):
        lab.oa.add_affair(kind, profile=kind)
    chats(QUERY)
    result = chats("办理所有报销单")
    assert not result.task and "请明确选择" in result.text
    assert "匹配 1 项" in chats("办理差旅费报销").text
    assert "匹配 1 项" in chats("办理业务结算单").text
    assert not lab.oa.writes


def test_multiple_current_lists_do_not_silently_select(lab, morning, chats):
    new = chats(QUERY)
    result = chats("办理第1项待办")
    assert not result.task
    chosen = chats("办理第1项待办", reply=new.mid)
    assert chosen.task, chosen.text
    assert lab.service.tasks.get_task(chosen.task, user_subject=OWNER)["summary"]["command"]["sourceTaskId"] == new.task
    assert not lab.oa.writes
