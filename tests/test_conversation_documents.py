"""Exact source versioning and scoped Telegram replies across isolated host intakes."""

import time
from hashlib import sha256

from agentbridge.core import conversations as conv
from tests import test_conversation_turns as queue

chat, projection, _answer = queue.chat, queue.projection, queue._answer


def send(chat, n, prompt, answer=None, *, host="pi", reply=None, delivered=True, stamp=None):
    raw = sha256(prompt.encode()).hexdigest()
    assert (
        chat.call(
            "receive",
            n,
            host=host,
            inputHash=raw,
            receivedAt=stamp or int(time.time()) + 2,
            **({"replyTo": reply} if reply else {}),
        )["mode"]
        == "shared"
    )
    result = chat.call("open", n, host=host, message=prompt, skillProtocol=1)
    return finish(chat, n, result, answer, host=host, delivered=delivered)


def finish(chat, n, result, answer, *, host="pi", delivered=True):
    assert result["mode"] == "shared"
    pin = {k: result[k] for k in ("turnId", "snapshotId")}
    if answer is None:
        answer = result["directReply"]
        assert chat.call("finish", n, answer=answer, host=host, **pin)["allowed"]
    else:
        assert "directReply" not in result
        _answer(chat, n, result, pin, answer, host=host)
    if delivered:
        assert chat.call(
            "present",
            n,
            host=host,
            answerHash=sha256(answer.encode()).hexdigest(),
            complete=True,
            messageIds=[n + 1],
        )["allowed"]
    return result


def versions(chat):
    with chat.store._connect() as db:
        return [
            m["document"]
            for m in conv.view(db, "owner", chat.routes, service=chat.service)["messages"]
            if m.get("document")
        ]


def test_change_host_and_select_the_exact_root(chat, projection):
    send(chat, 10, "起草一份周报", "文稿 A")
    second = send(chat, 20, "把上一版缩成三点", "文稿 B", host="nanobot")
    assert [p["answer"] for p in second["history"]] == ["文稿 A"]
    third = send(chat, 30, "第二点补上日期", "文稿 C")
    assert [p["answer"] for p in third["history"]] == ["文稿 B"]
    root = send(chat, 40, "将最初版本改写成两点", "文稿 D", host="nanobot")
    assert [p["answer"] for p in root["history"]] == ["文稿 A"]
    listed = versions(chat)
    assert len({r["id"] for r in listed}) == 1
    assert [r["version"] for r in listed] == [1, 2, 3, 4]
    assert [r["state"] for r in listed] == ["previous"] * 3 + ["current"]
    restored = send(chat, 50, "撤回这次修改")
    assert restored["directReply"] == "文稿 A" and restored["history"] == []
    assert versions(chat)[-1]["version"] == 5


def test_telegram_quote_requires_a_matching_whole_receipt(chat, projection):
    send(chat, 10, "写一封邮件", "原文")
    send(chat, 20, "另一件事", "不应出现在引用中")
    actual = send(chat, 30, "加上说明", "新原文", reply=11)
    assert actual["history"] == [{"prompt": "写一封邮件", "answer": "原文"}]
    missing = send(chat, 40, "加上说明", reply=11, host="nanobot")
    assert "未能核实" in missing["directReply"]
    send(chat, 50, "另一件事", "未交付的回复", delivered=False)
    assert "未能核实" in send(chat, 60, "再改写", reply=51)["directReply"]
    assert "文稿" in send(chat, 70, "查看文稿版本")["directReply"]


def test_concurrent_rewrites_keep_both_versions_until_explicit_selection(chat, projection):
    send(chat, 10, "起草备忘", "A")
    for i in (20, 30):
        assert (
            chat.call("receive", i, inputHash=sha256("缩短上一版".encode()).hexdigest())["mode"] == "shared"
        )
    for i, answer in ((20, "B"), (30, "C")):
        result = chat.call("open", i, message="缩短上一版", skillProtocol=1)
        assert result["history"] == [{"prompt": "起草备忘", "answer": "A"}]
        finish(chat, i, result, answer)
    a, b, c = versions(chat)
    assert b["state"] == "current" and c["state"] == "alternative"
    assert "并行" in send(chat, 40, "修改上一版")["directReply"]
    assert "切回" in send(chat, 50, "切回文稿 " + a["id"] + " 第 3 版")["directReply"]
    edited = send(chat, 60, "缩短上一版", "D")
    assert [h["answer"] for h in edited["history"]] == ["C"]
    assert versions(chat)[-1]["state"] == "current"


