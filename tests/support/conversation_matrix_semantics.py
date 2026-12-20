"""Per-direction assertions for §10.2 on the real adapters, synthetic channels and model."""

import time

from tests.support.conversation_matrix import content, marks, view
from tests.support.conversation_matrix_skills import ENDPOINTS, dispatch


def exercise(suite, user, bots, models, create):
    rows = []

    def send(endpoint, text, *, generate=True, choice=None):
        host = endpoint.split("-")[0]
        if endpoint.endswith("telegram"):
            time.sleep(1.02 - time.time() % 1)
        counts, reads, _ = suite.counters(models)
        original, answer = dispatch(user, bots, endpoint, text, choice)
        assert {k: len(m.calls) for k, m in models.items()} == {
            k: v + int(generate and host == k) for k, v in counts.items()
        }, (endpoint, text, answer[:70])
        assert reads == len(suite.observer.queries)
        result = view(user)["messages"][-1]
        assert result["text"] == answer
        messages = models[host].calls[-1]["messages"] if generate else []
        if generate:
            assert content(messages[-1]) == original
        return result, messages

    def oracle(messages):
        question = content(messages[-1])
        if "统计周期" in question and "？" in question:
            selected = content(messages[0])
            return (
                "、".join(
                    word for word in ("自然周", "自然月", "自然年") if word in selected
                )
                or "未约定"
            )
        return suite.model_reply(messages)

    for model in models.values():
        model.skill_reply = oracle
    try:
        for i, origin in enumerate(ENDPOINTS):
            create(f"独立文稿{i}")
            hidden, _ = send(origin, f"起草一份通知 INPUT_HIDE{i}")
            hidden_id = hidden["document"]["id"]
            create(f"文稿分支{i}")
            first = f"只用这两句写一份周报。云梯通过验收。松园还在测试。INPUT_ROOT{i}"
            root, wire = send(origin, first)
            assert root["skill"]["id"] == suite.weekly and len(wire) == 2
            assert (
                root["text"] == f"ANSWER_ROOT{i}" and root["document"]["version"] == 1
            )
            doc = root["document"]["id"]
            revised, _ = send(origin, f"把上一版改短 INPUT_SECOND{i}")
            assert revised["document"]["version"] == 2
            for j, target in enumerate(ENDPOINTS):
                denied, _ = send(
                    target, f"取文稿 {hidden_id} 第 1 版润色", generate=False
                )
                assert "请核对文稿" in denied["text"] and "HIDE" not in denied["text"]
                back, _ = send(target, f"切回文稿 {doc} 第 1 版", generate=False)
                assert "已切回" in back["text"] and "第 1 版" in back["text"]
                prompt = f"文稿 {doc} 第 1 版润色 INPUT_EDIT{i}{j}"
                edited, wire = send(
                    target, prompt, choice=suite.selection(suite.weekly)
                )
                assert edited["text"] == f"ANSWER_EDIT{i}{j} · ANSWER_ROOT{i}"
                assert edited["document"] == {
                    "id": doc,
                    "version": j + 3,
                    "state": "current",
                }
                assert edited["skill"]["id"] == suite.weekly
                assert [content(r) for r in wire[1:3]] == [first, root["text"]] and len(
                    wire
                ) == 4
                assert suite.bundles[suite.weekly]["content"] in content(wire[0])
                assert marks(wire) == [
                    f"INPUT_ROOT{i}",
                    f"ANSWER_ROOT{i}",
                    f"INPUT_EDIT{i}{j}",
                ]
                with suite.service.tasks._connect() as db:
                    parent = db.execute(
                        """SELECT p.ordinal FROM conversation_documents d
                        JOIN conversation_documents p ON p.turn=d.parent AND p.document=d.document
                        WHERE d.document=? AND d.ordinal=?""",
                        (doc, j + 3),
                    ).fetchone()
                assert parent and parent[0] == 1
                fresh, wire = send(
                    target,
                    f"只用这两句写一份周报。东港通过验收。西港在测。INPUT_NEW{i}{j}",
                )
                assert (
                    fresh["document"]["id"] != doc and fresh["document"]["version"] == 1
                )
                assert (
                    len(wire) == 2
                    and marks(wire) == [f"INPUT_NEW{i}{j}"]
                    and "云梯" not in str(wire)
                )
                print("Verified root switch branch isolation", origin, target)
            create(f"跨窗口更正{i}")
            start, _ = send(origin, "项目统计周期约定为自然周。")
            skill, _ = send(
                origin, "只用这两句写一份周报。云梯通过验收。松园还在测试。"
            )
            assert skill["skill"]["id"] == suite.weekly
            changed, _ = send(origin, "更正项目统计周期为自然月，例会是什么时候？")
            send(origin, "新星桥项目统计周期约定为自然年。")
            for n in range(21):
                send("pi-web", f"普通话题交流第{n}轮。")
            for j, target in enumerate(ENDPOINTS):
                for prompt, expected, sources in [
                    ("项目当前统计周期是什么？", "自然月", [changed["seq"]]),
                    (
                        "项目最初和现在统计周期分别是什么，按沿革列出？",
                        "自然周、自然月",
                        [start["seq"], changed["seq"]],
                    ),
                ]:
                    answer, wire = send(target, prompt)
                    usage = answer["contextUsage"]
                    assert (
                        usage["compacted"]
                        and usage["inputBytes"] <= usage["budgetBytes"]
                    )
                    assert (
                        usage["summarySources"] == sources
                        and answer["text"] == expected
                    ), (target, usage["summarySources"], sources, answer["text"])
                    assert not any(
                        s in str(wire) for s in ("自然年", "云梯", "例会是什么时候")
                    )
                    assert all(f"〔{n - 1} " in content(wire[0]) for n in sources)
                rows.append(
                    dict(
                        routes=[origin, target],
                        parent=1,
                        revision=j + 3,
                        original=start["seq"],
                        skill=skill["seq"],
                        corrected=changed["seq"],
                        current=[changed["seq"]],
                        timeline=usage["summarySources"],
                    )
                )
                print("Verified skill correction current history scope", origin, target)
        return rows
    finally:
        for model in models.values():
            model.skill_reply = suite.model_reply
