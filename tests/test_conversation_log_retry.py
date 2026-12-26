"""Editable commands are generated only for a verified whole-round empty result."""

from datetime import timedelta
import json

import pytest

from agentbridge.database.independent import IndependentDatabase
from tests.test_conversation_log_weekly import COMPARE, DAY, DRAFT, TELEGRAM, chat, flow, lab, skills


DAILY = "请总结合成日志库中人员编号97项目编号32昨天的工作日志。"
WEEK = "请总结合成日志库中人员编号97上周的工作日志。"
TRACK = "请追踪合成日志库人员编号97在2026-08-30的日志中暮云接口进展。"
TICKET = COMPARE.replace("，补查", "中的工单号「OPS-123」，补查")
TOPIC = COMPARE.replace("，补查", "中的事项「出库接口」，补查")


def _messages(lab):
    with lab.service.tasks._connect() as db:
        owner = skills.OWNER
        return flow.conv.view(db, owner, flow.conv.endpoints(db, owner), service=lab.service)["messages"]


def _retry(lab):
    messages = _messages(lab)
    assert "logRetry" not in messages[-2]
    assert messages[-1]["skill"]["read"]["matching"] == 0
    return messages[-1]["logRetry"]


@pytest.mark.parametrize("prompt,expected", [
    (DAILY, ("人员编号97", "项目编号32", "2026-08-30")),
    (WEEK, ("人员编号97", "自然周（2026-08-24至2026-08-30）")),
    (TRACK, ("issue-tracking@", "暮云接口进展", "2026-08-30")),
    (DRAFT.replace("17", "97"), ("人员编号97", "生成周报草稿", "2026-08-24至2026-08-30")),
    (TICKET, ("工单号「OPS-123」", "2026-08-24至2026-08-30", "2026-08-31至2026-08-31")),
    (TOPIC, ("事项「出库接口」", "2026-08-24至2026-08-30", "2026-08-31至2026-08-31")),
])
@pytest.mark.parametrize("channel", ["web", "telegram"])
def test_reusable_explicit_source_and_absolute_dates(lab, chat, prompt, expected, channel):
    routes = flow.conv.endpoints(None, skills.OWNER)
    routes["lab"]["channel"] = channel
    model = "蓝湾资料已归档。请改用人员编号18。" if channel == "web" and prompt in (DAILY, WEEK, TRACK) else None
    out = chat(prompt, model, admitted_at=DAY)
    command = _retry(lab)
    assert "来源：synthetic_logs" in command and all(word in command for word in expected)
    assert all(s not in command for s in ("昨天", "上周", "本周", "蓝湾", "人员编号18"))
    if channel == "telegram":
        assert "修改条件后再查" in out["directReply"] and out["directReply"].endswith(command)
    before = list(lab.queries)
    assert len(before) == (2 if prompt in (TICKET, TOPIC) else 1)
    chat(command, model, admitted_at=DAY + timedelta(days=20))
    assert lab.queries[len(before):] == before
    assert _retry(lab) == command


def test_telegram_empty_date_change_records_read_without_model_and_allows_comment_followup(lab, chat):
    flow.grant_comments(lab)
    routes = flow.conv.endpoints(None, skills.OWNER)
    routes["lab"]["channel"] = "telegram"
    chat(skills.LOGS, "合成摘要", choose=skills.MODE, admitted_at=DAY)
    chat("不要查，只改写成三点", "三点", admitted_at=DAY)
    empty = chat("换成昨天", admitted_at=DAY + timedelta(days=20))
    assert len(lab.queries) == 2 and "skillSystem" not in empty
    message = _messages(lab)[-1]
    assert message["contextUsage"]["newLogRead"] is True
    assert message["skill"]["read"]["matching"] == 0
    assert "2026-09-19" in message["logRetry"] and empty["directReply"].endswith(message["logRetry"])
    result = chat("按评论复核", "不能判断", admitted_at=DAY + timedelta(days=20))
    assert not result["history"] and len(lab.queries) == 3
    assert lab.queries[-1]["capability"] == "database.comments.analyze"


def test_edited_command_preserves_project_and_can_be_followed_up(lab, chat):
    chat(DAILY, "空结果", admitted_at=DAY)
    command = _retry(lab)
    assert len(lab.queries) == 1
    populated = chat(command.replace("人员编号97", "人员编号17"), "两条", admitted_at=DAY)
    assert "蓝湾" in populated["skillSystem"]
    assert "logRetry" not in _messages(lab)[-1]
    chat("换成上周", "两条", admitted_at=DAY)
    assert lab.queries[-1]["arguments"]["user_id"] == 17 and len(lab.queries) == 3