def test_never_quote_a_revoked_version_or_reuse_a_cleared_reference(chat, projection):
    projection["selection"] = {
        "skill": {"id": "review"},
        "proof": {"binding_id": "record"},
        "instructions": "private",
        "clearHistory": True,
    }
    send(chat, 10, "读取", "受限原文")
    projection["selection"] = {}
    send(chat, 20, "重写", "受限稿", reply=11)
    projection["granted"] = False
    assert versions(chat) == []
    assert "核实" in send(chat, 30, "修改", reply=21)["directReply"]
    chat.management("clear")
    with chat.store._connect() as db:
        for table in ("conversation_documents", "conversation_references"):
            assert db.execute("SELECT count(*) FROM " + table).fetchone()[0] == 0


def test_regular_text_can_be_kept_manually(chat, projection):
    send(chat, 10, "谈谈这个问题", "普通回复")
    assert not versions(chat)
    assert "已保留" in send(chat, 20, "保留为文稿", reply=11)["directReply"]
    assert len(versions(chat)) == 1
    assert send(chat, 30, "改短上一版", "短稿")["history"] == [
        {"prompt": "谈谈这个问题", "answer": "普通回复"}
    ]


def test_new_draft_and_project_correction_do_not_adopt_a_document(chat, projection):
    send(chat, 10, "起草一份通知", "旧稿")
    send(chat, 20, "项目统计周期改成自然周", "已更正")
    assert len(versions(chat)) == 1
    assert send(chat, 30, "把这份通知改短", "短稿")["history"] == [
        {"prompt": "起草一份通知", "answer": "旧稿"}
    ]
    assert not send(chat, 40, "新写一份通知", "独立稿")["history"]
    assert "唯一文稿" in send(chat, 50, "把这份通知改短")["directReply"]
    result = send(chat, 60, "根据所引旧稿另写一份通知", "新分支", reply=11)
    assert [v["answer"] for v in result["history"]] == ["旧稿"]
    roots = [v["id"] for v in versions(chat) if v["state"] == "current"]
    assert len(set(roots)) == 3


def test_named_drafts_match_exactly_and_collision_requires_selection(chat, projection):
    for i, title in enumerate(("蓝桥", "蓝桥二", "蓝桥")):
        send(chat, i * 20 + 10, "起草一份通知", str(i))
        assert "已命名" in send(chat, i * 20 + 20, f"文稿命名为「{title}」")["directReply"]
    assert "唯一文稿" in send(chat, 70, "把文稿「蓝」改短")["directReply"]
    assert "唯一文稿" in send(chat, 80, "把文稿「蓝桥」改短")["directReply"]
    assert "切回" in send(chat, 90, "切回文稿「蓝桥二」")["directReply"]
    result = send(chat, 100, "改短上一版", "新的第二份")
    assert [v["answer"] for v in result["history"]] == ["1"]
    assert [v["state"] for v in versions(chat)] == ["current", "previous", "current", "current"]


def test_version_must_have_been_presented_at_admission(chat, projection):
    send(chat, 10, "起草一份通知", "原文")
    send(chat, 20, "请把上一版改短", "未送达", delivered=False)
    code = versions(chat)[0]["id"]
    assert "请核对" in send(chat, 30, f"请把文稿 {code} 第 2 版改短")["directReply"]
    assert "第 2 版 ·" not in send(chat, 40, "查看文稿版本")["directReply"]
    assert "变化" in send(chat, 50, f"切回文稿 {code} 第 1 版")["directReply"]


def test_two_queued_root_edits_and_stale_restore(chat, projection):
    send(chat, 10, "起草一份通知", "原文")
    send(chat, 20, "把上一版改短", "第二版")
    code = versions(chat)[0]["id"]
    requests = ["从初稿改写", "从初稿改写", f"切回文稿 {code} 第 1 版", "撤回这次修改"]
    for i, text in enumerate(requests, 3):
        assert chat.call("receive", i * 10, inputHash=sha256(text.encode()).hexdigest())["mode"] == "shared"
    for i, text in enumerate(requests, 3):
        result = chat.call("open", i * 10, message=text, skillProtocol=1)
        if i < 5:
            assert result["history"][0]["answer"] == "原文"
            finish(chat, i * 10, result, str(i))
        else:
            assert result.get("directReply") and "已切回" not in result["directReply"]
            finish(chat, i * 10, result, None)
    assert [v["state"] for v in versions(chat)] == ["previous", "previous", "current", "alternative"]


