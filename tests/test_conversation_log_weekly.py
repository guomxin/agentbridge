"""Synthetic shared turns only. No live credentials, writes or model calls."""

import json
from datetime import datetime

import pytest

from agentbridge.database.independent import IndependentDatabase
from agentbridge.workspace.stores import WorkspaceConflictError
from tests import test_conversation_skills as skills, test_conversation_log_followups as flow
from tests.support import skill_three_host_scenarios as scenarios

lab = skills.lab
chat = flow.chat
DAY = datetime.fromisoformat("2026-08-31T11:00:00+08:00")
DRAFT = "请根据合成日志库中人员编号17上周的工作日志生成周报草稿。"
COMPARE = "请核对合成日志库中人员编号17上周的工作日志，补查本周日志核对后续。"
TELEGRAM = f"只使用技能 ID：log-review@{skills.VERSION}，模式：review，来源：synthetic_logs，请求："


@pytest.mark.parametrize("prompt,choice", [
    (DRAFT, None),
    ("使用日志总结与事项复核，" + DRAFT, None),
    ("使用 log-review，" + DRAFT, None),
    (DRAFT.replace("合成日志库中", "来源合成日志库中"), None),
    (DRAFT.replace("合成日志库中", ""), skills.MODE),
    (TELEGRAM + DRAFT.replace("合成日志库中", ""), None),
])
def test_draft_and_exact_citation(lab, chat, prompt, choice):
    first = chat(prompt, choose=choice, admitted_at=DAY)
    answer = first["directReply"]
    with lab.service.tasks._connect() as db:
        owner = skills.OWNER
        view = flow.conv.view(db, owner, flow.conv.endpoints(db, owner), service=lab.service)
        assert view["messages"][-1]["skill"]["read"]["weeklyDraft"] is True
    assert "周报草稿 · 合成日志库 · 人员编号 17" in answer
    assert "2026-08-24 至 2026-08-30 · 已读完 2 条日报" in answer
    assert "蓝湾资料已归档。 〔依据 1" in answer
    assert "待核实与未完成项\n• 暮云接口已完成联调，待回归。 〔依据 2" in answer
    assert "次日" not in answer and "雨桐" not in answer and "skillSystem" not in first
    excerpt = chat("查看依据 2", reply=1)["directReply"]
    assert "暮云接口已完成联调，待回归。" in excerpt and "蓝湾" not in excerpt
    assert len(lab.queries) == 2
    assert lab.queries[-1]["arguments"] == {
        "user_id": 17, "start_date": "2026-08-30", "end_date_exclusive": "2026-08-31", "log_id": "71"
    }


def test_compare_and_exact_citation(lab, chat):
    answer = chat(COMPARE, admitted_at=DAY)["directReply"]
    assert "上周 · 2026-08-24 至 2026-08-30 · 已读完 2 条日报" in answer
    assert "本周补查 · 2026-08-31 至 2026-08-31 · 已读完 1 条日报" in answer
    assert "“暮云接口” · 上周依据 2，本周依据 3" in answer
    assert "不能据此判定同一事项已办结" in answer and "雨桐" not in answer
    assert len(lab.queries) == 2
    loads = lab.service.skills.load_history(skills.OWNER)
    assert len(loads) == 1
    assert [item["matching"] for item in loads[0]["read_summary"]["windows"]] == [2, 1]
    excerpt = chat("查看依据 3", reply=1)["directReply"]
    assert "次日" in excerpt and "待回归" not in excerpt
    assert lab.queries[-1]["arguments"]["log_id"] == "73"
    assert all(q["capability"] == "database.logs.query" for q in lab.queries)
    with lab.service.skills._connect() as db:
        for table in ("agent_tasks", "operations", "field_submissions", "write_authorizations"):
            assert db.execute("SELECT count(*) FROM " + table).fetchone()[0] == 0


def test_literal_topic_preserved_on_quote(lab, chat):
    prompt = COMPARE.replace("，补查", "中的事项「暮云接口」，补查")
    answer = chat(TELEGRAM + prompt.replace("合成日志库中", ""), admitted_at=DAY)["directReply"]
    assert "“暮云接口” · 上周依据 1，本周依据 2" in answer and "蓝湾" not in answer
    assert "待回归" in chat("查看依据 1", reply=1)["directReply"]
    assert [q["arguments"].get("keyword") for q in lab.queries] == ["暮云接口"] * 3
    with lab.service.skills._connect() as db:
        for row in db.execute("SELECT proof FROM conversation_decisions"):
            assert "暮云" not in json.dumps(json.loads(row[0]), ensure_ascii=False)
        for row in db.execute("SELECT payload_json FROM skill_load_events"):
            assert "暮云" not in json.dumps(json.loads(row[0]), ensure_ascii=False)


