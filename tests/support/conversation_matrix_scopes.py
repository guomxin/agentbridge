"""An independent 6×6 check for the two original missed-punch requests."""

import json
from itertools import product
from pathlib import Path
import time

from agentbridge.core import conversation_pending
from tests.support.conversation_matrix import view
from tests.support.conversation_matrix_skills import dispatch


def verify(rows, labels):
    if len(rows) != 36 or {(r["source"], r["target"]) for r in rows} != set(product(labels, repeat=2)):
        raise ValueError("Missing or duplicate direction")
    for r in rows:
        if (
            r["positions"] != r["expected"]
            or len(r["positions"]) != 3
            or not r["sameTask"]
            or not r["complete"]
        ):
            raise ValueError("Wrong selection or receipt for " + r["source"] + " to " + r["target"])


def run(suite, users, bots, models, labels):
    suite.user, suite.other, suite.bots = users["a"], users["b"], bots
    suite.ends = {e["hostType"] + "-" + e["channel"]: e["id"] for e in view(suite.user)["endpoints"]}
    assert set(suite.ends) == set(labels) and len(labels) == 6
    calls = {name: len(m.calls) for name, m in models.items()}
    assert not suite.oa.data["affairs"]
    missed = set()
    for i in range(8):
        key = str(8100100 + i)
        if i in (1, 2, 3):
            missed.add(key)
        suite.oa.add_affair(key, profile="missed_punch" if key in missed else "attendance_confirmation")
    evidence = []
    for i, source in enumerate(labels):
        suite.create("按类别接续 " + str(i))
        query = suite.check_turn(source, "查看OA待办", "query")
        with suite.service.tasks._connect() as db:
            original = db.execute(
                "SELECT * FROM conversation_pending WHERE task=?", (query["taskId"],)
            ).fetchone()
            items = conversation_pending._rows(db, original, fresh=True)
            assert len(items) == 8
            expected = [n for n, item in enumerate(items, 1) if item["affair_id"] in missed]
        before = suite.task_ids()
        for target in labels:
            if target.endswith("telegram"):
                time.sleep(1.02 - time.time() % 1)
            prompt = "处理上面的所有补签申请" + ("单" if target.endswith("web") else "")
            text, answer = dispatch(suite.user, bots, target, prompt)
            original, reply = view(suite.user)["messages"][-2:]
            assert original["text"] == text and reply["text"] == answer
            assert reply["hostType"] + "-" + reply["channel"] == target
            assert "匹配 3 项" in answer and "办理候选" in answer and "粘贴" not in answer
            assert suite.task_ids() == before and suite.effects() == (0, 0)
            with suite.service.tasks._connect() as db:
                from agentbridge.core.conversation_presentation import origin

                row = db.execute(
                    "SELECT * FROM conversation_turns WHERE ticket=?", (reply["seq"] // 2,)
                ).fetchone()
                complete = origin(db, row)
                assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
                assert not db.execute("SELECT 1 FROM conversation_pending WHERE profile!='query'").fetchone()
            evidence.append(
                dict(
                    source=source,
                    target=target,
                    positions=[r["number"] for r in reply["oaRows"]["rows"]],
                    expected=expected,
                    sameTask=reply["task"]["taskId"] == query["taskId"],
                    complete=complete,
                )
            )
            print("Scope", source, target, complete)
    assert not view(suite.other)["messages"] and calls == {n: len(m.calls) for n, m in models.items()}
    verify(evidence, labels)
    directory = Path("output/context-isolation-lab/conversation-matrix-scopes")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "results.json").write_text(json.dumps(evidence))
