"""Exercise all six real SDK entrances in a loopback-only synthetic environment."""

import json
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


def run(users, bots, models, labels):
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
    for index, i in enumerate(steps):
        label = labels[i]
        verb = "起草一份周报" if not index else "把上一版改短"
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
    assert send("openclaw-telegram", "取最初版润色 INPUT_ORIG1") == "ANSWER_ORIG1"
    assert marks(models["openclaw"].calls[-1]) == ["INPUT_D0", "ANSWER_D0", "INPUT_ORIG1"]
    assert not view(users["b"])["messages"]
    evidence["root"] = True

    start("早期约定")
    evidence["summaries"] = []
    for i in range(1, 25):
        text = {
            1: "项目约定统计周期为自然周。",
            2: "更正项目周期为自然月。",
            3: "不要记住临时参数青鹭。",
        }.get(i, "")
        code = f"S{i}"
        assert send(labels[i % 6], text + "INPUT_" + code) == "ANSWER_" + code
    sources = [m["seq"] for m in view(user)["messages"][1:4:2]]
    for i, label in enumerate(labels):
        code = f"C{i}"
        assert send(label, "项目原定与最终周期分别是什么？INPUT_" + code) == "ANSWER_" + code
        body = models[label.split("-")[0]].calls[-1]
        actual = json.dumps(body, ensure_ascii=False)
        assert actual.count("自然周") == actual.count("自然月") == 1 and "青鹭" not in actual
        assert actual.count("INPUT_" + code) == 1 and "自动摘要" in actual
        usage = view(user)["messages"][-1]["contextUsage"]
        assert usage["summarySources"] == sources and usage["historyPairs"] == 20
        assert usage["inputBytes"] <= usage["budgetBytes"]
        evidence["summaries"].append(label)
        print("Verified summary", label)

    report = Path("output/context-isolation-lab/conversation-matrix-layers/results.json")
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(evidence, indent=2) + "\n")
    print(report)
