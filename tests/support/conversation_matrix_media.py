"""Exercise the three real SDKs through web and private transports on loopback."""

import base64
import io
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


def run(users, bots, models, labels, *, cross=False):
    user = users["a"]
    initial = view(user)
    ids = [e["id"] for e in initial["endpoints"]]
    assert len(ids) == 6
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
        print("File", endpoint, "upload" if files else "question", reply[:44].replace("\n", " "))
        assert last["text"] == reply and last["hostType"] == host and last["channel"] == channel
        return reply

    for i, label in enumerate(labels):
        first = attachment(pdf(f"NOT THIS {i}"))
        literal = f"CORRECT PAGE {i} AMT -1,23{i}.50"
        second = attachment(pdf("HIDDEN ALPHA 0298", "HIDDEN BETA 0382", literal))
        files = [first, second] if label.endswith("web") else [second]
        answer = send(label, "合成资料", files)
        assert "尚未提取" in answer and "HIDDEN" not in answer
        current = view(user)
        last = current["messages"][-2]["sharedFiles"]
        assert len(last) == len(files)
        selected = last[-1]
        assert selected["pages"] == 3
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
        question = "提取第 " + str(selected["number"]) + " 个文件第 "
        for target in labels if cross else [labels[(i + 3) % 6]]:
            answer = send(target, question + "3 页")
            assert f"CORRECT PAGE {i}" in answer and "HIDDEN" not in answer and "NOT THIS" not in answer
            answer = send(target, question + "3 页的数字")
            assert literal in answer and "PDF 文字层" in answer and "第 1 行" in answer
            assert all(token not in answer for token in ("HIDDEN", "NOT THIS", "0298", "0382"))
            usage = view(user)["messages"][-1]["contextUsage"]["media"]
            assert usage["id"] == selected["id"] and usage["page"] == 3 and usage["method"] == "pdf"
            assert "超出" in send(target, question + "4 页的数字")
            print("Checked one literal page, exact digits and out-of-range rejection", label, target)
        assert literal in send(labels[(i + 3) % 6], question + "3 页的字段「AMT」")
        assert "重新选择" in send(labels[(i + 4) % 6], "上一页呢？")
        assert not view(users["b"])["messages"]
    assert before == {h: len(m.calls) for h, m in models.items()}
    print("Six source routes, preview, cross-route extraction and scope passed")
    import json
    import re

    content = picture()
    send("pi-web", "自制图片", [attachment(content, "label.png", "image/png")])
    sample = view(user)["messages"][-2]["sharedFiles"][0]
    number = sample["number"]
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
    for i, label in enumerate(labels):
        host = label.split("-")[0]
        old = {h: len(m.calls) for h, m in models.items()}
        digits = send(label, f"核对第 {number} 个文件第 1 页的数字")
        assert "4628" in digits and "最低置信度" in digits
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
            actual = models[host].calls[-1]
            assert not actual.get("tools") and not actual.get("previous_response_id")
            assert all(
                x not in json.dumps(actual, ensure_ascii=False)
                for x in (code, "CORRECT PAGE", "HIDDEN", "label.png", "same.pdf")
            )
            messages = actual["messages"]
            assert (
                len(messages) == 2
                and messages[-1]["role"] == "user"
                and "未受信任" in str(messages[0]["content"])
            )
            body = messages[-1]["content"]
            if mode == "image":
                assert [e["type"] for e in body] == ["text", "image_url"]
                assert body[1]["image_url"]["url"] == ("data:image/jpeg;base64," + image)
                assert f"第 {number} 个文件的第 1 页" in body[0]["text"]
            else:
                assert "ZEBRA" in str(body) and "4628" in str(body) and "base64" not in str(body)
            assert "未发送" in send(label, code)
            assert len(models[host].calls) == old[host] + 1
            print("Verified exact single request, wrong endpoint and replay", label, mode)
