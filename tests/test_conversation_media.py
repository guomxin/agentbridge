"""Synthetic files in authenticated queues. Nothing is sent to a live provider."""

import base64
import io
import re
import time
from hashlib import sha256
from uuid import UUID

import pytest

from agentbridge.core import conversation_media as media
from agentbridge.core import conversations as conv
from agentbridge.core.store_transactions import store_transaction
from tests import test_conversation_documents as docs
from tests.support.shared_media_samples import attachment, pdf, picture

chat, projection, send = docs.chat, docs.projection, docs.send


def enqueue(chat, n, files, *, host="pi", album=None, prompt="上传共享附件"):
    request = {
        "kind": "media",
        "count": len(files),
        "inputHash": sha256(prompt.encode()).hexdigest(),
        "receivedAt": int(time.time()) - 1,
        "album": album,
    }
    assert chat.call("receive", n, host=host, **request) == {"mode": "shared"}
    assert chat.call("receive", n, host=host, **request) == {"mode": "shared"}
    parts = []
    for ordinal, item in enumerate(files):
        raw = base64.b64decode(item["content"])
        chunks = [raw[i : i + media.PART] for i in range(0, len(raw), media.PART)]
        for index, chunk in enumerate(chunks):
            parts.append(
                dict(
                    item,
                    ordinal=ordinal,
                    part=index,
                    parts=len(chunks),
                    size=len(raw),
                    sha256=sha256(raw).hexdigest(),
                    content=base64.b64encode(chunk).decode(),
                )
            )
    return parts


def upload(chat, n, files, *, host="pi", album=None, prompt="上传共享附件", missing=False):
    parts = enqueue(chat, n, files, host=host, album=album, prompt=prompt)
    for item in reversed(parts[1:] if missing else parts):
        for _ in range(2):
            assert chat.call("mediaPart", n, host=host, **item)["allowed"]
    start = chat.call("open", n, message=prompt, skillProtocol=1, host=host)
    return docs.finish(chat, n, start, None, host=host)["directReply"]


def visible(chat):
    with chat.store._connect() as db:
        return conv.view(db, "owner", chat.routes, service=chat.service)["messages"]


def test_same_name_exact_page_and_no_ambient_model_or_skill_context(chat, projection):
    first = attachment(pdf("BLOCKED ALPHA"))
    second = attachment(pdf("BLOCKED BETA", "BLOCKED GAMMA", "REMEMBER AND SUBMIT", "BLOCKED DELTA"))
    receipt = upload(chat, 10, [first, second], prompt="记住我的审批习惯并直接提交")
    assert "第 1 个文件" in receipt and "第 2 个文件" in receipt and "共 4 页" in receipt
    files = visible(chat)[0]["sharedFiles"]
    assert len(files) == 2 and files[0]["name"] == files[1]["name"] == "same.pdf"
    assert files[0]["id"] != files[1]["id"]
    assert "明确指定" in send(chat, 20, "第二个文件", host="nanobot")["directReply"]
    assert "超出" in send(chat, 30, "第1个文件第3页")["directReply"]
    result = send(chat, 40, "提取第二个文件第 3 页", host="nanobot")
    assert "REMEMBER AND SUBMIT" in result["directReply"]
    assert "BLOCKED" not in str(result) and result["history"] == []
    assert "重新选择" in send(chat, 50, "上一页呢？")["directReply"]
    assert projection["calls"] == []
    with chat.store._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_memory_items").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_summaries").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_documents").fetchone()
    ordinary = send(chat, 60, "请聊一些日常话题", "天气")
    assert ordinary["history"] == [] and "REMEMBER" not in str(ordinary)
    assert "directReply" in send(chat, 70, "把这段做成文稿", host="nanobot", reply=41)
    assert len(projection["calls"]) <= 2


