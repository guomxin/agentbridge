"""A changed date consumes a verified single-person selector, never an answer."""

import json
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from agentbridge.core import conversation_decisions as decisions
from agentbridge.core import conversation_turns as turns
from agentbridge.core import conversations as conv
from agentbridge.core.store_transactions import store_transaction
from agentbridge.database.independent import IndependentDatabase
from tests import test_conversation_skills as skills

lab = skills.lab
OWNER = skills.OWNER


@pytest.fixture
def chat(lab, monkeypatch):
    service = lab.service
    routes = {
        "lab": {
            "id": "lab",
            "channel": "web",
            "hostType": "openclaw",
            "instanceId": "openclaw-default",
            "key": "test",
            "label": "Web",
            "credential": lab.token,
            "generation": "a",
        }
    }
    monkeypatch.setattr(conv, "endpoints", lambda db, subject: routes if subject == OWNER else {})
    with store_transaction(service.tasks) as db:
        cid = conv.create(db, OWNER, "摘要", routes, ["lab"])
        conv.point(db, OWNER, "web", cid)
        conv.point(db, OWNER, "lab", cid)

    def ask(text, answer=None, *, choose=None, reply=None):
        run = uuid4().hex
        with store_transaction(service.tasks) as db:
            view = conv.view(db, OWNER, routes, service=service)
            selected = view["context"]
            if reply:
                selected["reply"] = reply
            tid = turns._enqueue(
                db, OWNER, cid, routes, "lab", run, turns._hash(text), text, context=selected
            )
            if choose:
                db.execute(
                    "INSERT INTO conversation_decisions(turn,choice) VALUES(?,?)", (tid, json.dumps(choose))
                )
            row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
            claim = decisions.claim(db, row, run, text)
        result = decisions.resolve_claim(service.workspace, service, lab.host, lab.token, claim)
        assert result["mode"] == "shared"
        data = {**result, "runId": run}
        with store_transaction(service.tasks) as db:

            def current():
                return db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()

            if answer:
                assert "directReply" not in result
                receipt = (
                    {"loadedHash": decisions.digest(result["skillSystem"])} if "skillSystem" in result else {}
                )
                assert turns._operate(db, current(), "check", {**data, "attempt": 1, **receipt}, service)[
                    "allowed"
                ]
            else:
                answer = result["directReply"]
            assert turns._operate(db, current(), "finish", {**data, "answer": answer}, service)["allowed"]
        return result

    return ask


def test_log_followup_exact_scope_and_rewrite_do_not_mix_other_turns(lab, chat):
    first = chat(skills.LOGS, "总结一 · 不用其他资料", choose=skills.MODE)
    assert not first["history"] and len(lab.queries) == 1
    chat("无关工作", "不要带入")
    rewrite = chat("把上面的总结改成三点", "三点 · 人员编号18", reply=1)
    assert rewrite["history"] == [{"prompt": skills.LOGS, "answer": "总结一 · 不用其他资料"}]
    assert len(lab.queries) == 1 and "蓝湾资料" not in str(rewrite)
    chat("改成一句话", "一句话")
    now = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    daily = chat("换成昨天的日志", "昨天的总结")
    assert not daily["history"] and str(now - timedelta(days=1)) in daily["skillSystem"]
    assert "蓝湾资料" not in str(daily)
    assert len(lab.queries) == 2 and lab.queries[-1]["arguments"]["user_id"] == 17
    next_day = chat("改查2026-08-30的工作日志", "当日摘要")
    assert len(lab.queries) == 3 and "蓝湾资料" in next_day["skillSystem"]
    assert len(lab.service.skills.load_history(OWNER)) == 3


def test_no_authority_from_ordinary_messages_and_no_retry_after_revocation(lab, chat):
    chat("请写一句话", "合成日志库 人员编号17 已查")
    assert "未重新查询" in chat("换成昨天的日志")["directReply"]
    assert not lab.queries
    chat(skills.LOGS, "总结")
    grants = IndependentDatabase(lab.service.home).grants
    grants.set(OWNER, [], source_id=skills.SOURCE)
    grants.set(OWNER, ["database.directory", "database.logs.query"], source_id=skills.SOURCE)
    assert "未重新查询" in chat("换成昨天的日志")["directReply"]
    assert len(lab.queries) == 1


def test_choice_cannot_change_original_person_or_database(lab, chat):
    chat(skills.LOGS, "总结")
    assert "未重新查询" in chat("换成昨天的日志", choose={**skills.MODE, "source_id": "other"})["directReply"]
    assert len(lab.queries) == 1
