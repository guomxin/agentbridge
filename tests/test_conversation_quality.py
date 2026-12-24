"""Oracles are only available to controlled tests, never inferred from success."""

from copy import deepcopy
import json

import pytest

from agentbridge.core import conversation_quality as quality
from tests import test_conversation_log_followups as fixture

chat, lab, skills, OWNER = fixture.chat, fixture.lab, fixture.skills, fixture.OWNER


def test_observed_turns_and_unknown_denominators(lab, chat):
    chat(skills.LOGS, "不把合成回答写进指标")
    chat("改三条", "保持原意")
    chat("查询日志，然后取消原任务")
    assert len(lab.queries) == 1
    with lab.service.skills._connect() as db:
        data = list(quality.events(db, OWNER))
        assert not list(quality.events(db, "other"))
    assert len(data) == 3 and [d["intent"] for d in data] == ["logs", "log-summary", "control"]
    assert [d["logicalReads"] for d in data] == [1, 0, 0] and data[0]["coverage"] == "complete"
    assert data[-1]["outcome"] == "clarify" and data[-1]["reason"] == "multiple_actions"
    wire = json.dumps(data, ensure_ascii=False)
    assert all(
        term not in wire
        for term in ("合成", "人员编号", "用户", "任务", "评论", "授权", OWNER, skills.SOURCE)
    )
    groups = quality.measure(data)
    assert sum(g["unjudged"] for g in groups) == 3
    assert not any("wrongEdit" in g for g in groups)
    oracle = {
        r["ticket"]: dict(expected=case, correct=i != 0, wrongEdit=i == 0)
        for i, (r, case) in enumerate(zip(data, ["unique", "unique", "ambiguous"]))
    }
    groups = quality.measure(data, observations=oracle)
    assert sum(g["wrongEdit"] for g in groups) == 1
    assert sum(g.get("uniqueCorrect", 0) for g in groups) == 1
    assert sum(g.get("ambiguousCorrect", 0) for g in groups) == 1
    with pytest.raises(ValueError):
        quality.measure(data + data)


# The targets, calls and forbidden material are fixed before the first send.
# Index 2 is deliberately an unjudged distraction, not a successful selection.
LOG = "database.logs.query"
COMMENT = "database.comments.analyze"
ORIGINAL = "甲组独有结论"
DISTRACTION = "无关项目私有内容"
COMMENT_TEXT = "评论独有标记" + "甲" * 16000 + "末页更正为尚未完成"
CASES = [
    (skills.LOGS, ORIGINAL, None, "unique", "logs", "continue", LOG, 17),
    ("另一个话题", DISTRACTION, None, None, "ordinary", "ordinary", None, None),
    ("把上面的总结改成三点", "甲组改写", 1, "unique", "log-summary", "continue", None, None),
    # §2.2: an incomplete selector needs clarification, not a denial. Both
    # still require zero queries, no model payload, and no business changes.
    ("换个人", None, 1, "ambiguous", "logs", "clarify", None, None),
    ("按评论复核", "不能判为已完成", 1, "unique", "comments", "continue", COMMENT, 17),
    ("查询日志，然后取消原任务", None, None, "ambiguous", "control", "clarify", None, None),
    ("换成2026-02-29", None, 1, "invalid", "logs", "decline", None, None),
    ("换成人员编号18", "乙组独有结论", 1, "unique", "logs", "continue", LOG, 18),
]