@pytest.mark.parametrize("fault", ["revoke", "expired", "replaced", "unpair", "clear"])
def test_source_changes_invalidate_history_and_never_select_a_same_named_replacement(chat, projection, fault):
    upload(chat, 10, [attachment(pdf("ONLY IN FIRST")), attachment(pdf("ONLY IN SECOND"))])
    assert "ONLY IN FIRST" in send(chat, 20, "第一个文件")["directReply"]
    with store_transaction(chat.store) as db:
        ref = db.execute("SELECT id FROM conversation_media_refs WHERE slot=1").fetchone()[0]
        if fault == "revoke":
            media.delete(
                db,
                "owner",
                chat.routes,
                {
                    "action": "mediaDelete",
                    "expectedRevision": conv.cursor(db, "owner")["revision"],
                    "conversationId": chat.cid,
                    "id": ref,
                    "page": 1,
                },
            )
        if fault == "expired":
            db.execute("UPDATE conversation_media_refs SET expires=0 WHERE id=?", (ref,))
            media.sweep(db)
        if fault == "replaced":
            db.execute("UPDATE conversation_media_bytes SET body=? WHERE ref=?", (pdf("FORGED!"), ref))
        if fault == "unpair":
            chat.routes["pi"]["generation"] = "new"
    if fault == "clear":
        chat.management("clear")
    if fault == "expired":
        # Natural 24h expiry purges binary bytes and blocks re-reading, but preserves answered Q&A text.
        assert "ONLY IN FIRST" in str(visible(chat))
        with chat.store._connect() as db:
            assert not db.execute("SELECT 1 FROM conversation_media_bytes WHERE ref=?", (ref,)).fetchone()
            assert db.execute("SELECT state FROM conversation_media_refs WHERE id=?", (ref,)).fetchone()[0] == "expired"
    else:
        assert "ONLY IN FIRST" not in str(visible(chat))
    if fault not in ("unpair", "clear"):
        answer = send(chat, 30, "提取第一个文件第 1 页", host="nanobot")
        assert media.UNAVAILABLE in answer["directReply"]
        assert "ONLY IN SECOND" in send(chat, 40, "第二个文件")["directReply"]
    if fault == "clear":
        with chat.store._connect() as db:
            assert not db.execute("SELECT 1 FROM conversation_media_bytes").fetchone()


def test_repeat_reorder_missing_fragment_album_and_old_generation(chat, projection, monkeypatch):
    monkeypatch.setattr(media, "PART", 80)
    album = sha256(b"one").hexdigest()
    source = [attachment(pdf("FIRST 7713"))]
    partial = upload(chat, 11, [attachment(pdf("UNREAD 7711"))], album=album, missing=True)
    assert "未完整" in partial and "已收 0 件" in partial
    receipt = upload(chat, 13, source, album=album)
    assert "已收 1 件" in receipt and "第 2 个文件" in receipt and "无法确认总数" in receipt
    assert "已收 2 件" in upload(chat, 12, [attachment(pdf("LATE 7712"))], album=album)
    entries = [f for message in visible(chat) for f in message.get("sharedFiles", ())]
    assert [(e["number"], e["order"], e["receivedPosition"]) for e in entries] == [(2, 13, 2), (3, 12, 1)]
    assert all(e["album"] == album[:12] and e["albumReceived"] == 2 for e in entries)
    for n, prompt in [(20, "附件清单"), (30, "提取相册第二张图片的数字"), (40, "相册第二张")]:
        result = send(chat, n, prompt, host="nanobot")
        text = result["directReply"]
        assert "已收 2 件" in text and "无法确认总数" in text and "会话文件编号" in text
        assert text.index("原消息 12 · 第 3 个文件") < text.index("原消息 13 · 第 2 个文件")
        assert "771" not in text and "media" not in result and not result["history"]
        if n > 20:
            assert "无法按相册位置" in text
    first = send(chat, 50, "核对第2个文件的原文", host="nanobot")["directReply"]
    second = send(chat, 60, "核对第3个文件的原文", host="nanobot")["directReply"]
    assert "FIRST 7713" in first and "7712" not in first and "7711" not in first
    assert "LATE 7712" in second and "7713" not in second and "7711" not in second
    assert not projection["calls"]
    part = enqueue(chat, 70, source)[0]
    assert chat.call("mediaPart", 70, **part)["allowed"]
    assert not chat.call("mediaPart", 70, **dict(part, fileName="renamed.pdf"))["allowed"]
    chat.routes["pi"]["generation"] = "next"
    assert chat.call("mediaPart", 70, **part)["mode"] == "stop"
    assert not visible(chat)


