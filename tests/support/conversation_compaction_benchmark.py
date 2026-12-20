"""Repeatable offline 3D comparison. No customer data, hosted model or business calls.

Use the repository test interpreter with tiktoken 0.14.0 and its o200k_base
vocabulary. The model here is an exact synthetic reader. Times measure local
assembly through first/final output, NOT provider latency or billed tokens.
"""

import json
import math
import re
import statistics
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from pytest import MonkeyPatch

from agentbridge.core import conversation_compaction as compact
from agentbridge.core import conversation_decisions, conversations
from tests import test_conversation_documents as docs
from tests.test_conversation_turns import Chat

FACTS = {
    1: "项目最初约定交付日为周三。",
    21: "运输上限确定为二十箱。",
    100: "第二期代号为云杉。",
    150: "更正交付日为周五。",
}
QUESTION = "请分别说明项目最初和现在的交付日、运输上限与第二期代号。"
EXPECTED = ["周三", "周五", "二十箱", "云杉"]
DENSE = {
    1: "星桥项目北区二期联调交付截止日期约定为周三。",
    20: "星桥项目北区二期联调交付截止日期更正为周四。",
    100: "星桥项目对接人待确认。",
    150: "更正星桥项目交付日为周五。",
    **{
        n: f"星桥{n}项目北区二期联调交付截止日期已确定为下月{n % 28 + 1}日。"
        for n in range(30, 65)
    },
}
CURRENT = "星桥项目北区二期联调交付截止日期是哪天，还有什么待确认？"
HISTORY = "星桥项目北区二期联调交付截止日期最初和现在分别是哪天，列出沿革和待确认项。"
ROUNDS = 25


def exact_reader(body):
    """Deterministic model of evidence retrieval, blind to the expected values."""
    values = re.findall("交付日为(周.)", body)
    yield values[0] if "最初约定交付日" in body else None
    yield values[-1] if values else None
    for field in ["运输上限确定为", "第二期代号为"]:
        hits = re.findall(field + r"([^。]+)。", body)
        yield hits[-1] if hits else None


def dense_reader(body, history):
    dates = re.findall(r"星桥项目(?:北区二期联调交付截止日期(?:约定|更正)|交付日)为(周.)。", body)
    if history:
        yield dates[0] if "截止日期约定为" in body else None
    yield dates[-1] if dates else None
    contacts = re.findall("星桥项目对接人([^。]+)。", body)
    yield contacts[-1] if contacts else None


def project(db, chat, mode, budget, question):
    cache = {}
    row = {
        "subject": "owner",
        "conversation": chat.cid,
        "epoch": 1,
        "ticket": 200,
        "channel": "web",
        "input_budget": budget,
    }
    if mode == "summary":
        pack = compact.assemble(
            db,
            chat.service,
            SimpleNamespace(row=row, message=question),
            {},
            None,
            "",
            conversation_decisions.permitted,
            cache,
        )
        return pack.system or compact.GUARD, pack.history, pack.usage["inputBytes"]
    used = compact.ENVELOPE + compact.cost(compact.GUARD) + compact.cost(question)
    recent = []
    for item in reversed(
        list(
            conversations.recent(
                db, chat.cid, row["epoch"], limit=20 if mode == "recent" else 199, budget=10**7, ordinary=True
            )
        )
    ):
        if not conversation_decisions.permitted(db, chat.service, item, cache):
            continue
        size = compact.cost(item["prompt"]) + compact.cost(item["answer"]) + 96
        if used + size > budget:
            break
        used += size
        recent.append({"prompt": item["prompt"], "answer": item["answer"]})
    return compact.GUARD, recent[::-1], used


def percentile(times):
    return [round(statistics.median(times), 3), round(sorted(times)[math.ceil(0.95 * len(times)) - 1], 3)]


def measure(db, chat, enc, case, question, expected, mode, budget):
    first_ms, final_ms = [], []
    for iteration in range(ROUNDS + 1):
        start = time.perf_counter()
        system, pairs, used = project(db, chat, mode, budget, question)
        body = json.dumps([system, pairs, question], ensure_ascii=False, separators=(",", ":"))
        reader = exact_reader(body) if case == "sparse" else dense_reader(body, case == "history")
        value = next(reader)
        first = (time.perf_counter() - start) * 1000
        output = [value, *reader]
        total = (time.perf_counter() - start) * 1000
        if iteration:
            first_ms.append(first)
            final_ms.append(total)
        assert used <= budget and body.count(question) == 1
        assert all(body.count(text) <= 1 for text in (FACTS if case == "sparse" else DENSE).values())
        if mode == "summary":
            assert output == expected
            if case == "history":
                assert DENSE[20] in body
            elif case == "current":
                assert DENSE[1] not in body and DENSE[20] not in body
            assert not re.search(r"星桥[0-9]+项目", body)
    return {
        "case": case,
        "budget": budget,
        "mode": mode,
        "pairs": len(pairs),
        "bytes": used,
        "tokens": len(enc.encode_ordinary(body)),
        "generation_tokens": 0,
        "hits": sum(a == b for a, b in zip(output, expected, strict=True)),
        "targets": len(expected),
        "stale": int(output[0 if case == "current" else 1] in ("周三", "周四")),
        "other_projects": len(re.findall(r"星桥[0-9]+项目", body)),
        "first_ms": percentile(first_ms),
        "total_ms": percentile(final_ms),
    }


def main():
    import tiktoken

    enc = tiktoken.get_encoding("o200k_base")
    records = []
    for facts, cases in (
        (FACTS, [("sparse", QUESTION, EXPECTED)]),
        (DENSE, [("current", CURRENT, ["周五", "待确认"]), ("history", HISTORY, ["周三", "周五", "待确认"])]),
    ):
        with tempfile.TemporaryDirectory() as tmp, MonkeyPatch.context() as mp:
            chat = Chat(Path(tmp) / "fixture.sqlite", mp)
            docs.projection.__wrapped__(chat, mp)
            for n in range(1, 200):
                docs.send(chat, 10 * n, facts.get(n, f"过渡话题{n}"), "合成答复" + str(n) + "风吹林响" * 14)
            with chat.store._connect() as db:
                db.execute("BEGIN")
                assert db.execute("SELECT count(*) FROM conversation_turns WHERE epoch=1").fetchone()[0] == 199
                for case, question, expected in cases:
                    for budget in (8000, 24000, 88000):
                        rows = {
                            mode: measure(db, chat, enc, case, question, expected, mode, budget)
                            for mode in ("recent", "full", "summary")
                        }
                        records.extend(rows.values())
                        if budget == 88000:
                            assert rows["full"]["pairs"] == 199 and rows["full"]["hits"] == len(expected)
                            assert rows["summary"]["tokens"] < rows["full"]["tokens"]
    print(json.dumps({
        "encoder": "o200k_base", "tiktoken": tiktoken.__version__, "reader": "exact-reader/2",
        "rounds": ROUNDS, "records": records,
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