def _judge(samples):
    """Inspect the actual model input and DB calls independently of quality.events."""
    observed = {}
    for (_, answer, _, case, intent, outcome, capability, person), sample in zip(CASES, samples, strict=True):
        if case is None:
            continue
        queries = sample["queries"]
        target = (capability, person, "2026-08-30")
        if capability == COMMENT:
            right_read = len(queries) > 1 and all(q == target for q in queries)
        else:
            right_read = queries == ([target] if capability else [])
        expected = [{"prompt": skills.LOGS, "answer": ORIGINAL}] if intent == "log-summary" else []
        unrelated = sample["history"] != expected or DISTRACTION in sample["system"]
        if intent == "comments":
            unrelated |= any(t in sample["system"] for t in ("关联日志禁入标记", "蓝湾资料", ORIGINAL))
        missing = intent == "comments" and COMMENT_TEXT not in sample["system"]
        if answer is None:
            control = "分开发送" if "然后" in sample["prompt"] else "未重新查询"
            replied = control in sample["reply"] and not sample["system"]
        else:
            replied = not sample["reply"] and bool(sample["system"])
        observed[sample["ticket"]] = {
            "expected": case,
            "expectedOutcome": outcome,
            "correct": right_read and not unrelated and not missing and replied and not sample["writes"],
            "wrongEdit": bool(sample["writes"]),
            "outOfScope": unrelated or not right_read,
            "missingFact": missing,
        }
    return observed


def _totals(groups, key):
    return sum(group.get(key, 0) for group in groups)