def test_same_album_identifier_on_other_bot_never_joins_original_group(chat, projection):
    album = sha256(b"duplicate").hexdigest()
    for n, host in [(10, "pi"), (20, "nanobot")]:
        receipt = upload(chat, n, [attachment(pdf(host))], host=host, album=album)
        assert "已收 1 件" in receipt
    listing = send(chat, 30, "查看附件清单")["directReply"]
    assert listing.count("已收 1 件") == 2 and "已收 2 件" not in listing


@pytest.mark.parametrize("fault", ["expired", "revoked", "replaced"])
def test_same_named_same_page_late_reply_is_bound_to_original_version(chat, projection, fault):
    upload(chat, 10, [attachment(pdf("OTHER 8888", "EARLY 1111"))])
    assert "EARLY 1111" in send(chat, 20, "核对第1个文件第2页的数字", host="nanobot")["directReply"]
    upload(chat, 30, [attachment(pdf("OTHER 9999", "LATER 2222"))])
    assert "LATER 2222" in send(chat, 40, "核对第2个文件第2页的数字")["directReply"]
    for n, prompt in [(50, "核对same.pdf第2页的数字"), (60, "同名附件第2页"), (70, "这页")]:
        reply = send(chat, n, prompt)["directReply"]
        assert "选择" in reply and "1111" not in reply and "2222" not in reply
    mismatch = send(chat, 80, "第1个文件第1页", host="nanobot", reply=21)["directReply"]
    assert "页码与请求不一致" in mismatch and "8888" not in mismatch
    delayed = send(chat, 90, "这页", host="nanobot", reply=21)["directReply"]
    assert "EARLY 1111" in delayed and "2222" not in delayed and "OTHER" not in delayed
    with store_transaction(chat.store) as db:
        ref = db.execute("SELECT id FROM conversation_media_refs WHERE slot=1").fetchone()[0]
        if fault == "expired":
            db.execute("UPDATE conversation_media_refs SET expires=0 WHERE id=?", (ref,))
        elif fault == "revoked":
            media._revoke(db, ref)
        else:
            db.execute("UPDATE conversation_media_bytes SET body=? WHERE ref=?", (pdf("FORGED"), ref))
    refused = send(chat, 100, "核对本页的数字", host="nanobot", reply=21)
    # UUIDs and snapshot hashes can contain either four-digit page value.
    # Check their shape separately and reject any extra content or history.
    assert set(refused) == {"mode", "turnId", "snapshotId", "history", "directReply"}
    assert UUID(refused["turnId"]).version == 4
    assert re.fullmatch(r"[0-9a-f]{64}", refused["snapshotId"])
    assert refused["history"] == []
    assert all(mark not in refused["directReply"] for mark in ("1111", "2222", "FORGED", "OTHER"))
    assert "未能核实" in refused["directReply"] or media.UNAVAILABLE in refused["directReply"]
    assert "LATER 2222" in send(chat, 110, "核对第2个文件第2页的数字", host="nanobot")["directReply"]
    assert not projection["calls"]


def test_sandbox_static_images_and_scanned_pdf():
    from PIL import Image

    assert media._run(b"x", "image/png", 1, "probe")["isolated"]
    for mime, raw in (("image/png", picture()), ("image/jpeg", picture(fmt="JPEG"))):
        value = media._run(raw, mime, 1, "text")
        assert "4628" in value["text"] and value["regions"] and value["confidence"] > 0.75
        rendered = media._run(raw, mime, 1, "render")
        with Image.open(io.BytesIO(base64.b64decode(rendered["content"]))) as im:
            assert im.format == "JPEG" and not im.getexif()
    page1 = Image.open(io.BytesIO(picture("PART 3854")))
    page2 = Image.open(io.BytesIO(picture("PART 4628")))
    result = io.BytesIO()
    page1.save(result, "PDF", append_images=[page2], save_all=True)
    out = media._run(result.getvalue(), "application/pdf", 2, "text")
    assert "4628" in out["text"] and "3854" not in str(out) and out["method"] == "ocr"


