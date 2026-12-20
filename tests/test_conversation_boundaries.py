"""Independent paired cases for the supplemental review. All sources are synthetic."""
import pytest

from agentbridge.core import conversations, conversation_quality as quality
from tests import test_conversation_documents as docs

chat, projection, send, versions = docs.chat, docs.projection, docs.send, docs.versions


def history(chat):
    with chat.store._connect() as db:
        db.execute("BEGIN")
        return conversations.view(db, "owner", chat.routes, service=chat.service)["messages"]


@pytest.mark.parametrize("verb", ["办理第二条", "处理第二项", "办理这条", "办理第2项"])
@pytest.mark.parametrize("addition", ["，顺便把通知润色", "并提交", "，同时处理第三条"])
def test_c06_incompatible_business_never_generates(chat, projection, verb, addition):
    reply = send(chat, 10, verb + addition)
    assert "分开" in reply["directReply"]
    assert not projection["calls"] and not versions(chat)


@pytest.mark.parametrize("reverse", [True, False])
def test_c06_typed_target_and_negation(chat, projection, reverse):
    prompts = [("起草一份通知", "通知A"), ("写一封邮件", "邮件B")]
    for i, (prompt, text) in enumerate(prompts[::-1] if reverse else prompts, 1):
        send(chat, 10 * i, prompt, text)
    editing = send(chat, 30, "把通知改为三点", "通知修订")
    assert [item["answer"] for item in editing["history"]] == ["通知A"]
    before = versions(chat)
    send(chat, 40, "请不要修改上一版，解释这个词", "词义")
    assert versions(chat) == before
    send(chat, 50, "再起草一份通知", "通知C")
    assert "唯一文稿" in send(chat, 60, "把通知改为三点")["directReply"]


def test_c02_c03_d06_revoke_old_directory_without_hiding_unrelated_draft(chat, projection):
    projection["selection"] = {"skill": {"id":"review"}, "proof":{"binding_id":"record"},
                               "instructions":"private", "clearHistory":True}
    send(chat, 10, "读取", "受限材料")
    projection["selection"] = {}
    send(chat, 20, "重写", "受限文稿", reply=11)
    code = next(x["document"]["id"] for x in history(chat) if x.get("document"))
    send(chat, 30, "文稿命名为「受限标题」")
    send(chat, 40, "新写一封邮件", "无关正文")
    other = versions(chat)[-1]["id"]
    assert code in send(chat, 50, "查看文稿版本")["directReply"]
    projection["granted"] = False
    visible = history(chat)
    assert all(code not in msg["text"] and "受限" not in msg["text"] for msg in visible)
    assert any(other in msg["text"] for msg in visible)
    assert other in send(chat, 60, "查看文稿版本")["directReply"]
    assert "核对" in send(chat, 70, f"文稿 {code} 第 1 版润色")["directReply"]


@pytest.mark.parametrize("parent", ["missing", None, "cycle", "other", "digest", "epoch"])
def test_d05_invalid_chain_not_reclassified_as_ordinary(chat, projection, parent):
    send(chat, 10, "起草一份通知", "第一版")
    send(chat, 20, "润色上一版", "第二版")
    send(chat, 30, "缩短上一版", "第三版")
    with chat.store._connect() as db:
        if parent == "cycle":
            db.execute("UPDATE conversation_documents SET parent=turn WHERE ordinal=2")
        elif parent == "other":
            db.execute("UPDATE conversation_documents SET document='FOREIGN' WHERE ordinal=2")
        elif parent == "digest":
            db.execute("UPDATE conversation_documents SET digest='bad' WHERE ordinal=2")
        elif parent == "epoch":
            db.execute("UPDATE conversation_turns SET epoch=epoch+1 WHERE id IN "
                       "(SELECT turn FROM conversation_documents WHERE ordinal=2)")
        else:
            db.execute("UPDATE conversation_documents SET parent=? WHERE ordinal=2", (parent,))
    assert "核实" in send(chat, 40, "请润色", reply=31)["directReply"]
    with chat.store._connect() as db:
        assert db.execute("SELECT count(*) FROM conversation_documents").fetchone()[0] == 3


def test_d04_web_origin_without_delivery_and_q07_supplemental_view(chat, projection):
    result = send(chat, 10, "起草一份通知", "完整原文", delivered=False)
    code = versions(chat)[0]["id"]
    with chat.store._connect() as db:
        db.execute("UPDATE conversation_turns SET channel='web' WHERE id=?", (result["turnId"],))
    assert code not in send(chat, 20, "查看文稿版本")["directReply"]
    assert "请核对" in send(chat, 30, f"文稿 {code} 第 1 版润色")["directReply"]