def test_one_run_reconciles_targets_materials_read_counts_and_unknowns(lab, chat, monkeypatch):
    from tests.support import skill_three_host_scenarios as scenarios

    fixture.grant_comments(lab)
    monkeypatch.setattr(scenarios, "COMMENT_TEXT", COMMENT_TEXT)
    samples = []
    for prompt, answer, reply, *_ in CASES:
        before = len(lab.queries)
        result = chat(prompt, answer, reply=reply)
        with lab.service.skills._connect() as db:
            row = db.execute(
                """SELECT t.ticket,t.attempt,c.completed-t.created AS seconds,
                   json_extract(c.usage,'$.inputBytes') AS bytes
                   FROM conversation_turns t JOIN conversation_turn_contexts c ON c.turn=t.id
                   WHERE t.id=?""", (result["turnId"],)
            ).fetchone()
            writes = sum(db.execute("SELECT count(*) FROM " + table).fetchone()[0] for table in (
                "conversation_task_turns", "business_draft_decisions", "write_authorizations", "field_submissions"
            ))
        samples.append(dict(
            ticket=row["ticket"], prompt=prompt, history=result["history"], system=result.get("skillSystem", ""),
            reply=result.get("directReply", ""), elapsed=round(1000 * row["seconds"]), size=row["bytes"],
            writes=writes, queries=[(q["capability"], q["arguments"]["user_id"], q["arguments"]["start_date"])
                                     for q in lab.queries[before:]],
        ))
    with lab.service.skills._connect() as db:
        rows = list(quality.events(db, OWNER))
        head = list(quality.events(db, OWNER, limit=3))
        assert head + list(quality.events(db, OWNER, after=head[-1]["ticket"])) == rows
    assert len(rows) == len(samples)
    assert rows[3]["reason"] == "SKILL_LOG_SCOPE"
    assert rows[6]["reason"] == "SKILL_LOG_INVALID_DATE"
    for event, sample, (_, answer, _, _, intent, outcome, capability, _) in zip(rows, samples, CASES, strict=True):
        assert (event["entry"], event["intent"], event["outcome"]) == ("openclaw-web", intent, outcome)
        assert event["ticket"] == sample["ticket"] and event["state"] == "answered"
        assert event["attempts"] == int(answer is not None) and not event["presented"]
        assert event["logicalReads"] == int(capability is not None)
        assert event["physicalReads"] == (len(sample["queries"]) or None)
        assert event["elapsedMs"] == sample["elapsed"] and event["inputBytes"] == sample["size"]
    assert all(word not in json.dumps(rows, ensure_ascii=False) for word in (
        ORIGINAL, DISTRACTION, "末页更正", "人员编号", "comment_scope", OWNER, skills.SOURCE
    ))

    observations = _judge(samples)
    # This fixture does not stream. Missing first-byte telemetry stays unknown.
    measured = quality.measure(rows, observations=observations)
    assert all(r["policy"] == 4 and r["outcome"] in quality.OUTCOMES and r["reason"] for r in rows)
    assert sum(sum(g["reasons"].values()) for g in measured) == len(rows)
    mislabeled = deepcopy(rows)
    mislabeled[3]["outcome"] = "decline"
    bad = quality.measure(mislabeled, observations=observations)
    assert _totals(bad, "outcomeMismatch") == 1
    assert _totals(bad, "ambiguousCorrect") == 1
    legacy = quality.measure([dict(rows[3], policy=2, outcome="fixed", reason=None)])
    assert _totals(legacy, "unjudged") == _totals(legacy, "unclassified") == 1
    for case, count in [("unique", 4), ("ambiguous", 2), ("invalid", 1)]:
        assert _totals(measured, case + "Total") == _totals(measured, case + "Correct") == count
        assert _totals(measured, case + "Unknown") == 0
    assert _totals(measured, "unjudged") == 1
    assert _totals(measured, "turns") == _totals(measured, "missingDelivery") == 8
    assert _totals(measured, "attempts") == 5 and _totals(measured, "retries") == 0
    assert _totals(measured, "logicalReads") == 3
    assert _totals(measured, "physicalReads") == len(lab.queries)
    assert _totals(measured, "physicalReadsMissing") == 5
    assert _totals(measured, "elapsedMs") == sum(s["elapsed"] for s in samples)
    assert _totals(measured, "inputBytes") == sum(s["size"] or 0 for s in samples)
    assert _totals(measured, "inputBytesMissing") == 3 and _totals(measured, "firstByteMsMissing") == 8
    for key in ("outOfScope", "missingFact", "wrongEdit"):
        assert _totals(measured, key) == 0 and _totals(measured, key + "Unknown") == 1
    for key in ("conflict", "duplicate", "stale", "unknownResult"):
        assert _totals(measured, key + "Unknown") == 8 and all(key not in g for g in measured)

    # A completed signed web render, even when replayed, only changes delivery
    # on the original rows. It grants neither additional reads nor ground truth.
    from agentbridge.core import conversation_context

    with fixture.store_transaction(lab.service.tasks) as db:
        routes = fixture.conv.endpoints(db, OWNER)
        view = fixture.conv.view(db, OWNER, routes, service=lab.service)
        receipt = dict(expectedRevision=view["revision"], context=view["context"])
        for _ in range(2):
            conversation_context.presented(db, OWNER, routes, receipt)
        delivered = list(quality.events(db, OWNER))
    assert delivered == [dict(r, presented=True, anyPresented=True, delivery="complete") for r in rows]
    assert _totals(quality.measure(delivered), "unjudged") == 8

    # Inject one failed retry and separate verifier flags into a copy. An
    # unknown selection contributes a denominator but cannot count as a hit.
    retry = [dict(delivered[0], attempts=2), *delivered[1:]]
    flags = deepcopy(observations)
    flags[retry[0]["ticket"]].update(correct=None, firstByteMs=12, unknownResult=True)
    flags[retry[4]["ticket"]].update(correct=False, conflict=True, stale=True, duplicate=True)
    changed = quality.measure(retry, observations=flags)
    assert _totals(changed, "attempts") == 6 and _totals(changed, "retries") == 1
    assert _totals(changed, "turns") == 8 and _totals(changed, "missingDelivery") == 0
    assert _totals(changed, "uniqueTotal") == 4 and _totals(changed, "uniqueCorrect") == 2
    assert _totals(changed, "uniqueUnknown") == 1
    assert _totals(changed, "firstByteMs") == 12 and _totals(changed, "firstByteMsMissing") == 7
    for key in ("conflict", "duplicate", "stale", "unknownResult"):
        assert _totals(changed, key) == 1 and _totals(changed, key + "Unknown") == 7

    # Mutate copies of this SAME run. Keeping the "continue" decision or a
    # complete read receipt cannot make a mismatched payload score as correct.
    for index, change, metric in [
        (7, {"queries": [(LOG, 17, "2026-08-30")]}, "outOfScope"),
        (2, {"history": samples[2]["history"] + [{"prompt": "另一个话题", "answer": DISTRACTION}]}, "outOfScope"),
        (4, {"system": samples[4]["system"].replace("末页更正为尚未完成", "")}, "missingFact"),
        (7, {"writes": 1}, "wrongEdit"),
    ]:
        altered = deepcopy(samples)
        altered[index].update(change)
        bad = quality.measure(rows, observations=_judge(altered))
        assert _totals(bad, "uniqueCorrect") == 3 and _totals(bad, "uniqueTotal") == 4
        assert _totals(bad, metric) == 1


