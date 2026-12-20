"""Repeatable offline 3D comparison. No customer data, hosted model or business calls.

Use the repository test interpreter with tiktoken 0.14.0 and its o200k_base
vocabulary. The model here is an exact synthetic reader. Times measure local
assembly through first/final output, NOT provider latency or billed tokens.
"""

import argparse
from hashlib import sha256
import json
import math
import re
import statistics
import sqlite3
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
    **{n: f"星桥{n}项目北区二期联调交付截止日期已确定为下月{n % 28 + 1}日。" for n in range(30, 65)},
}
CURRENT = "星桥项目北区二期联调交付截止日期是哪天，还有什么待确认？"
HISTORY = "星桥项目北区二期联调交付截止日期最初和现在分别是哪天，列出沿革和待确认项。"
ROUNDS = 25
MIXED = {**DENSE, 149: "请按结构整理以下文字", 150: "更正星桥项目交付日为周五。例会日是哪天？"}
WHOLE = "星桥项目整体交付日是哪天，还有什么待确认？"
# Retain the original, genuinely different project-wide correction. Verify
# both scopes, plus a paired corpus in which the user corrects the phase itself.
CLEAR = {**DENSE, 150: "更正星桥项目北区二期联调交付日为周五。"}
CLEAR_MIXED = {**MIXED, 150: CLEAR[150] + "例会日是哪天？"}
GROUPS = (
    (FACTS, [("sparse", QUESTION, EXPECTED)]),
    (CLEAR, [("current", CURRENT, ["周五", "待确认"]), ("history", HISTORY, ["周三", "周五", "待确认"])]),
    (CLEAR_MIXED, [("mixed", CURRENT, ["周五", "待确认"])]),
    (
        DENSE,
        [
            ("phase", CURRENT, ["周四", "待确认"]),
            ("phase_history", HISTORY, ["周三", "周四", "待确认"]),
            ("whole", WHOLE, ["周五", "待确认"]),
        ],
    ),
    (MIXED, [("mixed_phase", CURRENT, ["周四", "待确认"])]),
)


def exact_reader(body):
    """Deterministic model of evidence retrieval, blind to the expected values."""
    values = re.findall("交付日为(周.)", body)
    yield values[0] if "最初约定交付日" in body else None
    yield values[-1] if values else None
    for field in ["运输上限确定为", "第二期代号为"]:
        hits = re.findall(field + r"([^。]+)。", body)
        yield hits[-1] if hits else None


def dense_reader(body, case):
    scope = "" if case == "whole" else "北区二期联调"
    dates = re.findall(r"星桥项目" + scope + r"(?:交付截止日期(?:约定|更正)|交付日)为(周.)。", body)
    if case.endswith("history"):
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


def measure(db, chat, enc, case, question, expected, mode, budget, baseline):
    first_ms, final_ms = [], []
    statements = []
    db.set_trace_callback(lambda sql: statements.append(sql.split()[0].upper()))
    try:
        project(db, chat, mode, budget, question)
    finally:
        db.set_trace_callback(None)
    for iteration in range(ROUNDS + 1):
        start = time.perf_counter()
        system, pairs, used = project(db, chat, mode, budget, question)
        body = json.dumps([system, pairs, question], ensure_ascii=False, separators=(",", ":"))
        reader = exact_reader(body) if case == "sparse" else dense_reader(body, case)
        value = next(reader)
        first = (time.perf_counter() - start) * 1000
        output = [value, *reader]
        total = (time.perf_counter() - start) * 1000
        if iteration:
            first_ms.append(first)
            final_ms.append(total)
        assert used <= budget and body.count(question) == 1
        assert all(body.count(text) <= 1 for text in (FACTS if case == "sparse" else DENSE).values())
        if mode == "summary" and not baseline:
            assert output == expected
            if case.endswith("history"):
                assert DENSE[20] in body
            elif case in ("current", "mixed", "whole"):
                assert DENSE[1] not in body and DENSE[20] not in body
            if "phase" in case:
                assert DENSE[150] not in body
                if not case.endswith("history"):
                    assert DENSE[1] not in body
            assert not re.search(r"星桥[0-9]+项目", body)
    return {
        "case": case,
        "budget": budget,
        "mode": mode,
        "pairs": len(pairs),
        "bytes": used,
        "serialized_bytes": compact.cost(body),
        "sql_statements": len(statements),
        "sql_selects": statements.count("SELECT"),
        "model_calls": 0,
        "business_queries": 0,
        "tokens": len(enc.encode_ordinary(body)),
        "generation_tokens": 0,
        "hits": sum(a == b for a, b in zip(output, expected, strict=True)),
        "targets": len(expected),
        "stale": int(
            output[-2 if case != "sparse" else 1] in ({"周三"} if "phase" in case else {"周三", "周四"})
        ),
        "other_projects": len(re.findall(r"星桥[0-9]+项目", body)),
        "samples_ms": [first_ms, final_ms],
        "first_ms": percentile(first_ms),
        "total_ms": percentile(final_ms),
    }