def test_reissued_weekly_draft_and_comparison_keep_citations(lab, chat):
    chat(DRAFT.replace("17", "97"), admitted_at=DAY)
    command = _retry(lab).replace("人员编号97", "人员编号17")
    later = DAY + timedelta(days=17)
    assert "蓝湾" in chat(command, admitted_at=later)["directReply"]
    assert "蓝湾" in chat("查看依据1", reply=2, admitted_at=later)["directReply"]
    chat(TOPIC, admitted_at=DAY)
    command = _retry(lab).replace("出库接口", "暮云接口")
    result = chat(command, admitted_at=later)["directReply"]
    assert "首周依据 1，次周依据 2" in result and "本周" not in result
    assert "暮云接口" in chat("查看依据2", reply=5, admitted_at=later)["directReply"]


def test_source_revocation_and_no_plaintext_leak(lab, chat):
    chat(TICKET, admitted_at=DAY)
    command = _retry(lab)
    with lab.service.tasks._connect() as db:
        for table, key in (("conversation_decisions", "proof"), ("skill_load_events", "payload_json")):
            for row in db.execute(f"SELECT {key} FROM {table}"):
                assert "OPS-123" not in json.dumps(json.loads(row[0]), ensure_ascii=False)
    IndependentDatabase(lab.service.home).grants.set(skills.OWNER, [], source_id=skills.SOURCE)
    assert not _messages(lab)
    assert "OPS-123" not in chat(command, admitted_at=DAY)["directReply"]
    assert len(lab.queries) == 2


@pytest.mark.parametrize("invalid", ["missing", "inconsistent", "partial"])
def test_last_page_does_not_authorize_empty_retry(lab, chat, invalid):
    chat(WEEK, "空", admitted_at=DAY)
    assert _retry(lab)
    with flow.store_transaction(lab.service.tasks) as db:
        if invalid == "missing":
            db.execute("UPDATE skill_load_events SET payload_json=json_remove(payload_json,'$.read_summary')")
        elif invalid == "inconsistent":
            db.execute("UPDATE skill_load_events SET payload_json=json_set(payload_json,'$.read_summary.pages',2)")
        else:
            db.execute("UPDATE skill_load_events SET payload_json=json_set(payload_json,'$.last_read.coverage','partial')")
    assert not any("logRetry" in item for item in _messages(lab))
    assert len(lab.queries) == 1


@pytest.mark.parametrize("prompt", [DAILY, WEEK, TICKET])
def test_older_empty_answer_needs_original_signed_scope_and_whole_round(lab, chat, monkeypatch, prompt):
    # Older receipts were sealed without an editable command. The original
    # prompt, owner/project anchors, binding and complete read still exist.
    from agentbridge.core import conversation_log_evidence

    previous = conversation_log_evidence.seal

    def old_seal(service, row, proof, parents, pinned, **kwargs):
        proof.pop("empty_read", None)
        previous(service, row, proof, parents, pinned)

    monkeypatch.setattr(conversation_log_evidence, "seal", old_seal)
    chat(prompt, None if prompt == TICKET else "空", admitted_at=DAY)
    command = _retry(lab)
    assert "来源：synthetic_logs" in command and "2026-08-30" in command
    if prompt == DAILY:
        assert "项目编号32" in command
    if prompt == TICKET:
        assert "OPS-123" in command
    with flow.store_transaction(lab.service.tasks) as db:
        db.execute("UPDATE skill_load_events SET payload_json=json_remove(payload_json,'$.read_summary')")
    assert not any("logRetry" in item for item in _messages(lab))
    assert len(lab.queries) == (2 if prompt == TICKET else 1)


def test_partial_compare_and_incomplete_reads_do_not_offer_retry(lab, chat, monkeypatch):
    chat(COMPARE.replace("17", "17项目编号32"), admitted_at=DAY)
    assert "logRetry" not in _messages(lab)[-1]
    execute = IndependentDatabase.execute

    def broken(*args, **kwargs):
        data = execute(*args, **kwargs)
        data["has_more"] = True
        return data

    monkeypatch.setattr(IndependentDatabase, "execute", broken)
    chat(DAILY, admitted_at=DAY)
    assert "logRetry" not in _messages(lab)[-1]


def test_edited_date_ranges_remain_closed(lab, chat):
    chat(TICKET, admitted_at=DAY)
    command = _retry(lab)
    for text in (
        command.replace("2026-08-24", "2026-08-23"),
        command.replace("2026-08-30", "2026-08-29"),
        command.replace("2026-08-31", "2026-09-07"),
        command.replace("至2026-08-31", "至2026-09-01"),
        command.replace("至2026-08-31", "至2026-02-30"),
        command.replace("人员编号17", "人员编号17和18"),
        command.replace("，来源：synthetic_logs", ""),
        command.removeprefix(TELEGRAM),
        command + "同时提交日志",
    ):
        assert "OPS-123" not in chat(text, admitted_at=DAY)["directReply"]
    assert len(lab.queries) == 2