def test_ticket_boundary_skip_non_matches_and_keep_private_lines_out(lab, chat, monkeypatch):
    rows = [
        {**scenarios.RECORDS[0], "content": "OPS-12 待验收。无关项目已完成。"},
        {**scenarios.RECORDS[1], "content": "OPS-120 相似编号已完成。"},
        {**scenarios.RECORDS[0], "log_id": 81, "log_date": "2026-08-31",
         "content": "OPS-12 计划验收。\nOPS-121 其他工单已办结。"},
    ]
    monkeypatch.setattr(scenarios, "RECORDS", rows)
    prompt = COMPARE.replace("，补查", "中的工单号「OPS-12」，补查")
    answer = chat(prompt, admitted_at=DAY)["directReply"]
    assert "“OPS-12” · 上周依据 1，本周依据 2" in answer and "OPS-120" not in answer
    assert "OPS-121" not in answer and "无关项目" not in answer
    excerpt = chat("查看依据 1", reply=1)["directReply"]
    assert "OPS-12 待验收。" in excerpt and "无关" not in excerpt
    assert lab.queries[-1]["arguments"]["log_id"] == "71"
    assert "原周报" in chat("查看依据 3", reply=1)["directReply"]
    assert len(lab.queries) == 3


def test_empty_period_and_unconfirmed_status(lab, chat):
    prompt = COMPARE.replace("人员编号17", "人员编号17项目编号32")
    answer = chat(prompt, admitted_at=DAY)["directReply"]
    assert "2026-08-31 至 2026-08-31 · 已读完 0 条日报" in answer
    assert "不能判断工作是否发生或已完成" in answer and "暮云" in answer
    assert "无法判断是否有后续" in answer and "次日" not in answer
    assert "蓝湾" in chat("查看依据 1", reply=1)["directReply"]


def test_risk_plan_and_bounded_this_week(lab, chat, monkeypatch):
    monkeypatch.setattr(scenarios, "RECORDS", [
        {**scenarios.RECORDS[0], "log_date": "2026-08-31",
         "content": "上线风险仍在评估。\n计划完成联调。\n资料已归档。"},
        {**scenarios.RECORDS[1], "log_date": "2026-09-01", "content": "未来材料。"},
    ])
    answer = chat(DRAFT.replace("上周", "本周"), admitted_at=DAY)["directReply"]
    assert "未来材料" not in answer and "计划与安排\n• 计划完成联调。 〔依据 2" in answer
    assert "问题与风险记录\n• 上线风险仍在评估。 〔依据 2" in answer
    assert "日志所述进展" in answer and "资料已归档。 〔依据 2" in answer
    assert "未核实实际完成状态" in answer


def test_plain_writing_and_questions_are_unchanged(lab, chat):
    for prompt in ("请写周报，原文：今天的工作日志已整理好。", "请写周报，原文：日志库人员编号17已更新。",
                   "请写周报，素材：" + COMPARE):
        assert lab.ask(prompt)["skill"]["id"] == lab.weekly
    assert lab.ask("今日工作日志怎么写？") == {}
    assert lab.ask("周报和日志有什么区别？") == {}
    assert not lab.queries


def test_quote_the_draft_with_existing_text_writer_never_queries_again(lab, chat):
    draft = chat(DRAFT, admitted_at=DAY)["directReply"]
    out = chat("请写周报，只根据我引用的原文。", "保留原有范围和引用", reply=1)
    assert out["history"] == [{"prompt": DRAFT, "answer": draft}]
    assert lab.weekly in out["skillSystem"] and len(lab.queries) == 1
    IndependentDatabase(lab.service.home).grants.set(skills.OWNER, [], source_id=skills.SOURCE)
    with lab.service.tasks._connect() as db:
        owner = skills.OWNER
        assert flow.conv.view(db, owner, flow.conv.endpoints(db, owner), service=lab.service)["messages"] == []


def test_mixed_writes_do_not_issue_tasks_or_queries(lab, chat):
    for prompt in (DRAFT + "并填报今天的OA工作日志", COMPARE + "然后提交", DRAFT + "同时办理全部待办"):
        assert chat(prompt, admitted_at=DAY)["directReply"]
    assert not lab.queries
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM agent_tasks").fetchone()