def test_long_version_chain_pages_remain_stable_and_broken_parent_fails(chat, projection):
    import re

    send(chat, 10, "起草一份通知", "最早原文")
    code = versions(chat)[0]["id"]
    n = 10
    for i in range(2, 202):
        n += 10
        send(chat, n, "上一版改短", f"改写{i}")
        if i in (31, 61, 201):
            n += 10
            page = send(chat, n, "查看文稿版本")["directReply"]
            found = []
            while True:
                found.extend(map(int, re.findall(r"第 (\d+) 版 ·", page)))
                cursor = re.search(r"继续查看文稿版本 (\d+)", page)
                if not cursor:
                    break
                if i == 201 and len(found) == 30:
                    n += 10
                    send(chat, n, f"文稿 {code} 第 201 版改短", "插入同稿新版本")
                    n+=10
                    send(chat, n, "起草一份新邮件", "插入另一稿")
                n += 10
                page = send(chat, n, cursor[0])["directReply"]
            assert found == list(range(i, 0, -1))
            n += 10
            assert "切回" in send(chat, n, f"切回文稿 {code} 第 {i} 版")["directReply"]
    for action in ["取最初版润色", f"文稿 {code} 第 1 版润色"]:
        n += 10
        response = send(chat, n, action, "原文的子版")
        assert [item["answer"] for item in response["history"]] == ["最早原文"]
    n += 10
    assert send(chat, n, "恢复上一版")["directReply"] == "最早原文"
    with chat.store._connect() as db:
        db.execute("UPDATE conversation_documents SET parent='missing' WHERE ordinal=80")
    assert "请核对" in send(chat, n + 10, f"文稿 {code} 第 201 版润色")["directReply"]


def test_legacy_display_code_collision_cannot_change_another_owner(chat,projection,monkeypatch):
    from agentbridge.core import conversation_document_scope as scope
    from agentbridge.core.store_transactions import store_transaction
    from types import SimpleNamespace
    send(chat,10,"起草一份通知","本人原文")
    code=versions(chat)[0]["id"]
    with store_transaction(chat.store) as db:
        # Legacy import: the global (code, ordinal) key still permits two
        # different owners to have roots with distinct ordinals.
        source=dict(db.execute("SELECT * FROM conversation_turns").fetchone())
        source.update(subject="other",id="outsider",ticket=source["ticket"]+1,
            request_key="foreign",run="foreign",answer="他人文稿")
        db.execute("INSERT INTO conversation_turns ("+",".join(source)+") VALUES ("+",".join("?"*len(source))+")",list(source.values()))
        db.execute("INSERT INTO conversation_documents VALUES('outsider',?,4,NULL,'current','foreign',NULL)",(code,))
    assert "请核对" in send(chat,20,f"切回文稿 {code} 第 4 版")["directReply"]
    assert "已切回" in send(chat,30,f"切回文稿 {code} 第 1 版")["directReply"]
    with chat.store._connect() as db:
        assert tuple(db.execute("SELECT state,digest FROM conversation_documents WHERE turn='outsider'").fetchone())==("current","foreign")
        codes=iter([code,"21FF22EE"])
        monkeypatch.setattr(scope,"secrets",SimpleNamespace(token_hex=lambda _:next(codes)))
        assert scope.new_code(db)=="21FF22EE"


def test_revoked_title_disappears_from_list_and_selection(chat,projection):
    projection["selection"]={"skill":{"id":"review"},"proof":{"binding_id":"record"},
                             "instructions":"private","clearHistory":True}
    send(chat,10,"读取","受限原文")
    projection["selection"]={}
    send(chat,20,"重写","受限文稿",reply=11)
    send(chat,30,"文稿命名为「内部标题」")
    assert "内部标题" in send(chat,40,"查看文稿版本")["directReply"]
    projection["granted"]=False
    assert "内部标题" not in send(chat,50,"查看文稿版本")["directReply"]
    assert "唯一文稿" in send(chat,60,"切回文稿「内部标题」")["directReply"]
