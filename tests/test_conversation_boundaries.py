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


@pytest.mark.parametrize("damage", ["derived_prov", "self_prov", "reference", "memory_source"])
def test_c02_c03_broken_provenance_or_derived_edges_fail_closed(chat, projection, damage):
    from agentbridge.core import conversation_decisions as decisions
    from tests import test_conversation_memory as mem

    if damage == "memory_source":
        mem.enable(chat)
        mem.save(chat, "length", "short")
        turn = send(chat, 10, "我的对话详略偏好是什么？")
        with chat.store._connect() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (turn["turnId"],)).fetchone()
            assert decisions.permitted(db, chat.service, row)
            db.execute("DELETE FROM conversation_memory_sources WHERE turn=?", (turn["turnId"],))
            assert not decisions.permitted(db, chat.service, row)
        assert not any("简短" in m["text"] for m in history(chat))
        return

    projection["selection"] = {
        "skill": {"id": "review"},
        "proof": {"binding_id": "record"},
        "instructions": "private",
        "clearHistory": True,
    }
    src = send(chat, 10, "读取", "受限材料")
    projection["selection"] = {}
    derived = send(chat, 20, "重写", "受限文稿", reply=11)
    with chat.store._connect() as db:
        db.execute("BEGIN")
        src_row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (src["turnId"],)).fetchone()
        der_row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (derived["turnId"],)).fetchone()
        assert decisions.permitted(db, chat.service, src_row)
        assert decisions.permitted(db, chat.service, der_row)
        if damage == "derived_prov":
            db.execute("DELETE FROM conversation_provenance WHERE turn=?", (derived["turnId"],))
            projection["granted"] = False
            assert not decisions.permitted(db, chat.service, der_row)
        elif damage == "self_prov":
            db.execute("DELETE FROM conversation_provenance WHERE turn=?", (src["turnId"],))
            assert not decisions.permitted(db, chat.service, src_row)
            assert not decisions.permitted(db, chat.service, der_row)
        elif damage == "reference":
            db.execute("DELETE FROM conversation_references WHERE turn=?", (derived["turnId"],))
            assert not decisions.permitted(db, chat.service, der_row)
    assert all("受限文稿" not in m["text"] for m in history(chat))


def test_c04_ben_tiao_xiao_xi_restricts_scope_and_strips_memory_and_history(chat, projection):
    from agentbridge.core import conversation_compaction as compaction
    from tests import test_conversation_memory as mem

    for text in (
        "请写周报，仅根据本条消息中的两句话。联调已完成。测试已通过。",
        "只凭本消息的两句话写周报：联调已完成，测试已通过。",
        "限这一条消息里的内容总结：一已完成，二已验证。",
    ):
        assert compaction.only_current(text)
    mem.enable(chat)
    mem.save(chat, "report", "first")
    mem.save(chat, "length", "short")
    send(chat, 10, "星桥项目交付日约定为周三。", "收到")
    result = send(chat, 20, "请写周报，仅根据本条消息中的两句话。联调已完成。测试已通过。", "周报初稿")
    assert result["history"] == []
    assert "先写结论" not in str(result) and "简短" not in str(result) and "周三" not in str(result)


def test_c06_parallel_draft_creation_meta_explain_and_negation(chat, projection):
    parallel = send(chat, 10, "起草一份通知，同时写一份周报")
    assert "分开" in parallel["directReply"] and not versions(chat)
    send(chat, 20, "起草一份通知", "通知初稿")
    before = versions(chat)
    for n, prompt in enumerate(
        (
            "解释「把通知改短」是什么意思",
            "解释一下把通知改短这条指令",
            "这份通知不需要修改，说明一下要点",
            "不润色上一版，只说明原意",
        ),
        3,
    ):
        reply = send(chat, n * 10, prompt, "仅解释")
        assert "directReply" not in reply
        assert versions(chat) == before