@pytest.mark.parametrize("prompt", [COMPARE, DRAFT.replace("17", "99"), "查看可用助手"])
def test_writer_exception_never_accepts_other_receipts_or_empty_evidence(lab, chat, prompt):
    chat(prompt, admitted_at=DAY)
    before = len(lab.queries)
    result = chat("请写周报，只根据我引用的原文。", reply=1)
    assert "未能核实指定原文" in result["directReply"] and not result["history"]
    assert len(lab.queries) == before



def test_ambiguous_unassigned_disabled_no_fetch_and_default_never_query(lab):
    for question in [
        DRAFT.replace("人员编号17", "人员编号17和18"),
        DRAFT.replace("人员编号17", "人员编号17人员编号18"),
        DRAFT.replace("人员编号17", "人员编号1 7"),
        DRAFT.replace("合成日志库", "别的日志库"),
        DRAFT.replace("人员编号17", "全部人员"),
        DRAFT.replace("合成日志库中", ""),
        "不要查询，" + DRAFT,
        "示例：" + DRAFT,
        COMPARE.replace("补查本周", "补查下周"),
        COMPARE.replace("，补查", "中的工单号「OPS-1 2」，补查"),
        COMPARE.replace("，补查", "中的工单号「OPS-12」和「OPS-13」，补查"),
    ]:
        assert set(lab.ask(question)) == {"reply"}, question
    assert set(lab.ask(DRAFT.replace("合成日志库中", ""), preference=skills.MODE)) == {"reply"}
    assert lab.ask(DRAFT, {"disabled": True}) == {}
    assert set(lab.ask(DRAFT, {**skills.MODE, "source_id": "wrong"})) == {"reply"}
    assert not lab.queries and not lab.service.skills.load_history(skills.OWNER)


def test_quote_must_be_explicit_original_and_valid_number(lab, chat):
    chat(DRAFT, admitted_at=DAY)
    assert "请引用" in chat("查看依据 1")["directReply"]
    for prompt in ("查看依据0", "查看依据3", "查看依据1和2", "查看依据1换成人员编号18", "换成昨天的日志"):
        assert "请引用" in chat(prompt, reply=1)["directReply"]
    rewritten = chat("改成三点", "伪造依据 1", reply=1)
    assert "暮云" in rewritten["history"][0]["answer"]
    assert "请引用" in chat("查看依据 1", reply=8)["directReply"]
    assert len(lab.queries) == 1


@pytest.mark.parametrize("fault", ["changed", "missing", "different_project"])
def test_citation_rechecks_original_revision(lab, chat, monkeypatch, fault):
    chat(DRAFT, admitted_at=DAY)
    if fault == "different_project":
        execute = IndependentDatabase.execute

        def tamper(*args, **kwargs):
            result = execute(*args, **kwargs)
            result["rows"][0]["project_id"] = 91
            return result

        monkeypatch.setattr(IndependentDatabase, "execute", tamper)
    else:
        rows = [{**scenarios.RECORDS[0], "content": "更改后不应展示"}] if fault == "changed" else []
        monkeypatch.setattr(scenarios, "RECORDS", rows)
    result = chat("查看依据2", reply=1)["directReply"]
    assert "无法" in result or "未" in result
    assert "更改" not in result and "暮云" not in result and len(lab.queries) == 2


def test_fail_closed_when_second_window_unverified(lab, chat, monkeypatch):
    execute = IndependentDatabase.execute

    def tamper(*args, **kwargs):
        result = execute(*args, **kwargs)
        if len(lab.queries) == 2:
            result["rows"][0]["user_id"] = 18
        return result

    monkeypatch.setattr(IndependentDatabase, "execute", tamper)
    answer = chat(COMPARE, admitted_at=DAY)["directReply"]
    assert "蓝湾" not in answer and "暮云" not in answer and len(lab.queries) == 2
    assert "上周 · 2026-08-24 至 2026-08-30 · 读取结束，未采用" in answer
    assert "本周补查 · 2026-08-31 至 2026-08-31 · 读取未通过核验" in answer
    receipt = lab.service.skills.load_history(skills.OWNER)[0]["read_summary"]
    assert receipt["coverage"] == "invalid" and receipt["calls"] == 2
    assert [part["coverage"] for part in receipt["windows"]] == ["complete", "invalid"]