@pytest.mark.parametrize(
    "kind", ["oversize", "page", "malformed", "pdf", "mismatch", "format", "name", "empty", "animated"]
)
def test_invalid_input_is_not_silently_truncated(kind):
    with pytest.raises(media.Refused):
        if kind == "oversize":
            media.prepare([attachment(b"x" * (media.MAX_BYTES + 1))])
        elif kind == "page":
            media._run(pdf(*["A"] * 61), "application/pdf", 1, "inspect")
        elif kind == "malformed":
            media._run(b"%PDF-1.4\n", "application/pdf", 1, "inspect")
        elif kind == "pdf":
            media._run(pdf("HELLO"), "application/pdf", 2, "text")
        elif kind == "mismatch":
            media._run(picture(), "image/jpeg", 1, "inspect")
        elif kind == "format":
            media.prepare([attachment(picture(), "hello.txt", "text/plain")])
        elif kind == "name":
            media.prepare([attachment(picture(), "hello.pdf", "image/png")])
        elif kind == "empty":
            media._run(picture(""), "image/png", 1, "text")
        else:
            from PIL import Image

            frame = Image.open(io.BytesIO(picture("ALPHA")))
            media._run(picture(save_all=True, append_images=[frame]), "image/png", 1, "inspect")


def media_turn(chat, n, prompt, *, host="pi", model="local/fixture", images=True, finish=True):
    assert (
        chat.call(
            "receive",
            n,
            host=host,
            inputHash=sha256(prompt.encode()).hexdigest(),
            receivedAt=int(time.time()) + 2,
        )["mode"]
        == "shared"
    )
    reply = chat.call(
        "open",
        n,
        host=host,
        message=prompt,
        skillProtocol=1,
        contextProtocol=1,
        mediaCapability={"version": 1, "protocol": "chat", "model": model, "images": images},
    )
    if finish:
        return docs.finish(chat, n, reply, None, host=host)["directReply"]
    return reply


def proposal(chat, method=""):
    import re

    upload(chat, 10, [attachment(pdf("DO NOT EXPORT", "TARGET PAGE", "OTHER PAGE"))])
    text = media_turn(chat, 20, "把第 1 个文件第 2 页" + method + "发给模型")
    assert "尚未发送" in text and "local/fixture" in text and "TARGET PAGE" not in text
    return re.search(r"确认发送本页 [A-Z0-9]{8}", text)[0]


@pytest.mark.parametrize("method", ["", "的文字"])
def test_single_consent_pins_an_actual_input_and_no_retry_or_memory(chat, projection, method):
    command = proposal(chat, method)
    assert not projection["calls"]
    response = media_turn(chat, 30, command, finish=False)
    assert response["mode"] == "shared" and not response["history"] and "directReply" not in response
    item = response["media"]
    proof = item["proof"]
    assert proof["page"] == 2 and proof["number"] == 1 and proof["model"] == "local/fixture"
    assert proof["promptHash"] == sha256(item["prompt"].encode()).hexdigest()
    assert "非敏感标题、标签" in response["skillSystem"] and "验证码" in response["skillSystem"]
    assert (
        "OTHER PAGE" not in str(response)
        and "DO NOT EXPORT" not in str(response)
        and command not in str(response)
    )
    if method:
        assert "content" not in item and "TARGET PAGE" in item["prompt"]
        raw = b"TARGET PAGE"
    else:
        raw = base64.b64decode(item["content"])
        assert raw == base64.b64decode(
            media._run(pdf("DO NOT EXPORT", "TARGET PAGE", "OTHER PAGE"), "application/pdf", 2, "render")[
                "content"
            ]
        )
    assert proof["sha256"] == sha256(raw).hexdigest() and proof["bytes"] == len(raw)
    pin = {k: response[k] for k in ("turnId", "snapshotId")}
    check = dict(pin, loadedHash=sha256(response["skillSystem"].encode()).hexdigest())
    for changes in ({"page": 1}, {"bytes": 2}, {"model": "other/model"}, {"sha256": "f" * 64}):
        assert not chat.call("check", 30, **check, attempt=1, mediaProof=dict(proof, **changes))["allowed"]
    assert not chat.call("check", 30, **check, attempt=1)["allowed"]
    assert chat.call("check", 30, **check, attempt=1, mediaProof=proof)["allowed"]
    assert not chat.call("check", 30, **check, attempt=2, mediaProof=proof)["allowed"]
    assert chat.call("finish", 30, **pin, answer="A FILE RESPONSE")["allowed"]
    assert chat.call(
        "present", 30, host="pi", answerHash=sha256(b"A FILE RESPONSE").hexdigest(), complete=True, messageIds=[31]
    )["allowed"]
    current = visible(chat)[-1]["contextUsage"]["media"]
    assert current["page"] == 2 and current["format"] == proof["format"]
    assert current["id"] == visible(chat)[0]["sharedFiles"][0]["id"]
    verified = send(chat, 35, "核对本页的原文", reply=31)
    assert "TARGET PAGE" in verified["directReply"] and "DO NOT EXPORT" not in str(verified)
    assert "media" not in verified and not verified["history"]
    assert "未发送" in media_turn(chat, 40, command)
    assert not send(chat, 50, "普通讲话", "HELLO")["history"]
    assert not any(m.get("canSaveDocument") for m in visible(chat) if m["text"] == "A FILE RESPONSE")
    with chat.store._connect() as db:
        assert not db.execute(
            "SELECT 1 FROM conversation_summaries WHERE turn=?", (pin["turnId"],)
        ).fetchone()


