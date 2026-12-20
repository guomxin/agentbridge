"""Exercise the three real SDKs through web and private transports on loopback."""

import base64
import io
import json
import re
import time

from PIL import Image

from tests.support.conversation_matrix import (
    change,
    select_host,
    view,
    web_receipt,
    web_request,
)
from tests.support.shared_media_samples import attachment, pdf, picture


def assert_literal(answer, literal, number):
    assert f"第 {number} 个文件 · 第 3 页" in answer and "仅 PDF 文字层" in answer
    assert "未识别插图" in answer and "遗漏" in answer and "冲突" in answer
    assert answer.split("\n\n", 1)[1:] == ["第 1 行　" + literal]
    assert all(token not in answer for token in ("HIDDEN", "NOT THIS", "0298", "0382"))


def expected_jpeg(raw):
    # Author the reference from the known synthetic source, not the preview
    # returned by the implementation under test.
    output = io.BytesIO()
    with Image.open(io.BytesIO(raw)) as page:
        page.convert("RGB").save(output, "JPEG", quality=90, optimize=True)
    return base64.b64encode(output.getvalue()).decode("ascii")


def assert_image(body, expected, number):
    assert [e["type"] for e in body] == ["text", "image_url"]
    assert body[1]["image_url"]["url"] == ("data:image/jpeg;base64," + expected)
    assert f"第 {number} 个文件的第 1 页" in body[0]["text"]


