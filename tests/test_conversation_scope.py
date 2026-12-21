"""Paired, synthetic OA. A scope request must never reach an ordinary model."""
import json

import pytest

from tests import test_conversation_task_choices as cases

lab, shared_oa, chats = cases.lab, cases.shared_oa, cases.chats
QUERY = "查看OA待办"
ALL = "处理上面的所有补签申请"


def seed(lab):
    lab.oa.data["affairs"].clear()
    for i, kind in enumerate(["leave"] + ["missed_punch"] * 3 + ["weekly_report"] * 4, 1):
        lab.oa.add_affair(f"synthetic-{i}", profile=kind)


def test_web_and_telegram_scope(lab, shared_oa, chats):
    seed(lab)
    _, first = shared_oa(QUERY)
    cases.displayed(lab)
    web = shared_oa(ALL + "单")[0]
    cases.displayed(lab)
    second = chats(QUERY)
    assert second.task and second.task != first
    tg = chats(ALL).text
    for answer in (web, tg):
        assert "清单" in answer and "粘贴" not in answer
    with lab.service.tasks._connect() as db:
        reasons = [json.loads(row[0])["decision"]["reason"] for row in
                   db.execute("SELECT options FROM conversation_turn_contexts ORDER BY rowid")]
        assert reasons[::2] == ["pending_list"] * 2
        assert all(reason.startswith("pending_") for reason in reasons[1::2])
        assert not db.execute("SELECT 1 FROM conversation_pending WHERE profile!='query'").fetchone()
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
    assert not lab.oa.writes


@pytest.mark.parametrize("text", ["如何办理补签", "不要办理补签", "帮我处理一下这段文字", "解释“处理全部补签”",
                                  "除了第1 2条其他都办", "处理所有补签并提交", "处理全部补签？"])
def test_not_scope(text):
    from agentbridge.core.conversation_oa_selection import scope_request
    assert scope_request(text) is None


def test_scope_without_query(lab, shared_oa):
    assert "查询" in shared_oa(ALL)[0]
    assert not lab.oa.writes