def loopback(db, chat, question, case, expected, budget, baseline):
    """Repeat the full local receive/open/check/finish/present conversation protocol.

    Clone the exact same 199 turns outside each timed interval. The response
    is produced by the same local reader as the assembly-only comparison.
    """
    elapsed = []
    first_ms = []
    original = chat.store.db_path
    try:
        for n in range(ROUNDS + 1):
            chat.store.db_path = original.with_name(f"{case}-{budget}-{n}.db")
            target = sqlite3.connect(chat.store.db_path)
            try:
                db.backup(target)
            finally:
                target.close()
            started = time.perf_counter()
            assert (
                chat.call("receive", 2000, inputHash=sha256(question.encode()).hexdigest())["mode"]
                == "shared"
            )
            result = chat.call("open", 2000, message=question, skillProtocol=1, inputBudget=budget)
            body = json.dumps([result.get("skillSystem"), result["history"], question], ensure_ascii=False)
            reader = exact_reader(body) if case == "sparse" else dense_reader(body, case)
            first = next(reader)
            delay = (time.perf_counter() - started) * 1000
            values = [first, *reader]
            if not baseline:
                assert values == expected
            docs.finish(chat, 2000, result, str(values))
            if n:
                first_ms.append(delay)
                elapsed.append((time.perf_counter() - started) * 1000)
    finally:
        chat.store.db_path = original
    return dict(
        case=case,
        budget=budget,
        samples_ms=[first_ms, elapsed],
        first_ms=percentile(first_ms),
        total_ms=percentile(elapsed),
        correct=values == expected,
    )


def space(db, path):
    def size(p):
        return p.stat().st_size if p.exists() else 0

    pages = db.execute("PRAGMA page_count").fetchone()[0]
    free = db.execute("PRAGMA freelist_count").fetchone()[0]
    stat = db.execute("""SELECT sum(payload),sum(CASE WHEN name IN
                       (SELECT name FROM sqlite_master WHERE type='index') THEN payload ELSE 0 END),
                       sum(CASE WHEN name LIKE 'conversation_media_%' THEN payload ELSE 0 END)
                       FROM dbstat""").fetchone()
    return dict(
        allocated_bytes=size(path),
        used_pages=pages - free,
        page_size=db.execute("PRAGMA page_size").fetchone()[0],
        payload_bytes=stat[0],
        index_payload_bytes=stat[1],
        media_payload_bytes=stat[2],
        journal_bytes=sum(size(Path(str(path) + suffix)) for suffix in ("-wal", "-shm", "-journal")),
    )


