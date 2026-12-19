"""Synthetic files in authenticated queues. Nothing is sent to a live provider."""

import base64
import io
import time
from hashlib import sha256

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
        if fault == "replaced":
            db.execute("UPDATE conversation_media_bytes SET body=? WHERE ref=?", (pdf("FORGED!"), ref))
        if fault == "unpair":
            chat.routes["pi"]["generation"] = "new"
    if fault == "clear":
        chat.management("clear")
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
    source = [attachment(pdf("A"))]
    assert "未完整" in upload(chat, 11, source, album=album, missing=True)
    assert "相册" in upload(chat, 13, source, album=album)
    assert "相册" in upload(chat, 12, source, album=album)
    entries = [f for message in visible(chat) for f in message.get("sharedFiles", ())]
    assert len(entries) == 2 and {e["order"] for e in entries} == {12, 13}
    assert all(e["album"] == album[:12] for e in entries)
    part = enqueue(chat, 17, source)[0]
    assert chat.call("mediaPart", 17, **part)["allowed"]
    assert not chat.call("mediaPart", 17, **dict(part, fileName="renamed.pdf"))["allowed"]
    chat.routes["pi"]["generation"] = "next"
    assert chat.call("mediaPart", 17, **part)["mode"] == "stop"
    assert not visible(chat)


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