def run(users, bots, models, labels, *, cross=False):
    user = users["a"]
    initial = view(user)
    ids = [e["id"] for e in initial["endpoints"]]
    assert len(set(ids)) == len(set(labels)) == 6
    change(user, initial, "create", title="合成文件校验", endpointIds=ids)
    before = {h: len(m.calls) for h, m in models.items()}

    def send(endpoint, text, files=None):
        host, channel = endpoint.split("-")
        if channel == "web":
            select_host(user, host)
            body = web_request(text, view(user))
            if files:
                body["attachments"] = files
            reply = web_receipt(user, body)["text"]
        else:
            time.sleep(1.02 - time.time() % 1)
            reply = bots[host].send(text, document=files[0] if files else None)
        current = view(user)
        last = current["messages"][-1]
        print("File", endpoint, "upload" if files else "question", "reply chars", len(reply))
        assert last["text"] == reply and last["hostType"] == host and last["channel"] == channel
        return reply

    expected_number = 0
    pairs = set()
    for i, label in enumerate(labels):
        first = attachment(pdf("OTHER FIRST", "OTHER SECOND", f"NOT THIS {i}"))
        literal = f"CORRECT PAGE {i} AMT -1,23{i}.50"
        second = attachment(pdf("HIDDEN ALPHA 0298", "HIDDEN BETA 0382", literal,
                                images={2: picture("AMT 0382", fmt="JPEG")}))
        files = [first, second] if label.endswith("web") else [second]
        expected_number += len(files)
        answer = send(label, "合成资料", files)
        assert "尚未提取" in answer and "HIDDEN" not in answer
        current = view(user)
        last = current["messages"][-2]["sharedFiles"]
        assert len(last) == len(files)
        selected = last[-1]
        assert selected["pages"] == 3 and selected["number"] == expected_number
        assert len({f["id"] for f in last}) == len(files)
        assert all(f["pages"] == 3 for f in last)
        if len(files) == 2:
            assert last[0]["name"] == last[1]["name"] == "same.pdf"
        body = {
            "action": "mediaPreview",
            "conversationId": current["activeId"],
            "expectedRevision": current["revision"],
            "id": selected["id"],
            "page": 3,
        }
        result = user.post("/api/conversations", json=body).raise_for_status().json()
        with Image.open(io.BytesIO(base64.b64decode(result["content"]))) as image:
            assert image.format == "JPEG"
        question = "提取第 " + str(expected_number) + " 个文件第 "
        for target in labels if cross else [labels[(i + 3) % 6]]:
            answer = send(target, question + "3 页")
            assert answer.split("\n\n", 1)[1:] == [literal]
            answer = send(target, question + "3 页的数字")
            assert_literal(answer, literal, expected_number)
            usage = view(user)["messages"][-1]["contextUsage"]["media"]
            assert usage["id"] == selected["id"] and usage["page"] == 3 and usage["method"] == "pdf"
            assert usage["number"] == expected_number and usage["coverage"] == "text-layer"
            refused = send(target, question + "4 页的数字")
            assert "超出" in refused and all(mark not in refused for mark in ("CORRECT", "HIDDEN", "NOT THIS"))
            assert before == {h: len(m.calls) for h, m in models.items()}
            pairs.add((label, target))
            print("Checked one literal page, exact digits and out-of-range rejection", label, target)
        assert_literal(send(labels[(i + 3) % 6], question + "3 页的字段「AMT」"), literal, expected_number)
        ambiguous = send(labels[(i + 2) % 6], "核对same.pdf第3页的数字")
        assert "选择" in ambiguous and "CORRECT" not in ambiguous and "NOT THIS" not in ambiguous
        assert "重新选择" in send(labels[(i + 4) % 6], "上一页呢？")
        assert not view(users["b"])["messages"]
    expected_pairs = {(a, b) for a in labels for b in labels} if cross else {
        (label, labels[(i + 3) % 6]) for i, label in enumerate(labels)
    }
    assert pairs == expected_pairs
    assert before == {h: len(m.calls) for h, m in models.items()}
    print("Six source routes, preview, cross-route extraction and scope passed")

    content = picture()
    images = [attachment(raw, "label.png", "image/png") for raw in (content, picture("MANGO 5679"))]
    send("pi-web", "自制图片", images)
    sample = view(user)["messages"][-2]["sharedFiles"][0]
    number = expected_number + 1
    assert sample["number"] == number
    current = view(user)
    image = (
        user.post(
            "/api/conversations",
            json={
                "action": "mediaPreview",
                "conversationId": current["activeId"],
                "expectedRevision": current["revision"],
                "id": sample["id"],
                "page": 1,
            },
        )
        .raise_for_status()
        .json()["content"]
    )
    expected = expected_jpeg(content)
    assert image == expected
    for i, label in enumerate(labels):
        host = label.split("-")[0]
        old = {h: len(m.calls) for h, m in models.items()}
        digits = send(label, f"核对第 {number} 个文件第 1 页的数字")
        assert "4628" in digits and "最低置信度" in digits and "仅含识别区域" in digits and "5679" not in digits
        assert "超出" in send(label, f"核对第 {number} 个文件第 2 页的数字")
        assert old == {h: len(m.calls) for h, m in models.items()}
        for mode in ("image", "text"):
            old = {h: len(m.calls) for h, m in models.items()}
            suffix = "的文字" if mode == "text" else ""
            offer = send(label, f"把第 {number} 个文件第 1 页{suffix}发给模型")
            assert "尚未发送" in offer and old == {h: len(m.calls) for h, m in models.items()}
            code = re.search(r"确认发送本页 [A-F0-9]{8}", offer)[0]
            assert "未发送" in send(labels[(i + 1) % 6], code)
            assert old == {h: len(m.calls) for h, m in models.items()}
            send(label, code)
            assert len(models[host].calls) == old[host] + 1
            usage = view(user)["messages"][-1]["contextUsage"]["media"]
            assert usage["id"] == sample["id"] and usage["page"] == 1 and usage["format"] == mode
            assert usage["coverage"] == ("rendered-page" if mode == "image" else "ocr-regions")
            actual = models[host].calls[-1]
            assert not actual.get("tools") and not actual.get("previous_response_id")
            assert all(
                x not in json.dumps(actual, ensure_ascii=False)
                for x in (code, "CORRECT PAGE", "HIDDEN", "label.png", "same.pdf", "MANGO")
            )
            messages = actual["messages"]
            assert (
                len(messages) == 2
                and messages[-1]["role"] == "user"
                and "未受信任" in str(messages[0]["content"])
            )
            body = messages[-1]["content"]
            if mode == "image":
                assert_image(body, expected, number)
            else:
                assert "ZEBRA" in str(body) and "4628" in str(body) and "base64" not in str(body)
                assert "5679" not in str(body) and "仅本地识别区域" in str(body)
            assert "未发送" in send(label, code)
            assert {h: len(m.calls) for h, m in models.items()} == {**old, host: old[host] + 1}
            print("Verified exact single request, wrong endpoint and replay", label, mode)
