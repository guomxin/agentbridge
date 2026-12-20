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


@pytest.mark.parametrize("question", ["那昨天呢？", "换成昨天", "昨天的呢", "再核实一下", "改查2026-09-01"])
def test_refresh_and_rewrite_do_not_leak_previous_material(lab, chat, question):
    chat(skills.LOGS, "旧总结")
    assert chat("改三条", "三条旧证据")["history"][0]["answer"] == "旧总结"
    assert chat("不要查，只改写", "保留不确定")["history"]
    assert len(lab.queries) == 1
    answer = chat(question, "结果")
    assert not answer["history"] and len(lab.queries) == 2
    assert "旧证据" not in str(answer) and "保留不确定" not in str(answer)
    expected = (
        "2026-08-30"
        if "核实" in question
        else "2026-09-01"
        if "09-01" in question
        else str(datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=1))
    )
    assert lab.queries[-1]["arguments"]["start_date"] == expected


def test_switch_and_clarification_require_unambiguous_parameters(lab, chat):
    chat(skills.LOGS, "原范围")
    for prompt in [
        "换个人",
        "换成项目蓝湾",
        "换成昨天和前天",
        "换成2026-02-29",
        "不要查，只根据评论判断是否完成",
    ]:
        assert "未重新查询" in chat(prompt, reply=1)["directReply"]
    assert len(lab.queries) == 1
    chat("换成人员编号18", "换人", reply=1)
    assert lab.queries[-1]["arguments"]["user_id"] == 18
    chat("换成昨天", "新日期")
    assert lab.queries[-1]["arguments"]["user_id"] == 18
    chat("换成项目编号32", "项目范围", reply=1)
    assert "蓝湾资料" in chat("再核实一下", "项目再读")["skillSystem"]


def test_comment_followup_has_separate_read_and_evidence(lab, chat):
    grant_comments(lab)
    chat(skills.LOGS, "日志总结")
    result = chat("按评论复核", "不能判断")
    assert not result["history"] and "评论独有标记" in result["skillSystem"]
    assert "关联日志禁入标记" not in str(result) and "蓝湾资料" not in str(result)
    assert [r["capability"] for r in lab.queries] == ["database.logs.query", COMMENTS]
    assert "未重新查询" in chat("按这条的评论判断是否完成", reply=1)["directReply"]
    assert len(lab.queries) == 2


COMMENTS = "database.comments.analyze"


def grant_comments(lab):
    IndependentDatabase(lab.service.home).grants.set(
        OWNER, ["database.directory", "database.logs.query", COMMENTS], source_id=skills.SOURCE
    )


@pytest.mark.parametrize("manual", [True, False])
def test_direct_comment_authorization_and_empty_evidence(lab, manual):
    prompt = skills.LOGS + "下的评论，只根据评论判断是否完成"
    mode = skills.MODE if manual else None
    assert "不能判断" in lab.ask(prompt, mode)["reply"]
    assert not lab.queries
    grant_comments(lab)
    result = lab.ask(prompt, mode)
    assert "评论独有标记" in result["instructions"] and "关联日志禁入标记" not in str(result)
    assert "未查到评论" in lab.ask(prompt.replace("17", "18"), mode)["reply"]
    assert all(q["capability"] == COMMENTS for q in lab.queries)
    assert {
        event["read_summary"]["coverage"]
        for event in lab.service.skills.load_history(OWNER)
        if "read_summary" in event
    } == {"complete", "empty"}


def test_round_receipt_covers_fragments_and_rejects_missing_tail(lab, monkeypatch):
    from tests.support import skill_three_host_scenarios as scenarios

    grant_comments(lab)
    prompt = skills.LOGS + "下的评论，只根据评论判断是否完成"
    text = "开头" + "甲" * 16000 + "仅尾部更正"
    monkeypatch.setattr(scenarios, "COMMENT_TEXT", text)
    assert text in lab.ask(prompt)["instructions"]
    receipt = lab.service.skills.load_history(OWNER)[0]["read_summary"]
    assert receipt["coverage"] == "complete" and receipt["pages"] == 1 and receipt["fragments"] > 0
    original = IndependentDatabase.execute

    def corrupt(runtime, subject, capability, args, sid):
        page = original(runtime, subject, capability, args, sid)
        if "text_offset" in args:
            page["rows"][0]["passages"][0]["text"] = "缺失"
        return page

    monkeypatch.setattr(IndependentDatabase, "execute", corrupt)
    assert "不能判断" in lab.ask(prompt)["reply"]
    receipt = lab.service.skills.load_history(OWNER)[0]["read_summary"]
    assert receipt["coverage"] == "invalid" and receipt["returned"] == 0


@pytest.mark.parametrize("suffix", ["，北桥项目", "，要求严格同一时点的结论", "，不要查，只根据评论判断"])
def test_unsupported_filters_do_not_widen_scope(lab,suffix):
    assert "reply" in lab.ask(skills.LOGS+suffix,skills.MODE)
    assert not lab.queries


def test_comment_mode_does_not_lose_explicit_day_basis_or_project(lab):
    grant_comments(lab)
    prompt=skills.LOGS+"下的评论，项目编号32，按评论日期复核"
    result=lab.ask(prompt)
    assert "comment_created_at" in result["instructions"]
    assert "评论独有标记" in result["instructions"]
    assert "关联日志禁入标记" not in str(result)
