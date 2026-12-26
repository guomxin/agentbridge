"""Synthetic drafts and re-reads exercise the same scoped excerpt rules."""

import pytest

from agentbridge.core.conversation_log_weekly import _category
from agentbridge.database.independent import IndependentDatabase
from tests.test_conversation_log_weekly import COMPARE, DAY, DRAFT, TELEGRAM, chat, lab, scenarios, skills


TICKET = COMPARE.replace("，补查", "中的工单号「OPS-12」，补查")
NOTICE = "存在更正或多项记录，需核对"


def _record(monkeypatch, text):
    monkeypatch.setattr(scenarios, "RECORDS", [{**scenarios.RECORDS[0], "content": text}])


@pytest.mark.parametrize("sentence,expected", [
    ("下周一部署正式环境。", "计划与安排"),
    ("明天完成验收。", "计划与安排"),
    ("计划完成联调。", "计划与安排"),
    ("验收未通过。", "待核实与未完成项"),
    ("还没完成，计划下周部署。", "待核实与未完成项"),
    ("按计划联调，仍待回归。", "待核实与未完成项"),
    ("结论存疑，可能已完成。", "待核实与未完成项"),
    ("昨日已接待客户。", "日志所述进展"),
    ("已提交计划书。", "日志所述进展"),
    ("按计划完成部署。", "日志所述进展"),
    ("目前暂无风险。", "日志所述进展"),
    ("暂无风险，后续可能延期。", "待核实与未完成项"),
    ("上线风险仍在评估。", "问题与风险记录"),
])
def test_classification_preserves_time_negation_and_word_meaning(sentence, expected):
    assert _category(sentence) == expected


def test_draft_keeps_corrected_statement_together_and_cites_every_item(chat, monkeypatch):
    _record(monkeypatch, "昨日已接待客户。计划书已签字。下周一部署正式环境。验收未通过。"
            "OPS-12 已上线。更正，刚才结论有误，实际尚未上线。")
    text = chat(DRAFT, admitted_at=DAY)["directReply"]
    progress, rest = text.split("计划与安排")
    assert "昨日已接待客户。" in progress and "计划书已签字。" in progress
    assert "下周一部署正式环境。" in rest and "验收未通过。" in rest
    assert "OPS-12 已上线。" not in progress and "更正，刚才结论有误，实际尚未上线。" in rest
    assert text.count("〔依据 1 · 2026-08-30〕") == 5


@pytest.mark.parametrize("correction", [
    "更正：刚才结论有误，实际尚未上线。",
    "更正，刚才结论有误，实际尚未上线。",
    "更正：上一条结论有误。实际仍未上线。",
    "更正：OPS-12 实际未上线。",
    "实际并未上线。",
    "未通过验收。",
    "验收未通过。",
])
def test_correction_stays_with_same_ticket_on_query_and_citation(lab, chat, monkeypatch, correction):
    _record(monkeypatch, "OPS-12 已上线。\n" + correction + "\n其他项目内部说明。")
    report = chat(TICKET, admitted_at=DAY)["directReply"]
    citation = chat("查看依据 1", reply=1)["directReply"]
    for text in (report, citation):
        assert "OPS-12 已上线。" in text and "其他项目" not in text and NOTICE not in text
        assert correction in text.replace("\n", "")
    assert "待核实与未完成项\n• OPS-12 已上线。" in report
    assert "日志所述进展" not in report
    assert [q["arguments"]["keyword"] for q in lab.queries] == ["OPS-12"] * 3
    assert lab.queries[-1]["arguments"]["log_id"] == "71"