def test_d03_chinese_numeral_version_guillemet_title_and_bad_ordinal(chat, projection):
    send(chat, 10, "起草一份通知", "第一版内容")
    send(chat, 20, "润色上一版", "第二版内容")
    send(chat, 30, "缩短上一版", "第三版内容")
    edited = send(chat, 40, "把第二版改短", "基于第二版修订")
    assert [item["answer"] for item in edited["history"]] == ["第二版内容"]
    before = versions(chat)
    bad = send(chat, 50, "把第零版改短")
    assert bad["directReply"] and versions(chat) == before
    send(chat, 60, "起草一份公告", "蓝桥初稿")
    blue_id = versions(chat)[-1]["id"]
    assert "已命名" in send(chat, 70, "文稿命名为《蓝桥》")["directReply"]
    send(chat, 80, "写一封邮件", "无关邮件")
    by_book_title = send(chat, 90, "把《蓝桥》改短", "蓝桥二版")
    assert [item["answer"] for item in by_book_title["history"]] == ["蓝桥初稿"]
    assert versions(chat)[-1]["id"] == blue_id


def test_d04_queued_edit_preserves_intake_head_ambiguity(chat, projection):
    import time
    from hashlib import sha256

    send(chat, 10, "起草一份通知", "通知A")
    send(chat, 20, "起草一份通知", "通知B")
    a_id = versions(chat)[0]["id"]
    p1 = f"把文稿 {a_id} 改短"
    p2 = "把通知改短"
    now = int(time.time()) + 10
    assert chat.call("receive", 30, inputHash=sha256(p1.encode()).hexdigest(), receivedAt=now)["mode"] == "shared"
    assert chat.call("receive", 40, inputHash=sha256(p2.encode()).hexdigest(), receivedAt=now + 1)["mode"] == "shared"
    r1 = chat.call("open", 30, message=p1, skillProtocol=1)
    docs.finish(chat, 30, r1, "通知A第二版")
    r2 = chat.call("open", 40, message=p2, skillProtocol=1)
    assert "唯一文稿" in r2["directReply"]
    assert all(v["id"] == a_id or v["version"] == 1 for v in versions(chat))


def test_d04_web_unpresented_view_cannot_authorize_document_edit_or_read(chat, projection):
    import secrets
    from agentbridge.core import conversation_context, conversation_decisions as decisions, conversation_turns as turns
    from agentbridge.core.store_transactions import store_transaction

    first = send(chat, 10, "起草一份通知", "通知原文", delivered=False)
    code = versions(chat)[0]["id"]
    with store_transaction(chat.store) as db:
        db.execute("UPDATE conversation_turns SET channel='web' WHERE id=?", (first["turnId"],))

    chat.routes["web-pi"] = dict(
        id="web-pi",
        instanceId="pi-1",
        channel="web",
        hostType="pi",
        key="web:pi-1",
        credential="pi",
        generation="first",
        label="pi",
    )

    def web_turn(prompt, *, attest):
        run = secrets.token_hex(8)
        with store_transaction(chat.store) as db:
            db.execute("INSERT OR IGNORE INTO conversation_members VALUES(?,?,?)", (chat.cid, "web-pi", "first"))
            state = conversations.view(db, "owner", chat.routes, service=chat.service)
            if attest:
                conversation_context.presented(
                    db, "owner", chat.routes, {"expectedRevision": state["revision"], "context": state["context"]}
                )
            tid = turns._enqueue(
                db, "owner", chat.cid, chat.routes, "web-pi", run, turns._hash(prompt), prompt,
                dispatch="disp-" + run, context=state["context"],
            )
            row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
            claim = decisions.claim(db, row, run, prompt)
        return decisions.resolve_claim(chat.store, chat.service, "pi", "pi", claim)

    blocked_read = web_turn(f"查看文稿 {code} 第 1 版正文", attest=False)
    assert "directReply" in blocked_read and "通知原文" not in blocked_read["directReply"]
    blocked_code_edit = web_turn(f"文稿 {code} 第 1 版润色", attest=False)
    assert "directReply" in blocked_code_edit
    blocked_edit = web_turn("把通知改短", attest=False)
    assert "directReply" in blocked_edit
    allowed_read = web_turn(f"查看文稿 {code} 第 1 版正文", attest=True)
    assert allowed_read["directReply"] == "通知原文"
    allowed_edit = web_turn(f"文稿 {code} 第 1 版润色", attest=True)
    assert "directReply" not in allowed_edit
    assert [item["answer"] for item in allowed_edit["history"]] == ["通知原文"]


