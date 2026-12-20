"""Exercise all six real SDK entrances in a loopback-only synthetic environment."""

import json
import secrets
import time
from pathlib import Path

from tests.support.conversation_matrix import (
    change,
    marks,
    select_host,
    view,
    web_receipt,
    web_request,
)


def run(users, bots, models, labels, *, cross=False):
    user = users["a"]
    initial = view(user)
    ids = [r["id"] for r in initial["endpoints"]]
    assert len(ids) == 6
    evidence = {"environment": "loopback", "runtime": "standard embedded plugin", "routes": list(labels)}

    def start(title):
        change(user, view(user), "create", title=title, endpointIds=ids)

    def send(endpoint, text, *, quote=None):
        host, channel = endpoint.split("-")
        if channel == "web":
            select_host(user, host)
            body = web_request(text, view(user))
            if quote:
                body["conversation"]["context"]["reply"] = quote
            answer = web_receipt(user, body)["text"]
        else:
            # A different channel may have just delivered the previous reply.
            time.sleep(1.02 - time.time() % 1)
            answer = bots[host].send(text, reply_to=quote)
        return answer

    def memory(operation="list", **params):
        current = view(user)
        body = {
            "action": "memory",
            "operation": operation,
            "expectedRevision": current["revision"],
            "conversationId": current["activeId"],
        }
        if operation != "list":
            body.update(memoryRevision=memory()["revision"], requestId=secrets.token_hex(16), data=params)
        return user.post("/api/conversations", json=body).raise_for_status().json()

    start("可用偏好")
    assert not memory()["reading"]
    # Asking for the setting itself is an exact owner lookup, including a
    # missing or unavailable value. Never ask a model to infer a default.
    memory("settings", reading=True, writing=True)
    saved = memory("save", scope="conversation", field="length", value="short", audience="web", days=1)
    (pref,) = saved["items"]
    question = "只依本次设置中的对话详略，给出偏好选项。没有就说“未设置”。"
    baseline = {name: len(model.calls) for name, model in models.items()}
    evidence["settingLookup"] = []
    for label in labels:
        expected = "对话详略 · 简短" if label.endswith("-web") else "未设置"
        answer = send(label, question)
        print("Checked scoped setting", label, answer == expected)
        assert answer == expected
        evidence["settingLookup"].append(label)
    memory("delete", id=pref["id"])
    assert "对话详略 · 简短" not in str(view(user)["messages"])
    for label in labels:
        answer = send(label, "我的对话详略偏好是什么？")
        assert answer == "对话详略 · 未设置或本轮不可用。", label
    assert baseline == {name: len(model.calls) for name, model in models.items()}
    print("Checked exact preference lookup, audience and deletion", len(labels))
    memory("settings", reading=False, writing=False)

    start("引用回执")
    evidence["quotes"] = []
    for index, route in enumerate(labels):
        host, channel = route.split("-")
        source = f"Q{index}"
        other = f"N{index}"
        token = f"E{index}"
        assert send(route, "请说明 INPUT_" + source) == "ANSWER_" + source
        shown = view(user)["messages"][-1]
        reference = shown["seq"] // 2 if channel == "web" else bots[host].last_receipt
        assert send(route, "另一件事 INPUT_" + other) == "ANSWER_" + other
        result = send(route, "据此解释 INPUT_" + token, quote=reference)
        assert result == "ANSWER_" + token, (route, result[:72])
        assert marks(models[host].calls[-1]) == ["INPUT_" + source, "ANSWER_" + source, "INPUT_" + token]
        evidence["quotes"].append(route)
        print("Exact quote", route)

    start("版本接续")
    # Every ordered pair, including 6 same-route transitions, once.
    steps = []
    for i in range(len(labels)):
        steps.append(i)
        for j in range(i + 1, len(labels)):
            steps.extend([i, j])
    steps.append(0)
    pairs = []
    version = None
    for index, i in enumerate(steps):
        label = labels[i]
        verb = "起草一份周报" if not index else "把上一版改短"
        if cross and index:
            before = len(models[label.split("-")[0]].calls)
            assert "请核对文稿" in send(label, f"取文稿 {version['id']} 第 9999 版润色")
            assert len(models[label.split("-")[0]].calls) == before
            print("Rejected non-existent version", labels[steps[index - 1]], label)
        text = verb + f" INPUT_D{index}"
        assert send(label, text) == f"ANSWER_D{index}", (index, label)
        sent = marks(models[label.split("-")[0]].calls[-1])
        expected = [f"INPUT_D{index - 1}", f"ANSWER_D{index - 1}"] if index else []
        assert sent == expected + [f"INPUT_D{index}"], (label, sent)
        if index:
            pairs.append((labels[steps[index - 1]], label))
        version = view(user)["messages"][-1]["document"]
        assert version["version"] == index + 1 and version["state"] == "current"
        print("Document", index + 1, label)
    assert len(set(pairs)) == 36
    evidence["orderedPairs"] = pairs
    assert send("openclaw-telegram", "取最初版润色 INPUT_ORIG1") == "ANSWER_ORIG1 · ANSWER_D0"
    assert view(user)["messages"][-1]["document"] == {
        "id": version["id"], "version": len(steps) + 1, "state": "current",
    }
    assert marks(models["openclaw"].calls[-1]) == ["INPUT_D0", "ANSWER_D0", "INPUT_ORIG1"]
    assert not view(users["b"])["messages"]
    evidence["root"] = True

    start("早期约定")
    evidence["summaries"] = []
    for i in range(1, 35 if cross else 25):
        text = {
            1: "项目约定统计周期为自然周。",
            2: "更正项目周期为自然月。",
            3: "不要记住临时参数青鹭。",
        }.get(i, "")
        if cross and 3 <= i <= 6:
            text = f"项目约定位置为蓝桥区{i}。"
        if cross and 7 <= i <= 12:
            text = f"不要记住临时参数青鹭{i}。"
        code = f"S{i}"
        assert send(labels[i % 6], text + "INPUT_" + code) == "ANSWER_" + code
    sources = [m["seq"] for m in view(user)["messages"][1 : (12 if cross else 4) : 2]]
    for i, label in enumerate(labels):
        code = f"C{i}"
        assert send(label, "项目原定与最终周期分别是什么？INPUT_" + code) == "ANSWER_" + code
        body = models[label.split("-")[0]].calls[-1]
        actual = json.dumps(body, ensure_ascii=False)
        assert actual.count("自然周") == actual.count("自然月") == 1 and "青鹭" not in actual
        if cross:
            assert all(actual.count(f"蓝桥区{n}") == 1 for n in range(3, 7))
        assert actual.count("INPUT_" + code) == 1 and "自动摘要" in actual
        usage = view(user)["messages"][-1]["contextUsage"]
        assert usage["summarySources"] == sources and usage["historyPairs"] == 20
        assert usage["inputBytes"] <= usage["budgetBytes"]
        evidence["summaries"].append(label)
        print("Verified summary", label)

    start("项目背景")
    assert not memory()["reading"]
    memory("settings", reading=True, writing=True)
    pid = memory("createProject", label="演示")["currentProject"]
    assert "待确认建议" in send("pi-telegram", "记住这个项目按自然周统计")
    item = memory()["items"][0]
    assert item["state"] == "proposed"
    memory("confirm", id=item["id"], value="week", days=7, audience="both")
    start("切换会话")
    assert send(labels[0], "项目的统计口径 INPUT_A0") == "ANSWER_A0"
    assert "自然周" not in str(models["pi"].calls[-1])
    memory("attach", id=pid)
    evidence["memory"] = []
    for i, label in enumerate(labels):
        code = f"H{i}"
        assert send(label, "项目统计口径 INPUT_" + code) == "ANSWER_" + code
        actual = json.dumps(models[label.split("-")[0]].calls[-1], ensure_ascii=False)
        assert actual.count("自然周") == 1 and "记住这个项目" not in actual
        assert view(user)["messages"][-1]["contextUsage"]["memoryFields"] == ["项目统计周期"]
        evidence["memory"].append(label)
        print("Owner opt-in", label)
    for i, label in enumerate(labels):
        code = f"P{i}"
        assert send(label, "本轮不用记忆，项目统计口径 INPUT_" + code) == "ANSWER_" + code
        actual = json.dumps(models[label.split("-")[0]].calls[-1], ensure_ascii=False)
        assert "自然周" not in actual and "ANSWER_H" not in actual
        assert view(user)["messages"][-1]["contextUsage"]["memorySkipped"]
    memory("settings", reading=False, writing=False)
    assert "ANSWER_H" not in str(view(user)["messages"])
    memory("delete", id=item["id"])
    memory("settings", reading=True, writing=False)
    assert not memory()["items"]
    assert send("openclaw-telegram", "项目统计口径 INPUT_Z0") == "ANSWER_Z0"
    assert "自然周" not in str(models["openclaw"].calls[-1])
    if cross:
        memory("settings", reading=True, writing=True)
        passed = []
        for i, origin in enumerate(labels):
            start("提出项目记忆" + str(i))
            project = memory("createProject", label="复核" + str(i))["currentProject"]
            assert "待确认建议" in send(origin, "记住这个项目按自然周统计")
            proposal = memory()["items"][0]
            memory("confirm", id=proposal["id"], value="week", days=1, audience="both")
            start("使用项目记忆" + str(i))
            memory("attach", id=project)
            for j, target in enumerate(labels):
                code = f"R{i}{j}"
                assert send(target, "本项目统计口径 INPUT_" + code) == "ANSWER_" + code
                assert "自然周" in str(models[target.split("-")[0]].calls[-1])
                assert view(user)["messages"][-1]["contextUsage"]["memoryFields"] == ["项目统计周期"]
            memory("delete", id=proposal["id"])
            assert "ANSWER_R" not in str(view(user)["messages"])
            for j, target in enumerate(labels):
                code = f"F{i}{j}"
                assert send(target, "本项目统计口径 INPUT_" + code) == "ANSWER_" + code
                payload = str(models[target.split("-")[0]].calls[-1])
                assert "自然周" not in payload and "ANSWER_R" not in payload
                passed.append((origin, target))
                print("Checked project memory before and after deletion", origin, target)
        assert len(set(passed)) == 36
        evidence["memoryPairs"] = passed
        memory("settings", reading=False, writing=False)
    evidence["deleted"] = True
    print("Skip, pause, delete OK")
    report = Path("output/context-isolation-lab/conversation-matrix-layers/results.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(evidence, indent=2) + "\n")
    print(report)