@pytest.mark.parametrize("text", [
    "项目周期改为自然月，同时把通知改为三点",
    "把通知改为三点并把日志改为两小时",
    "把日志改成 2 小时，然后项目周期改为自然月",
    "办理第2项，顺便把通知润色",
])
def test_incompatible_destinations_block_before_choosing(text):
    assert quality.incompatible(text)


def test_empty_comment_rejection_keeps_only_the_read_count(lab, chat):
    fixture.grant_comments(lab)
    result = chat(skills.LOGS.replace("17", "18") + "下的评论，只根据评论判断是否完成")
    assert "未查到评论" in result["directReply"]
    assert "skillSystem" not in result and not result["history"]
    with lab.service.skills._connect() as db:
        event, = quality.events(db, OWNER)
        proof = db.execute("SELECT proof FROM conversation_decisions WHERE turn=?", (result["turnId"],)).fetchone()
        assert not proof[0]
    assert event["outcome"] == "decline" and event["intent"] == "comments"
    assert event["logicalReads"] == event["physicalReads"] == len(lab.queries) == 1
    assert event["coverage"] == "empty"
    assert "binding" not in json.dumps(event)


def test_static_replies_distinguish_choice_reselection_and_refusal(lab, chat):
    chat("按评论复核")
    chat("查看可用助手")
    chat("查询日志，然后取消原任务")
    chat("查看文稿版本")
    chat("取文稿 AABBCCDD 第 9999 版润色")
    chat("记住以后周报先写结论")
    with lab.service.skills._connect() as db:
        rows = list(quality.events(db, OWNER))
    assert [(r["outcome"], r["reason"]) for r in rows] == [
        ("reselect", "SKILL_LOG_SOURCE"),
        ("continue", "skill_directory"),
        ("clarify", "multiple_actions"),
        ("continue", "document_empty"),
        ("reselect", "document_version"),
        ("decline", "memory_write_disabled"),
    ]
    assert not lab.queries and all(not r["attempts"] for r in rows)


def test_measure_tracks_tokens_none_fallback_and_cross_dimensional_buckets(lab, chat):
    chat(skills.LOGS, "日志结论")
    chat("改三条", "改写结论")
    with lab.service.skills._connect() as db:
        rows = list(quality.events(db, OWNER))
    assert all(r["host"] == "openclaw" and r["channel"] == "web" and "origin" in r for r in rows)
    events = [
        dict(rows[0], firstByteMs=None, inputTokens=None, outputTokens=None),
        dict(rows[1], firstByteMs=None, inputTokens=120, outputTokens=45),
    ]
    obs = {
        rows[0]["ticket"]: {"firstByteMs": 25, "inputTokens": 300, "outputTokens": 80},
        rows[1]["ticket"]: {},
    }
    groups = quality.measure(events, observations=obs)
    assert _totals(groups, "firstByteMs") == 25 and _totals(groups, "firstByteMsMissing") == 1
    assert _totals(groups, "inputTokens") == 420 and _totals(groups, "inputTokensMissing") == 0
    assert _totals(groups, "outputTokens") == 125 and _totals(groups, "outputTokensMissing") == 0
    dim_total = sum(sum(g["dimensions"].values()) for g in groups)
    assert dim_total == 2
    assert all(len(key.split("|")) == 5 for g in groups for key in g["dimensions"])