@pytest.mark.parametrize("failure", [
    "missing_link", "missing_link_and_proof",
    "revoked", "regranted", "missing_part", "changed_boundary", "citation_order", "changed_answer", "disabled",
])
def test_withdrawal_or_receipt_damage_hides_original_and_citation(lab, chat, monkeypatch, failure):
    chat(COMPARE, admitted_at=DAY)
    chat("查看依据 2", reply=1)

    def visible():
        with lab.service.tasks._connect() as db:
            owner = skills.OWNER
            return flow.conv.view(db, owner, flow.conv.endpoints(db, owner), service=lab.service)["messages"]

    assert len(visible()) == 4
    if failure in ("revoked", "regranted"):
        store = IndependentDatabase(lab.service.home).grants
        store.set(skills.OWNER, [], source_id=skills.SOURCE)
        if failure == "regranted":
            store.set(skills.OWNER, ["database.logs.query", "database.directory"], source_id=skills.SOURCE)
    elif failure == "disabled":
        monkeypatch.setenv("AGENTBRIDGE_CONTEXT_DISABLED", "logs-read")
    else:
        with flow.store_transaction(lab.service.tasks) as db:
            if failure.startswith("missing_link"):
                db.execute("DELETE FROM conversation_provenance WHERE turn=source AND turn IN (SELECT id FROM conversation_turns WHERE ticket=1)")
                if failure == "missing_link_and_proof":
                    db.execute("UPDATE conversation_decisions SET proof=NULL WHERE turn IN (SELECT id FROM conversation_turns WHERE ticket=1)")
            elif failure == "missing_part":
                db.execute("UPDATE skill_load_events SET payload_json=json_remove(payload_json,'$.read_summary.windows[0]')")
            elif failure == "changed_boundary":
                db.execute("""UPDATE skill_load_events SET payload_json=json_set(payload_json,
                           '$.read_summary.windows[0].end_date_exclusive','2026-08-30')""")
            elif failure == "citation_order":
                db.execute("""UPDATE conversation_decisions SET proof=json_set(proof,'$.weekly.visible[0]',2)
                           WHERE turn=(SELECT id FROM conversation_turns WHERE ticket=1)""")
            else:
                db.execute("UPDATE conversation_turns SET answer='替换后文本' WHERE ticket=1")
    assert visible() == []
    with pytest.raises(WorkspaceConflictError):
        chat("查看依据 1", reply=1)
    assert len(lab.queries) == 3


@pytest.mark.parametrize("fault", ["revoked", "duplicate", "failed"])
def test_do_not_retry_or_return_partial_windows(lab, chat, monkeypatch, fault):
    execute = IndependentDatabase.execute

    def intervene(*args, **kwargs):
        if len(lab.queries) and fault == "failed":
            raise OSError("synthetic outage")
        result = execute(*args, **kwargs)
        if len(lab.queries) == 1 and fault == "revoked":
            IndependentDatabase(lab.service.home).grants.set(skills.OWNER, [], source_id=skills.SOURCE)
        return result

    if fault == "duplicate":
        monkeypatch.setattr(scenarios, "RECORDS", [{**scenarios.RECORDS[0], "log_id": 73}])
    monkeypatch.setattr(IndependentDatabase, "execute", intervene)
    out = chat(COMPARE, admitted_at=DAY)
    assert "暮云" not in out["directReply"] and "蓝湾" not in out["directReply"]
    assert "history" not in out or out["history"] == []
    assert len(lab.queries) == (2 if fault == "duplicate" else 1)
    receipts = lab.service.skills.load_history(skills.OWNER)
    assert len(receipts) == 1 and receipts[0]["read_summary"]["coverage"] in ("invalid", "unknown")


@pytest.mark.parametrize("content", ["前缀" * 6100, "误导标记 〔依据 1〕", "  "])
def test_no_forged_or_partial_extracts(lab, chat, monkeypatch, content):
    monkeypatch.setattr(scenarios, "RECORDS", [scenarios.RECORDS[1], {**scenarios.RECORDS[0], "content": content}])
    result = chat(DRAFT, admitted_at=DAY)["directReply"]
    assert "蓝湾" not in result and "前缀" not in result and "误导标记" not in result
    assert "未" in result or "无法" in result


def test_reading_cutoff_and_changing_subject(lab, chat, monkeypatch):
    monkeypatch.setenv("AGENTBRIDGE_CONTEXT_DISABLED", "logs-read")
    assert "周报草稿 ·" not in chat(DRAFT, admitted_at=DAY)["directReply"]
    assert not lab.queries
    monkeypatch.delenv("AGENTBRIDGE_CONTEXT_DISABLED")
    chat(DRAFT, admitted_at=DAY)
    monkeypatch.setenv("AGENTBRIDGE_CONTEXT_DISABLED", "derived-read")
    assert "暮云" not in chat("查看依据 2", reply=2)["directReply"]
    assert len(lab.queries) == 1