def growth():
    with tempfile.TemporaryDirectory() as tmp, MonkeyPatch.context() as mp:
        path = Path(tmp) / "storage.db"
        chat = Chat(path, mp)
        docs.projection.__wrapped__(chat, mp)
        samples = {}
        for n in range(2401):
            if n:
                pos = (n - 1) % 40
                prompt = f"第{n:04d}轮小结"
                if pos == 0:
                    prompt = f"更正星桥项目交付日为周{'一二三四五'[n // 40 % 5]}。"
                elif pos == 25:
                    prompt = "星桥项目交付日是哪天？"
                docs.send(chat, n * 10, prompt, f"合成答复{n:04d}")
            if n in (0, 200, 1200, 2400):
                with chat.store._connect() as db:
                    samples[n] = space(db, path)
        with chat.store._connect() as db:
            count = db.execute("SELECT count(*) FROM conversation_fact_index").fetchone()[0]
            for item in db.execute("SELECT * FROM conversation_turns WHERE ticket%40=1"):
                compact.index(db, item, item["answer"])
            assert db.execute("SELECT count(*) FROM conversation_fact_index").fetchone()[0] == count == 60
        chat.management("clear")
        with chat.store._connect() as db:
            for table in (
                "conversation_dependencies",
                "conversation_fact_index",
                "conversation_summaries",
                "conversation_fact_progress",
                "conversation_memory_sources",
                "conversation_summary_reads",
            ):
                assert not db.execute(f"SELECT 1 FROM {table}").fetchone()
            for table in ("conversation_renderings", "conversation_delivery_groups"):
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    assert not db.execute(f"SELECT 1 FROM {table}").fetchone()
            cleared = space(db, path)
        first = samples[1200]["payload_bytes"] - samples[0]["payload_bytes"]
        last = samples[2400]["payload_bytes"] - samples[1200]["payload_bytes"]
        assert last <= first * 1.25, (first, last)
        return dict(samples=samples, ratio=last / first, after_clear=cleared, indexed=count)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", action="store_true", help="Record legacy misses for comparison")
    parser.add_argument(
        "--storage", action="store_true", help="Include the 2400-turn growth and cleanup check"
    )
    args = parser.parse_args()
    import tiktoken

    enc = tiktoken.get_encoding("o200k_base")
    records, loops = [], []
    for facts, cases in GROUPS:
        with tempfile.TemporaryDirectory() as tmp, MonkeyPatch.context() as mp:
            chat = Chat(Path(tmp) / "fixture.sqlite", mp)
            state = docs.projection.__wrapped__(chat, mp)
            for n in range(1, 200):
                if facts is MIXED or facts is CLEAR_MIXED:
                    state["selection"] = (
                        dict(
                            skill={"id": "weekly"},
                            proof={"binding_id": "internal"},
                            instructions="仅用于本轮",
                        )
                        if n == 149
                        else {}
                    )
                docs.send(chat, 10 * n, facts.get(n, f"过渡话题{n}"), "合成答复" + str(n) + "风吹林响" * 14)
            with chat.store._connect() as db:
                db.execute("BEGIN")
                assert (
                    db.execute("SELECT count(*) FROM conversation_turns WHERE epoch=1").fetchone()[0] == 199
                )
                for case, question, expected in cases:
                    for budget in (8000, 24000, 88000):
                        rows = {
                            mode: measure(
                                db, chat, enc, case, question, expected, mode, budget, args.baseline
                            )
                            for mode in ("recent", "full", "summary")
                        }
                        records.extend(rows.values())
                        loops.append(loopback(db, chat, question, case, expected, budget, args.baseline))
                        if budget == 88000:
                            assert rows["full"]["pairs"] == 199 and rows["full"]["hits"] == len(expected)
                            assert rows["summary"]["tokens"] < rows["full"]["tokens"]
    print(
        json.dumps(
            {
                "encoder": "o200k_base",
                "tiktoken": tiktoken.__version__,
                "reader": "exact-reader/3",
                "rounds": ROUNDS,
                "records": records,
                "local_protocol": loops,
                "storage": growth() if args.storage else None,
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