def test_q07_origin_delivery_not_replaced_by_web_view(chat, projection):
    send(chat, 10, "请问天气", "普通答复", delivered=False)
    with chat.store._connect() as db:
        from agentbridge.core import conversation_context
        state = conversations.view(db, "owner", chat.routes, service=chat.service)
        conversation_context.presented(db, "owner", chat.routes, dict(context=state["context"],expectedRevision=state["revision"]))
        db.execute("CREATE TEMP TABLE skill_load_events(user_subject, dedupe_key, payload_json)")
        event, = quality.events(db, "owner")
    assert event["anyPresented"] and not event["presented"]
    assert event["delivery"] == "unknown"


def test_q07_cutoff_and_complete_original(chat, projection):
    import time
    from hashlib import sha256

    send(chat, 10, "起草一份通知", "独立通知", delivered=False)
    earlier = time.time()
    assert chat.call("present", 10, answerHash=sha256("独立通知".encode()).hexdigest(),
                     complete=True, messageIds=[11])["allowed"]
    with chat.store._connect() as db:
        db.execute("CREATE TEMP TABLE skill_load_events(user_subject, dedupe_key, payload_json)")
        late, = quality.events(db, "owner")
        before, = quality.events(db, "owner", as_of=earlier)
    assert before["delivery"] == "unknown" and not before["anyPresented"]
    assert late["delivery"] == "complete" and late["anyPresented"]
    assert quality.measure([late])[0]["missingDelivery"] == 0
    assert quality.measure([before])[0]["missingDelivery"] == 1


def test_d04_directory_then_explicit_read_and_edit(chat, projection):
    send(chat, 10, "写一封邮件", "原文")
    code = versions(chat)[0]["id"]
    assert code in send(chat, 20, "查看文稿版本")["directReply"]
    snap = versions(chat)
    assert send(chat, 30, f"查看文稿 {code} 第 1 版正文")["directReply"] == "原文"
    assert snap == versions(chat)
    assert send(chat, 40, f"取文稿 {code} 第 1 版润色", "新稿")["history"][0]["answer"] == "原文"


def test_c06_deny_ambiguous_objects_before_selection(chat, projection):
    for n, prompt in enumerate(["把通知润色，同时将邮件改写", "处理第二条事情顺便润色"], 1):
        assert send(chat, n * 10, prompt)["directReply"]
    assert not projection["calls"]


def test_reselect_after_document_pause(chat, projection, monkeypatch):
    from agentbridge.core.conversation_controls import ENV
    send(chat, 10, "起草一份通知", "原文")
    monkeypatch.setenv(ENV, "document-edit")
    assert "暂停" in send(chat, 20, "把通知改为三点")["directReply"]
    assert len(versions(chat)) == 1
    monkeypatch.delenv(ENV)
    assert send(chat, 30, "把通知改为三点", "新稿")["history"][0]["answer"] == "原文"
    assert len(versions(chat)) == 2


@pytest.mark.parametrize("request_text", [
    "把通知缩成三点", "把通知改得正式些", "把通知补充一下", "请将这份通知调整为三点",
    "把通知的内容精简", "重新润色那份通知", "将通知写得正式些",
])
def test_c06_all_supported_edits_share_the_same_object(chat, projection, request_text):
    send(chat, 10, "起草一份通知", "通知A")
    send(chat, 20, "写一封邮件", "邮件B")
    result = send(chat, 30, request_text, "通知C")
    assert [v["answer"] for v in result["history"]] == ["通知A"]
    assert versions(chat)[2]["id"] == versions(chat)[0]["id"]


def test_different_explicit_objects_and_negation_scope(chat, projection):
    send(chat, 10, "起草一份通知", "通知A")
    send(chat, 20, "写一封邮件", "邮件B")
    a, b = versions(chat)
    for n, command in enumerate([
        "把通知和邮件都改为三点",
        f"修改文稿 {a['id']} 第 1 版，同时修改文稿 {b['id']} 第 1 版",
        "把文稿「初春」和文稿「春季」都改成三段",
    ], 3):
        assert "分开" in send(chat, 10 * n, command)["directReply"]
    send(chat, 60, "请不要对上一版做任何修改，解释这个词", "词义")
    assert versions(chat) == [a, b]


@pytest.mark.parametrize("text", ["关于通知，改成三点", "上次的通知，请缩成三点", "关于通知，请改短上一版"])
def test_c06_clause_does_not_drop_explicit_object(chat, projection, text):
    send(chat, 10, "起草一份通知", "A")
    send(chat, 20, "写一封邮件", "B")
    assert send(chat, 30, text, "C")["history"] == [{"prompt": "起草一份通知", "answer": "A"}]
    assert versions(chat)[2]["id"] == versions(chat)[0]["id"]


