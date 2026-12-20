"""Deployment cutoffs affect every projection, including earlier derived text."""

import pytest

from agentbridge.core.conversation_controls import ENV, FEATURES, enabled
from tests import test_conversation_documents as docs
from tests import test_conversation_media as media
from tests import test_conversation_memory as memory
from tests import test_conversation_opinions as oa

chat, projection, send = docs.chat, docs.projection, docs.send
editor, lab, shared_oa = oa.editor, oa.lab, oa.shared_oa


def test_unsupported_configuration_disables_optional_features(monkeypatch):
    monkeypatch.setenv(ENV, "page-model.another-host.web")
    assert not any(enabled(feature) for feature in FEATURES)


def test_summary_kill_switches_are_independent_and_derived_answers_are_filtered(
    chat, projection, monkeypatch
):
    send(chat, 10, "约定运输上限六箱。", "原文保留")
    for i in range(2, 22):
        send(chat, i * 10, "闲聊" + str(i), "简答")
    # A direct answer between two ordinary questions must not mask older sources.
    send(chat, 220, "查看附件清单")
    monkeypatch.setenv(ENV, "summary-index")
    assert "六箱" in send(chat, 230, "运输上限", "标记青色")["skillSystem"]
    with chat.store._connect() as db:
        assert not db.execute("""SELECT 1 FROM conversation_summaries s JOIN conversation_turns t ON s.turn=t.id
                              WHERE t.answer='标记青色'""").fetchone()
    send(chat, 240, "复述刚才回答", "标记蓝色", reply=231)
    unrelated = send(chat, 245, "另一个问题", "独立回答")
    assert "标记青色" not in str(unrelated) and "标记蓝色" not in str(unrelated)
    monkeypatch.setenv(ENV, "summary-read")
    result = send(chat, 250, "运输上限", "没找到")
    assert not any(t in str(result) for t in ["标记青色", "标记蓝色", "六箱"])
    view = str(memory.visible(chat))
    assert "标记青色" not in view and "标记蓝色" not in view and "原文保留" in view
    assert "独立回答" in view
    chat.management("clear")
    with chat.store._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_summary_reads").fetchone()


def test_memory_suspend_keeps_owner_deletion_and_does_not_grant_permissions(chat, projection, monkeypatch):
    memory.enable(chat)
    item = memory.save(chat)
    assert "简短" in send(chat, 10, "大家好", "标记黄鹂")["skillSystem"]
    monkeypatch.setenv(ENV, "memory-read,memory-write")
    with pytest.raises(ValueError):
        memory.save(chat, field="layout", value="points")
    assert "标记黄鹂" not in str(memory.visible(chat))
    assert "简短" not in str(send(chat, 20, "大家好", "不再使用"))
    assert memory.manage(chat)["suspended"] == ["读取", "新增与修改"]
    memory.manage(chat, "delete", id=item["id"])
    memory.enable(chat, False, False)
    with pytest.raises(ValueError):
        memory.enable(chat)
    monkeypatch.delenv(ENV)
    assert not memory.manage(chat)["reading"] and not memory.manage(chat)["items"]


def test_model_pause_is_scoped_and_also_blocks_in_flight_confirmations(chat, projection, monkeypatch):
    code = media.proposal(chat)
    monkeypatch.setenv(ENV, "page-model.pi.telegram")
    assert "未发送" in media.media_turn(chat, 30, code)
    assert "尚未发送" in media.media_turn(chat, 40, "分析第一个文件第2页", host="nanobot")
    assert "TARGET PAGE" in send(chat, 50, "提取第一个文件第2页")["directReply"]
    monkeypatch.setenv(ENV, "page-model,extraction")
    assert "暂停" in send(chat, 60, "提取第一个文件第2页")["directReply"]
    assert "TARGET PAGE" not in str(memory.visible(chat))
    assert "附件" in send(chat, 70, "查看附件清单")["directReply"]
    monkeypatch.setenv(ENV, "files")
    assert "sharedFiles" not in str(memory.visible(chat))
    with pytest.raises(media.media.Refused):
        media.media.prepare([media.attachment(media.pdf("NO"))])
    assert "暂停" in send(chat, 80, "查看附件清单")["directReply"]
    assert not projection["calls"]


def test_opinion_cutoff_has_no_effect_on_current_card_or_manual_access(lab, shared_oa, editor, monkeypatch):
    app, _task, sid = editor
    oa.personalized(lab)
    monkeypatch.setenv(ENV, "opinion.missed_punch")
    assert "已暂停" in shared_oa("拟一版审批意见")[0]
    assert not app.open(sid)["state"]["values"]["opinion"]
    monkeypatch.setenv(ENV, "opinion-preferences")
    assert "没有可使用" in shared_oa("按我的习惯拟一版")[0]
    assert "标准" in shared_oa("拟一版审批意见")[0]
    assert not app.open(sid)["state"]["ui"]["opinionBasis"]["personalized"]