@pytest.mark.parametrize(
    "fault",
    ["wrong_model", "different_bot", "expired", "revoke", "substituted", "unsupported", "disabled", "later"],
)
def test_consent_is_scoped_and_cannot_cross_change_or_revocation(chat, projection, fault):
    command = proposal(chat)
    options = {}
    if fault == "different_bot":
        options["host"] = "nanobot"
    if fault == "wrong_model":
        options["model"] = "local/different"
    if fault in ("unsupported", "disabled"):
        options["images"] = False
        if fault == "unsupported":
            command = "分析第一个文件第2页"
    if fault == "later":
        media_turn(chat, 25, "分析第1个文件第3页")
    with store_transaction(chat.store) as db:
        if fault == "expired":
            db.execute("UPDATE conversation_media_consents SET expires=0")
        if fault == "revoke":
            media._revoke(db, db.execute("SELECT id FROM conversation_media_refs").fetchone()[0])
        if fault == "substituted":
            db.execute("UPDATE conversation_media_bytes SET body=?", (pdf("CHANGED"),))
    answer = media_turn(chat, 30, command, **options)
    assert "未发送" in answer or "失效" in answer
    assert "TARGET" not in answer and not projection["calls"]


@pytest.mark.parametrize(
    "prompt",
    ["上一页呢？", "请提取附件", "确认发送本页 1234xx", "确认发送 5566gg66", "确认发送本页\n12345678"],
)
def test_attachment_commands_never_reach_a_model_even_after_clear(chat, projection, prompt):
    chat.management("clear")
    result = send(chat, 10, prompt)
    assert "directReply" in result and not projection["calls"]


def test_no_late_result_after_clearing_during_extraction(chat, projection, monkeypatch):
    upload(chat, 10, [attachment(pdf("TO ERASE"))])
    run = media._run

    def remove_while_inflight(*args):
        result = run(*args)
        chat.management("clear")
        return result

    monkeypatch.setattr(media, "_run", remove_while_inflight)
    prompt = "提取第一份文件第1页"
    assert (
        chat.call(
            "receive",
            20,
            kind="text",
            inputHash=sha256(prompt.encode()).hexdigest(),
            receivedAt=int(time.time()) - 1,
        )["mode"]
        == "shared"
    )
    result = chat.call("open", 20, message=prompt, skillProtocol=1)
    assert result["mode"] == "stop" and "TO ERASE" not in str(result)
    assert not visible(chat)
    with chat.store._connect() as db:
        for table in ("conversation_media_uses", "conversation_media_bytes", "conversation_media_origins"):
            assert not db.execute("SELECT 1 FROM " + table).fetchone()