@pytest.mark.parametrize("body,retained", [
    ("OPS-12 待复核，OPS-120 已办结。", "OPS-12 待复核"),
    ("OPS-120 已办结，OPS-12 未通过验收。", "OPS-12 未通过验收"),
    ("OPS-12 待核实，BUG-9 已办结。", "OPS-12 待核实"),
    ("OPS-12 已上线。更正：OPS-120 已办结。", "OPS-12 已上线。"),
    ("OPS-12 已上线。更正：另一项目已办结。", "OPS-12 已上线。"),
    ("OPS-12 已上线。\n\n更正：实际未上线。", "OPS-12 已上线。"),
    ("OPS-12 已上线。其他内容。更正：实际未上线。", "OPS-12 已上线。"),
    ("OPS-12 待复核，另一张工单已办结。", "OPS-12 待复核"),
    ("OPS-12、OPS-120 均已办结。", None),
    ("工单 OPS-12 和 BUG-9 已办结。", None),
    ("OPS-12, OPS-120 均已办结。", None),
])
def test_multiple_objects_never_expose_neighbor_or_attribute_common_predicate(lab, chat, monkeypatch, body, retained):
    _record(monkeypatch, body + "\n无关内容。")
    result = chat(TICKET, admitted_at=DAY)["directReply"]
    citation = chat("查看依据 1", reply=1)["directReply"]
    for text in (result, citation):
        assert NOTICE in text
        excerpt = text.split("\n跨周核对")[0]
        assert not any(term in excerpt for term in (
            "OPS-120", "BUG-9", "另一项目", "已办结", "无关内容", "其他内容", "实际未上线"
        ))
        if retained:
            assert retained in text
    assert "日志所述进展" not in result
    assert "未查到匹配的日报" in result
    assert ("日志原文摘录" if retained else "日志核对提示") in citation
    assert len(lab.queries) == 3


def test_ambiguous_evidence_is_not_linked_across_weeks(lab, chat, monkeypatch):
    monkeypatch.setattr(scenarios, "RECORDS", [
        {**scenarios.RECORDS[0], "content": "OPS-12、OPS-120 均已完成。"},
        {**scenarios.RECORDS[1], "log_date": "2026-08-31", "content": "OPS-12 待复核。"},
    ])
    result = chat(TICKET, admitted_at=DAY)["directReply"]
    assert NOTICE in result and "未找到可直接对照的相同标记" in result
    assert "OPS-120" not in result and "均已完成" not in result
    assert "OPS-12 待复核。" in chat("查看依据 2", reply=1)["directReply"]
    assert len(lab.queries) == 3


@pytest.mark.parametrize("topic,mode", [
    ("出库接口", "named"), ("入库", "picker"), ("数据库迁移", "telegram"),
    ("库存核对", "named"), ("仓库盘点", "picker"), ("订单迁移", "named"),
])
def test_quoted_topic_not_used_as_source(lab, chat, monkeypatch, topic, mode):
    _record(monkeypatch, topic + "已完成。更正：实际未完成。其他内容。")
    prompt = COMPARE.replace("，补查", f"中的事项「{topic}」，补查")
    if mode != "named":
        prompt = prompt.replace("合成日志库中", "")
    if mode == "telegram":
        prompt = TELEGRAM + prompt.replace("「", '"').replace("」", '"')
    result = chat(prompt, choose=skills.MODE if mode == "picker" else None, admitted_at=DAY)["directReply"]
    assert len(lab.queries) == 2
    citation = chat("查看依据 1", reply=1)["directReply"]
    for text in (result, citation):
        assert topic + "已完成。" in text and "实际未完成。" in text and "其他内容" not in text
    assert len(lab.queries) == 3
    for q in lab.queries:
        assert q["source_id"] == skills.SOURCE and q["arguments"]["user_id"] == 17
        assert q["arguments"]["keyword"] == topic


def test_topic_cannot_supply_a_source_or_override_conflicts_and_revocation(lab, chat):
    prompt = COMPARE.replace("，补查", "中的事项「出库接口」，补查")
    for text, choice in (
        (prompt.replace("合成日志库中", "").replace("出库接口", "合成日志库"), None),
        (prompt.replace("合成日志库", "合成日志库和别的库"), None),
        (prompt.replace("合成日志库", "其他库"), skills.MODE),
        (prompt, {**skills.MODE, "source_id": "wrong"}),
        (prompt.replace("17", "17和18"), None),
        (prompt.replace("17", "17人员编号18"), None),
        (prompt.replace("出库接口", "出库 接口"), None),
        (prompt.replace("」", "”"), None),
        ("不查询，" + prompt, None),
    ):
        assert chat(text, choose=choice, admitted_at=DAY)["directReply"]
    IndependentDatabase(lab.service.home).grants.set(skills.OWNER, [], source_id=skills.SOURCE)
    assert chat(prompt, admitted_at=DAY)["directReply"]
    assert not lab.queries