@pytest.mark.parametrize("text", ["不要修改，解释上一版的意思", "请不要修改，请解释通知"])
def test_c06_negative_scope_across_clauses(chat, projection, text):
    send(chat, 10, "起草一份通知", "A")
    send(chat, 20, "写一封邮件", "B")
    before = versions(chat)
    send(chat, 30, text, "解释")
    assert versions(chat) == before


def test_d05_missing_record_does_not_erase_document_identity(chat, projection):
    send(chat, 10, "起草一份通知", "A")
    send(chat, 20, "润色上一版", "B")
    with chat.store._connect() as db:
        db.execute("DELETE FROM conversation_documents WHERE ordinal=2")
    assert "核实" in send(chat, 30, "请润色", reply=21)["directReply"]
    assert len(versions(chat)) == 1


def test_c02_missing_directory_evidence_hides_old_directory(chat, projection):
    send(chat, 10, "起草一份通知", "A")
    send(chat, 20, "文稿命名为「受限标题」")
    page = send(chat, 30, "查看文稿版本")
    assert "受限标题" in page["directReply"]
    with chat.store._connect() as db:
        db.execute("UPDATE conversation_turn_contexts SET options=json_remove(options,'$.versionList') WHERE turn=?",
                   (page["turnId"],))
    assert all(item["seq"] not in (5, 6) for item in history(chat))


def test_d04_explicit_read_receipt_points_back_to_its_version(chat, projection):
    send(chat, 10, "起草一份通知", "A")
    code = versions(chat)[0]["id"]
    send(chat, 20, "写一封邮件", "B")
    assert send(chat, 30, f"查看文稿 {code} 第 1 版正文")["directReply"] == "A"
    assert send(chat, 40, "请润色", "C", reply=31)["history"][0]["answer"] == "A"
    assert versions(chat)[2]["id"] == code


@pytest.mark.parametrize("corruption", ["line", "proof", "source"])
def test_c02_d06_directory_cannot_swap_content_or_sources(chat, projection, corruption):
    send(chat, 10, "起草一份通知", "A")
    send(chat, 20, "写一封邮件", "B")
    page = send(chat, 30, "查看文稿版本")
    assert "文稿版本" in page["directReply"]
    key = (page["turnId"],)
    with chat.store._connect() as db:
        if corruption == "line":
            db.execute("UPDATE conversation_turns SET answer=replace(answer,'当前','撤权标题') WHERE id=?", key)
        else:
            field = "$.versionList" if corruption == "proof" else "$.versionList.entries[0].sources[0]"
            db.execute("UPDATE conversation_turn_contexts SET options=json_set(options,?,0) WHERE turn=?",
                       (field, *key))
    assert all(m["seq"] not in (5, 6) for m in history(chat))
    assert "文稿版本" in send(chat, 40, "查看文稿版本")["directReply"]


@pytest.mark.parametrize("fmt", [
    "请润色文稿 {code}", "请将文稿 {code} 改为三点", "请润色文稿 {code} 第一版",
    "文稿{code}的第１版，请改短", "请润色稿件{code}的当前版", "改短文稿编号 {code}",
])
def test_d03_explicit_identity_never_falls_back_to_recent(chat, projection, fmt):
    send(chat, 10, "起草一份通知", "A")
    send(chat, 20, "写一封邮件", "B")
    a, b = versions(chat)
    result = send(chat, 30, fmt.format(code=a["id"]), "A2")
    assert [item["answer"] for item in result["history"]] == ["A"]
    assert versions(chat)[2]["id"] == a["id"] and versions(chat)[1] == b


@pytest.mark.parametrize("prompt", [
    "不要润色，解释这个词", "不要修改，解释这个词", "请不要润色，解释这一版的意思",
    "不用再改短，说明原意", "不要再做任何修改，解释这个词",
])
def test_c06_independent_prohibition_does_not_edit_recent(chat, projection, prompt):
    send(chat, 10, "起草一份通知", "A")
    send(chat, 20, "写一封邮件", "B")
    before = versions(chat)
    result = send(chat, 30, prompt, "词义")
    assert versions(chat) == before
    assert result["history"] == []


@pytest.mark.parametrize("fmt", [
    "润色文稿 {a} 和文稿 {b}", "请润色文稿 {a} 第零版", "改短文稿 000000000",
    "请改短文稿 {a}0", "修改文稿 {a} 第 99999999 版", "文稿 {a} 第三版改短", "请将文稿 {a} 第2版改短",
])
def test_d03_unresolved_identifier_never_edits_a_different_version(chat, projection, fmt):
    send(chat, 10, "起草一份通知", "A")
    send(chat, 20, "写一封邮件", "B")
    a, b = versions(chat)
    assert send(chat, 30, fmt.format(a=a["id"], b=b["id"]))["directReply"]
    assert versions(chat) == [a, b]