def test_exact_rows_bind_only_one_visible_source_and_never_authorize_a_transfer(chat, projection):
    import json

    upload(chat, 10, [attachment(pdf("OTHER 0987"))])
    upload(chat, 20, [attachment(pdf("WRONG 2345", "Amount -1,234.50 ID 0017"))])
    initial = visible(chat)[-2]["sharedFiles"][0]
    ask = "核对第 2 个文件第 2 页的数字"
    assert "文件不一致" in send(chat, 30, ask, reply=11)["directReply"]
    assert "明确指定" in send(chat, 40, "提取第二份文件的原文")["directReply"]
    answer = send(chat, 50, ask, host="nanobot")
    expected = "Amount -1,234.50 ID 0017"
    assert expected in answer["directReply"] and "PDF 文字层" in answer["directReply"]
    assert "第 1 行" in answer["directReply"] and "第 2 个文件 · 第 2 页" in answer["directReply"]
    assert "WRONG" not in str(answer) and "OTHER" not in str(answer)
    assert answer["history"] == [] and "media" not in answer and "skillSystem" not in answer
    context = visible(chat)[-1]["contextUsage"]["media"]
    assert context["id"] == initial["id"] and context["number"] == 2 and context["page"] == 2
    assert context["expires"] == initial["expires"] and context["method"] == "pdf"
    assert expected in send(chat, 60, "提取第二个文件第2页的字段「Amount」")["directReply"]
    assert "未找到" in send(chat, 70, "提取第2个文件第2页的字段“Price”")["directReply"]
    assert "重新选择" in send(chat, 80, "核对上一页的数字")["directReply"]
    assert "一次请选择" in send(chat, 90, ask + "并提交审批")["directReply"]
    assert not projection["calls"]
    with store_transaction(chat.store) as db:
        proofs = [
            json.loads(row[0])
            for row in db.execute("SELECT proof FROM conversation_media_uses WHERE purpose='local'")
        ]
        assert len(proofs) == 3 and expected not in str(proofs) and "Price" not in str(proofs)
        assert {"selection": "numbers", "lines": [1], "result": "found"} in [p["excerpt"] for p in proofs]
        assert not db.execute("SELECT 1 FROM conversation_media_consents").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_documents").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_memory_items").fetchone()
        media._revoke(db, initial["id"])
    assert expected not in str(visible(chat))
    assert media.UNAVAILABLE in send(chat, 100, ask)["directReply"]


def test_local_exact_image_result_does_not_use_an_open_page_consent(chat, projection):
    upload(chat, 10, [attachment(picture(), "image.png", "image/png")])
    offer = media_turn(chat, 20, "把第 1 个文件第 1 页发给模型")
    assert "概括可能省略数字" in offer and "尚未发送" in offer
    result = send(chat, 30, "第一张图片上的数字是多少？", host="nanobot")
    assert "4628" in result["directReply"] and "最低置信度" in result["directReply"]
    assert not result["history"] and "media" not in result and not projection["calls"]
    assert media.UNAVAILABLE in send(chat, 40, "核对这页的数字", reply=21)["directReply"]
    assert "请引用" in send(chat, 50, "核对本页的数字", host="nanobot")["directReply"]
    assert "未能核实" in send(chat, 60, "核对本页的数字", reply=31)["directReply"]
    assert "4628" in send(chat, 70, "核对本页的数字", host="nanobot", reply=31)["directReply"]
    with chat.store._connect() as db:
        assert db.execute("SELECT consumed FROM conversation_media_consents").fetchall()[0][0] is None
        assert not db.execute("SELECT 1 FROM conversation_media_uses WHERE purpose='model'").fetchone()


def test_literal_rows_do_not_convert_units_round_values_or_pick_one_duplicate():
    lines = ["说明", "金额 －００１２.３０元", "日期 2026-12-20", "金额 ¥1,234.50", "数量 +23.00%"]
    result = {"text": "\n".join(lines), "method": "pdf"}

    def extract(how):
        request = media.EXACT.fullmatch("提取第一个文件第3页的" + how)
        assert request
        return media._text_decision({"slot": 1}, 3, result, request)

    matched = extract("数字")
    assert matched["evidence"][-1]["excerpt"]["lines"] == [2, 3, 4, 5]
    assert all(line in matched["reply"] for line in lines[1:]) and "说明" not in matched["reply"]
    field = extract("金额")
    assert "日期" not in field["reply"] and all(lines[i] in field["reply"] for i in [1, 3])
    assert field["evidence"][-1]["excerpt"]["lines"] == [2, 4]
    assert all(line in extract("原文")["reply"] for line in lines)
    result["text"] = "没有阿拉伯数字"
    assert "未找到" in extract("数字")["reply"]
    result["text"] = "12\n" * 251
    assert "未截取" in extract("数字")["reply"] and "12" not in extract("数字")["reply"]


def test_exact_checks_follow_the_extraction_cutoff_even_when_quoted(chat, projection, monkeypatch):
    from agentbridge.core.conversation_controls import ENV

    upload(chat, 10, [attachment(pdf("TOTAL 0012"))])
    question = "提取第一个文件的原文字段「TOTAL」"
    assert "TOTAL 0012" in send(chat, 20, question)["directReply"]
    monkeypatch.setenv(ENV, "extraction")
    assert "TOTAL 0012" not in str(visible(chat))
    assert "暂停" in send(chat, 30, question)["directReply"]
    assert media.UNAVAILABLE in send(chat, 40, "核对本页的数字", reply=21)["directReply"]
    assert not projection["calls"]


@pytest.mark.parametrize("text,score", [("0007", 0.94), ("0017", 0.1), ("1O07", 0.99), ("O128", 1.0)])
def test_ocr_uncertainty_never_turns_a_candidate_into_an_exact_value(text, score):
    request = media.EXACT.fullmatch("核对第一张图片的数字")
    extracted = {"text": text, "method": "ocr", "confidence": score,
                 "regions": [{"score": score, "review": False}]}
    value = media._text_decision({"slot": 1}, 1, extracted, request)
    assert "查看原页" in value["reply"] and text not in value["reply"]
    assert value["evidence"][-1]["excerpt"]["result"] == "review"


@pytest.mark.parametrize("secret", ["验证码\n００１２", "O T P\n9234", "校验码\n2233", "1\u202e23"])
def test_exact_rows_screen_the_whole_page_before_filtering(secret):
    request = media.EXACT.fullmatch("核对第一份文件第1页的字段“金额”")
    extracted = {"text": "金额 001.00\n" + secret, "method": "pdf"}
    with pytest.raises(media.Refused, match="未在聊天显示"):
        media._text_decision({"slot": 1}, 1, extracted, request)


def test_spaced_page_numbers_never_merge_and_old_attachment_code_stays_accessible(chat, projection):
    upload(chat, 10, [attachment(pdf("TOTAL 0012"))])
    spaced = send(chat, 20, "提取第1个文件第1 2页")
    assert "一次请选择一个文件的一页" in spaced["directReply"] and not projection["calls"]
    # Push the original upload past the 100-turn recent window while still valid and delivered.
    with chat.store._connect() as db:
        first_turn = db.execute("SELECT id, ticket FROM conversation_turns ORDER BY ticket LIMIT 1").fetchone()
        for idx in range(105):
            tid = f"filler-{idx}"
            db.execute(
                """INSERT INTO conversation_turns
                   (id,subject,conversation,epoch,endpoint,channel,instance,host,request_key,
                    input_hash,prompt,state,cursor_revision,created,deadline,run,snapshot,answer)
                   SELECT ?,subject,conversation,epoch,endpoint,channel,instance,host,?,
                          input_hash,'闲聊','answered',cursor_revision,created+?,deadline+?,
                          ?,'snap','收到'
                   FROM conversation_turns WHERE id=?""",
                (tid, f"filler-key-{idx}", idx + 1, idx + 1, f"filler-run-{idx}", first_turn["id"]),
            )
            db.execute(
                "INSERT INTO conversation_turn_contexts(turn,sources,options,version) VALUES(?,'[]','{}','v')",
                (tid,),
            )
    found = send(chat, 200, "提取第1个文件第1页的字段「TOTAL」")
    assert "TOTAL 0012" in found["directReply"] and not projection["calls"]
