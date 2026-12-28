"""Regression boundaries for private and web projection. All inputs are synthetic."""

import json
from copy import copy
from functools import partial
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from agentbridge.core import conversation_compaction as compact
from agentbridge.core import conversation_decisions as decisions
from agentbridge.core import conversation_facts as facts
from agentbridge.core.store_transactions import store_transaction
from agentbridge.database.independent import IndependentDatabase
from tests import test_conversation_compaction as threads
from tests import test_conversation_log_followups as logs
from tests import test_conversation_skill_context as writing

chat, projection, send, mem, usage = (
    threads.chat,
    threads.projection,
    threads.send,
    threads.memory,
    threads.usage,
)
lab, web = logs.lab, logs.chat
INITIAL = "星桥项目交付日约定为周三。"
CHANGED = "更正星桥项目交付日为周五"
NOW = "星桥项目交付日是哪天？"


def content(turn):
    return str((turn["history"], turn.get("skillSystem", "")))


def idle(chat, n, offset=100):
    for i in range(n):
        send(chat, offset + 10 * i, f"闲聊{i}", "好")


def web_sequences(lab):
    with lab.service.tasks._connect() as db:
        seen, before = set(), None
        while True:
            page = logs.conv.view(
                db, logs.OWNER, logs.conv.endpoints(db, logs.OWNER), service=lab.service, before=before
            )
            seen.update(m["seq"] for m in page["messages"])
            if "earlier" not in page:
                return seen
            before = page["earlier"]


@pytest.mark.parametrize("distance", [19, 20, 21, 40, 200])
@pytest.mark.parametrize("mode", ["plain", "notice", "logs", "logs-auto", "weekly", "weekly-auto"])
def test_web_correction_survives_skill_and_revocation(lab, web, mode, distance):
    web("星桥项目周期约定为自然周。", "约定")
    if mode.startswith("logs"):
        web(logs.skills.LOGS, "日志专用标记", choose=logs.skills.MODE if mode == "logs" else None)
    elif mode.startswith("weekly"):
        web("请写周报", "周报专用标记", choose=writing.weekly(lab) if mode == "weekly" else None)
    else:
        web("起草一份通知" if mode == "notice" else "普通问答", "闲谈")
    inserted = writing.messages(lab)[-1]
    assert bool(inserted.get("skill")) == (mode not in ("plain", "notice"))
    assert len(lab.queries) == int(mode.startswith("logs"))
    change = web("更正星桥项目周期为自然月。", "已知悉")
    assert "专用标记" not in content(change)
    for i in range(distance):
        web(f"普通话题{i}", f"闲聊答复{i}")
    result = web("星桥项目统计周期是什么？", "结果")
    assert "自然月" in content(result) and "自然周" not in content(result)
    assert "专用标记" not in content(result)
    history = content(web("星桥项目统计周期的沿革是什么？", "沿革"))
    assert "自然周" in history and "自然月" in history and "专用标记" not in history
    first = content(web("星桥项目最初的统计周期是什么？", "初值"))
    assert "自然周" in first and "自然月" not in first and "专用标记" not in first
    assert len(lab.queries) == int(mode.startswith("logs"))
    before = web_sequences(lab)
    assert before == set(range(1, (distance + 6) * 2 + 1))
    if mode.startswith("logs"):
        IndependentDatabase(lab.service.home).grants.set(logs.OWNER, [], source_id=logs.skills.SOURCE)
    if mode.startswith("weekly"):
        lab.select({"unassigned": True})
    after = web_sequences(lab)
    assert after == before - (set() if mode in ("plain", "notice") else {3, 4})


@pytest.mark.parametrize("scope", ["", "星桥"])
@pytest.mark.parametrize("distance", [0, 21])
def test_field_timeline_never_adds_another_named_project(lab, web, scope, distance):
    web(scope + "项目统计周期约定为自然周。", "已知悉")
    web("请写一份周报", "周报专用标记", choose=writing.weekly(lab))
    web("更正" + scope + "项目统计周期为自然月，例会是什么时候？", "收到")
    web("新星桥项目统计周期约定为自然年。", "另一项目")
    for i in range(distance):
        web(f"话题交流第{i}轮。", "继续")
    current = content(web(scope + "项目当前统计周期是什么？", "自然月"))
    history = content(web(scope + "项目最初和现在统计周期分别是什么，按沿革列出？", "自然周、自然月"))
    assert "自然月" in current and "自然周" not in current
    assert "自然月" in history and "自然周" in history
    assert all(mark not in current + history for mark in ("新星桥", "自然年", "周报专用标记"))


@pytest.mark.parametrize("mode", ["auto", "explicit", "default", "disabled"])
@pytest.mark.parametrize("constraint", ["只用本轮这两句", "仅用我本轮提供的两句话", "只用如下两句"])
def test_current_only_overrides_history_and_preferences(lab, web, mode, constraint):
    web("别处输入", "无关材料")
    writing.memory(lab, "settings", reading=True, writing=True)
    writing.memory(lab, "save", field="report", value="first", days=1, scope="account", audience="both")
    if mode == "default":
        with store_transaction(lab.service.tasks) as db:
            cid = logs.conv.cursor(db, logs.OWNER)["active"]
            decisions.set_preference(db, logs.OWNER, cid, writing.weekly(lab))
    choice = {"disabled": True} if mode == "disabled" else writing.weekly(lab) if mode == "explicit" else None
    out = web(f"请写周报，{constraint}。联调已完成。测试已通过。", "新材料", choose=choice)
    assert (
        out["history"] == [] and "无关材料" not in content(out) and "周报结构 · 先写结论" not in content(out)
    )
    assert not lab.queries
    last = writing.messages(lab)[-1]
    assert bool(last.get("skill")) == (mode != "disabled") and not last["contextUsage"].get("memoryFields")


@pytest.mark.parametrize("distance", [19, 20, 21, 40, 200])
@pytest.mark.parametrize("sep", ["，", "。", "\n"])
def test_mixed_correction_window(chat, projection, distance, sep):
    send(chat, 10, INITIAL, "好")
    projection["selection"] = dict(
        skill={"id": "weekly"}, proof={"binding_id": "weekly"}, instructions="写法"
    )
    send(chat, 20, "帮我写一份周报", "受限标记")
    projection["selection"] = {}
    send(chat, 30, CHANGED + sep + "例会日是哪天？", "收到")
    idle(chat, distance)
    current = send(chat, 3000, NOW, "答", host="nanobot")
    assert CHANGED in content(current) and "周三" not in content(current)
    assert "受限标记" not in content(current)
    if distance >= 20:
        assert "例会日是哪天" not in content(current)
    history = content(send(chat, 3010, "星桥项目交付日的沿革？", "答"))
    assert INITIAL in history and CHANGED in history
    first = content(send(chat, 3020, "星桥项目最初交付日？", "答"))
    assert INITIAL in first and CHANGED not in first


@pytest.mark.parametrize(
    "sentence",
    [
        "不要把星桥项目交付日改为周五。",
        "如果把星桥项目交付日改为周五。",
        "星桥项目交付日改成周五了吗",
        "他说“星桥项目交付日改为周五”。",
        "例如，星桥项目交付日改为周五。",
        "假如明年开工，星桥项目交付日改为周五。",
    ],
)
def test_no_change_when_not_asserted(chat, projection, sentence):
    send(chat, 10, INITIAL, "好")
    send(chat, 20, sentence, "结论：更正星桥项目交付日为周五。")
    idle(chat, 20)
    current = content(send(chat, 300, NOW, "答"))
    assert INITIAL in current and "周五" not in current
    send(chat, 310, "取消星桥项目原定周三交付，交付日待定。", "收到")
    idle(chat, 20, 320)
    result = content(send(chat, 540, NOW, "答"))
    assert "待定" in result and INITIAL not in result


@pytest.mark.parametrize("n", [4, 5, 23, 24, 25])
@pytest.mark.parametrize("sep", ["，", "；", "。"])
def test_exact_field_does_not_depend_on_excerpt_count(chat, projection, n, sep):
    lines = [f"更正星桥{i}项目交付日为第{i}天" for i in range(n)]
    send(chat, 10, "星桥0项目交付日定为周日。", "好")
    send(chat, 20, sep.join(lines[::-1]) + "。", "好")
    idle(chat, 20)
    for i in (0, n // 2, n - 1):
        text = content(send(chat, 300 + i * 10, f"星桥{i}项目交付日是哪天？", "答"))
        assert lines[i] in text and "周日" not in text
        assert all(line not in text for j, line in enumerate(lines) if j != i)
    with chat.store._connect() as db:
        assert db.execute("SELECT count(*) FROM conversation_fact_index WHERE ticket=2").fetchone()[0] == n
        assert (
            db.execute(
                "SELECT prior_ticket FROM conversation_fact_index WHERE ticket=2 AND prior_ticket IS NOT NULL"
            ).fetchone()[0]
            == 1
        )


@pytest.mark.parametrize("width", [319, 320, 321, 2400])
def test_long_facts_are_never_clipped(chat, projection, width):
    send(chat, 10, INITIAL, "好")
    line = CHANGED + "甲" * (width - len(CHANGED) - 1) + "。"
    send(chat, 20, line, "收到")
    send(chat, 30, CHANGED + "乙" * 321 + "，不要改为周六。", "收到")
    idle(chat, 20)
    out = send(chat, 400, NOW, None if width > 2000 else "答")
    if width > 2000:
        assert out["directReply"] == compact.TOO_LARGE and not out["history"]
    else:
        assert line in content(out) and INITIAL not in content(out) and "周六" not in content(out)


def test_old_fact_beyond_general_scan_and_truncated_history(chat, projection):
    ids = iter(range(10, 13000, 10))
    send(chat, next(ids), INITIAL, "好")
    for count in range(2, 1202):
        send(chat, next(ids), f"云杉{count}项目交付日约定为周四。", "好")
        if count < 1199:
            continue
        for n in range(20):
            send(chat, next(ids), f"闲聊{n}", "好")
        result = send(chat, next(ids), NOW, "答")
        stats = usage(chat, result)
        assert stats["historyPairs"] == 20 and stats["summarySources"] == [2]
        assert INITIAL in content(result) and "云杉" not in content(result)
        with chat.store._connect() as db:
            # Count actual earlier rows, not tickets (which include previous lookups).
            sizes = db.execute(
                """SELECT count(s.turn),count(f.turn) FROM conversation_turns probe
                   JOIN conversation_turns t ON t.conversation=probe.conversation AND t.epoch=probe.epoch
                     AND t.ticket<probe.ticket-20 AND t.state='answered'
                   LEFT JOIN conversation_summaries s ON s.turn=t.id AND s.policy=1
                   LEFT JOIN conversation_fact_index f ON f.turn=t.id AND f.policy=?
                   WHERE probe.id=?""",
                (facts.POLICY, result["turnId"]),
            ).fetchone()
            assert tuple(sizes) == (count, count)
    general = content(send(chat, 13000, "回忆所有项目约定", "答"))
    assert facts.PARTIAL in general
    for n in range(27):
        send(chat, 13010 + n * 10, f"更正星桥项目交付日为第{n}天。", "好")
    idle(chat, 20, 14000)
    timeline = content(send(chat, 15000, "星桥项目交付日的沿革？", "答"))
    assert facts.PARTIAL in timeline and INITIAL in timeline and "第26天" in timeline


@pytest.mark.parametrize("denied", [None, 4, 8])
def test_timeline_exposes_only_visible_endpoints_and_rechecks_the_missing_segment(chat, projection, denied):
    send(chat, 10, INITIAL, "初值")
    for i in range(27):
        send(chat, 20 + 10 * i, f"更正星桥项目交付日为第{i}天。", "好")
    idle(chat, 21, 300)
    if denied:
        with chat.store._connect() as db:
            db.execute("UPDATE conversation_fact_index SET digest='bad' WHERE ticket=?", (denied,))
    question = "星桥项目交付日的沿革？"
    first = send(chat, 600, question, "概括")
    result = content(first)
    assert facts.PARTIAL in result and INITIAL in result and "第26天" in result
    assert len(usage(chat, first)["summarySources"]) == 24
    if denied:
        assert f"〔{2*denied-1} ·" not in result and f"第{denied-2}天" not in result
        assert facts.GAP in result and "回查序号" not in result
        return
    assert "回查序号1至11之间" in result
    assert all(f"第{i}天" not in result for i in range(4))
    followup = question + "回查序号1至11之间"
    complete = send(chat, 605, followup, "答", host="nanobot")
    assert usage(chat, complete)["summarySources"] == [4, 6, 8, 10]
    assert all(f"第{i}天" in content(complete) for i in range(4))
    assert not complete["history"] and INITIAL not in content(complete) and "第26天" not in content(complete)
    with chat.store._connect() as db:
        db.execute("UPDATE conversation_fact_index SET digest='bad' WHERE ticket=4")
    middle = send(chat, 610, followup, "答")
    body = content(middle)
    assert not middle["history"] and usage(chat, middle)["summarySources"] == [4, 6, 10]
    assert all(f"第{i}天" in body for i in (0, 1, 3))
    assert all(mark not in body for mark in ("第2天", "〔7 ·", INITIAL, "第26天"))
    assert facts.GAP in body


def test_timeline_does_not_disclose_a_withdrawn_source_as_a_boundary(chat, projection, monkeypatch):
    send(chat, 10, INITIAL, "初值")
    for i in range(27):
        send(chat, 20 + 10 * i, f"更正星桥项目交付日为第{i}天。", "好")
    _restore_v2(chat, drop=6)
    idle(chat, 21, 300)
    permitted = decisions.permitted

    def allow(db, service, row, cache=None):
        return row["ticket"] != 6 and permitted(db, service, row, cache)

    monkeypatch.setattr(decisions, "permitted", allow)
    result = content(send(chat, 600, "星桥项目交付日的沿革？", "答"))
    assert facts.GAP in result and INITIAL in result and "第26天" in result
    assert all(t not in result for t in ("回查序号", "第4天", "〔11 ·"))


@pytest.mark.parametrize("copies", [58, 66, 108])
def test_long_clauses_leave_room_for_readable_timeline_segments(chat, projection, copies):
    send(chat, 10, INITIAL, "初值")
    for i in range(27):
        send(chat, 20 + 10 * i, f"更正星桥项目交付日为第{i}天" + "合成" * copies + "。", "收到")
    idle(chat, 21, 300)
    first = send(chat, 600, "星桥项目交付日的沿革？", "答")
    result = content(first)
    assert facts.PARTIAL in result and INITIAL in result and "第26天" in result
    assert "回查序号1至" in result and len(usage(chat, first)["summarySources"]) < 24


def test_deleted_memory_does_not_hide_independent_statement_or_revive_prior(chat, projection):
    mem.enable(chat)
    send(chat, 10, INITIAL, "答")
    item = mem.save(chat)
    send(chat, 20, CHANGED + "。", "依赖偏好")
    idle(chat, 23)
    mem.manage(chat, "delete", id=item["id"])
    mem.save(chat)
    turn = send(chat, 400, NOW, "好", host="nanobot")
    assert CHANGED in content(turn) and "周三" not in content(turn) and "依赖偏好" not in content(turn)
    assert "依赖偏好" not in str(mem.visible(chat))
    with chat.store._connect() as db:
        db.execute("UPDATE conversation_turns SET answer='失效' WHERE ticket=2")
    missing = content(send(chat, 410, NOW, "请核对"))
    assert "周三" not in missing and "周五" not in missing and facts.GAP in missing


@pytest.mark.parametrize("label", ["蓝桐", "星桥"])
@pytest.mark.parametrize("distance", [0, 20])
def test_old_project_never_interpreted_as_new_owner(chat, projection, label, distance):
    mem.enable(chat)
    a = mem.manage(chat, "createProject", label="星桥")["currentProject"]
    mem.save(chat, "period", "week", "project")
    mem.enable(chat, writing=False)
    send(chat, 10, "更正当前项目统计周期为自然季度。", "好")
    mem.enable(chat)
    b = mem.manage(chat, "createProject", label=label)["currentProject"]
    assert a != b
    mem.save(chat, "period", "month", "project")
    idle(chat, distance)
    now = send(chat, 400, label + "项目统计周期是什么？", "答")
    assert "自然月" in content(now) and "自然季度" not in content(now)
    mem.manage(chat, "attach", id=a)
    original = send(chat, 410, "星桥项目统计周期是什么？", "答")
    assert (
        "自然季度" in content(original)
        and "自然月" not in content(original)
        and "自然周" not in content(original)
    )
    assert "自然周" in send(chat, 420, "我保存的项目统计周期是什么？")["directReply"]


def test_rebind_between_receive_and_open_never_retargets(chat, projection):
    mem.enable(chat)
    mem.manage(chat, "createProject", label="甲")
    mem.save(chat, "period", "month", "project")
    question = "当前项目的统计周期是什么？"
    assert chat.call("receive", 10, inputHash=sha256(question.encode()).hexdigest())["mode"] == "shared"
    mem.manage(chat, "createProject", label="乙")
    mem.save(chat, "period", "year", "project")
    result = chat.call("open", 10, message=question, skillProtocol=1)
    assert "自然月" not in content(result) and "自然年" not in content(result)


def legacy_pair(chat):
    # Legacy turns predate the mandatory limits digest on compact UUIDs.
    with patch("agentbridge.core.conversation_turns.uuid4", side_effect=lambda: SimpleNamespace(hex=str(uuid4()))):
        send(chat, 10, INITIAL, "好")
        send(chat, 20, CHANGED + "。", "好")


def test_legacy_known_scope_is_rechecked_unknown_is_not_guessed(chat, projection):
    legacy_pair(chat)
    with chat.store._connect() as db:
        db.execute("DELETE FROM conversation_fact_index")
        db.execute("DELETE FROM conversation_fact_progress")
        db.execute("UPDATE conversation_turn_contexts SET options=?", (json.dumps({"project": None}),))
        db.execute(
            "UPDATE conversation_turn_contexts SET options='{}' WHERE turn IN (SELECT id FROM conversation_turns WHERE ticket=1)"
        )
        compact.initialize(db)
        compact.initialize(db)
    idle(chat, 20)
    now = send(chat, 410, NOW, "好")
    assert CHANGED in content(now) and INITIAL not in content(now)
    with chat.store._connect() as db:
        assert [tuple(r) for r in db.execute("SELECT ticket,independent FROM conversation_fact_index")] == [
            (2, 0)
        ]
        assert db.execute("SELECT incomplete FROM conversation_fact_progress").fetchone()[0] == 1


def test_legacy_unverifiable_correction_blocks_an_older_confirmed_fact(chat, projection):
    legacy_pair(chat)
    with chat.store._connect() as db:
        db.execute("DELETE FROM conversation_fact_index")
        db.execute("DELETE FROM conversation_fact_progress")
        db.execute("UPDATE conversation_turn_contexts SET options=?", (json.dumps({"project": None}),))
        db.execute(
            "UPDATE conversation_turn_contexts SET options='{}' WHERE turn IN (SELECT id FROM conversation_turns WHERE ticket=2)"
        )
    for n in [0, 20]:
        idle(chat, n, 110)
        body = content(send(chat, 100 + n * 20, NOW, "请回查"))
        assert facts.GAP in body and INITIAL not in body and CHANGED not in body


def _restore_v2(chat, *, drop=None, pending=None):
    # Recreate signed policy-2 offsets, including its unscoped pending marker
    # and an already completed cursor. Do not use the new parser as an oracle.
    with chat.store._connect() as db:
        db.execute("DELETE FROM conversation_fact_index WHERE ticket=?", (drop,))
        entries = db.execute(
            """SELECT f.*,t.*,c.options FROM conversation_fact_index f
               JOIN conversation_turns t ON t.id=f.turn
               JOIN conversation_turn_contexts c ON c.turn=f.turn"""
        ).fetchall()
        for old in entries:
            kind, key = old["kind"], old["project"]
            if old["ticket"] == pending:
                kind, key = "pending", facts.project_key("", None)
            digest = facts.checksum(
                old, json.loads(old["options"]), old["scope"], key, old["start"], old["end"],
                old["field"], kind, old["independent"], policy=2,
            )
            db.execute(
                """UPDATE conversation_fact_index SET policy=2,kind=?,project=?,digest=?
                   WHERE turn=? AND start=? AND field=?""",
                (kind, key, digest, old["turn"], old["start"], old["field"]),
            )
        db.execute("DELETE FROM conversation_fact_progress")
        db.execute("INSERT INTO conversation_fact_progress VALUES(?,1,999,999,0)", (chat.cid,))


@pytest.mark.parametrize("corrupt", [False, True])
def test_v2_pending_rebuild_stays_closed_until_complete_and_never_revives_old_value(
    chat, projection, corrupt
):
    send(chat, 10, INITIAL, "初值")
    idle(chat, 101)
    send(chat, 1200, "取消周三交付，日期待定。", "收到")
    _restore_v2(chat, pending=103)
    if corrupt:
        with chat.store._connect() as db:
            db.execute("UPDATE conversation_fact_index SET digest='bad' WHERE ticket=103")
    first = content(send(chat, 1300, NOW, "请确认"))
    assert facts.GAP in first and INITIAL not in first
    with chat.store._connect() as db:
        compact.initialize(db)
        compact.initialize(db)
    for step in (1310, 1320):
        fresh = content(send(chat, step, NOW, "核对", host="nanobot"))
        assert INITIAL not in fresh
        if corrupt:
            assert facts.GAP in fresh and "待定" not in fresh
        else:
            assert "已取消" in fresh and "待定" in fresh
    with chat.store._connect() as db:
        counts = dict(db.execute("SELECT policy,count(*) FROM conversation_fact_index GROUP BY policy"))
        assert counts == {2: 2, facts.POLICY: 1 if corrupt else 2}
    chat.management("clear")
    with chat.store._connect() as db:
        for table in ("conversation_fact_progress", "conversation_fact_index"):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchone()


def test_recovered_clause_requires_the_original_whole_turn_permission(chat, projection):
    mem.enable(chat)
    send(chat, 10, INITIAL, "初值")
    item = mem.save(chat)
    send(chat, 20, CHANGED + "，蓝桐项目交付日不要改成周一。", "依赖偏好")
    _restore_v2(chat, drop=2)
    idle(chat, 21)
    assert CHANGED in content(send(chat, 400, NOW, "答"))
    with chat.store._connect() as db:
        assert db.execute(
            "SELECT independent FROM conversation_fact_index WHERE ticket=2"
        ).fetchone()[0] == 0
    mem.manage(chat, "delete", id=item["id"])
    after = content(send(chat, 410, NOW, "请确认"))
    assert all(v not in after for v in ("周三", "周五", "依赖偏好")) and facts.GAP in after


@pytest.mark.parametrize("other", [False, True])
def test_withdrawal_during_rebuild_waits_for_all_earlier_projects(chat, projection, other):
    send(chat, 10, INITIAL, "初值")
    idle(chat, 99)
    send(chat, 1200, "蓝桐项目交付日约定为周三。" if other else "其他话题", "好")
    _restore_v2(chat)
    partial = content(send(chat, 1210, "取消周三交付，日期待定。", "请核对"))
    assert INITIAL not in partial
    result = content(send(chat, 1220, NOW, "答"))
    if other:
        assert INITIAL in result and "已取消" not in result
    else:
        assert "已取消" in result and "待定" in result and INITIAL not in result


@pytest.mark.parametrize("gap", [0, 21])
def test_delivery_milestones_do_not_overwrite_the_whole_project(chat, projection, gap):
    mem.enable(chat)
    mem.manage(chat, "createProject", label="星桥")
    mem.save(chat, "delivery", "7", "project")
    send(chat, 10, "星桥项目北区二期联调交付截止日期约定为周三。", "好")
    send(chat, 20, "星桥项目北区二期联调交付截止日期更正为周四。", "好")
    send(chat, 30, CHANGED + "。", "好")
    send(chat, 40, "星桥项目南区二期联调交付日定为周一。", "好")
    idle(chat, gap)
    result = content(send(chat, 400, "星桥项目北区二期联调交付日是哪天？", "答"))
    assert "周四" in result and all(v not in result for v in ("周三", "周五", "周一", "周日"))
    overall = content(send(chat, 410, NOW, "答"))
    assert "周五" in overall and all(v not in overall for v in ("周三", "周四", "周一", "周日"))
    timeline = content(send(chat, 420, "星桥项目北区二期联调交付日沿革？", "答"))
    assert "周三" in timeline and "周四" in timeline and "周五" not in timeline


@pytest.mark.parametrize("other", [True, False])
def test_bare_cancellation_requires_a_unique_project(chat, projection, other):
    send(chat, 10, INITIAL, "好")
    if other:
        send(chat, 20, "白鹭项目交付日约定为周三。", "好")
    send(chat, 30, "取消原定周三。", "好")
    idle(chat, 20)
    result = content(send(chat, 400, NOW, "答"))
    if other:
        assert INITIAL in result and "取消原定" not in result
    else:
        assert INITIAL not in result and "已取消" in result


@pytest.mark.parametrize("gap", [0, 21])
@pytest.mark.parametrize("other", [False, True])
def test_bare_withdrawal_and_pending_apply_to_one_project_only(chat, projection, other, gap):
    send(chat, 10, INITIAL, "初值")
    if other:
        send(chat, 20, "蓝桐项目交付日约定为周三。", "另一项目")
    send(chat, 30, "取消周三交付，日期待定。", "收到")
    idle(chat, gap)
    result = content(send(chat, 400, NOW, "答", host="nanobot"))
    if other:
        assert INITIAL in result and "取消周三" not in result
    else:
        assert INITIAL not in result and "待定" in result and "已取消" in result
        pending = content(send(chat, 410, "星桥项目还有哪些待确认？", "答"))
        assert "待定" in pending and INITIAL not in pending
        send(chat, 420, CHANGED + "。", "好")
        resolved = content(send(chat, 430, NOW, "答"))
        assert CHANGED in resolved and "周三" not in resolved and "待定" not in resolved


@pytest.mark.parametrize("gap", [0, 21])
@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("separator", ["，", "；", "。", "\n"])
def test_prohibition_cannot_erase_an_independent_correction(chat, projection, separator, order, gap):
    send(chat, 10, INITIAL, "初值")
    other = "蓝桐项目交付日约定为周四。"
    send(chat, 20, other, "初值")
    clauses = [CHANGED, "蓝桐项目交付日不要改成周一"]
    send(chat, 30, separator.join(clauses[::order]) + "。", "收到")
    idle(chat, gap)
    star = content(send(chat, 400, NOW, "答", host="nanobot"))
    blue = content(send(chat, 410, "蓝桐项目交付日是哪天？", "答"))
    assert CHANGED in star and all(v not in star for v in ("周一", "周三", "周四"))
    assert other in blue and all(v not in blue for v in ("周一", "周三", "周五"))


@pytest.mark.parametrize("gap", [0, 21])
@pytest.mark.parametrize("order", [1, -1])
def test_clashing_same_turn_assertions_require_confirmation(chat, projection, order, gap):
    send(chat, 10, INITIAL, "初值")
    values = ["星桥项目交付日约定为周五", "星桥项目交付日约定为周六"]
    prompt = "，".join(values[::order]) + "。"
    send(chat, 20, prompt, "请确认")
    idle(chat, gap)
    result = content(send(chat, 400, NOW, "请确认", host="nanobot"))
    assert facts.GAP in result and all(v not in result for v in ("周三", "周五", "周六"))
    quote = send(chat, 410, "请引用原话", "答", reply=21)
    assert quote["history"] == [{"prompt": prompt, "answer": "请确认"}]
    send(chat, 420, "星桥项目交付日约定为周一，最终更正星桥项目交付日为周二。", "收到")
    resolved = content(send(chat, 430, NOW, "答"))
    assert "周二" in resolved and all(v not in resolved for v in ("周一", "周三", "周五", "周六"))


@pytest.mark.parametrize("question", ["回忆星桥项目的约定", "回忆所有项目约定"])
@pytest.mark.parametrize(
    ("statement", "required", "forbidden"),
    [
        ("取消周三交付，日期待定。", "待定", (INITIAL,)),
        ("取消原定周三。", "已取消", (INITIAL,)),
        (CHANGED + "，蓝桐项目交付日不要改成周一。", CHANGED, ("周一", INITIAL)),
        ("星桥项目交付日约定为周五，星桥项目交付日约定为周六。", facts.GAP, ("周三", "周五", "周六")),
    ],
)
def test_open_recall_cannot_restore_obsolete_whole_sentences(
    chat, projection, question, statement, required, forbidden
):
    send(chat, 10, INITIAL, "好")
    send(chat, 20, statement, "收到")
    idle(chat, 21)
    result = content(send(chat, 400, question, "答"))
    assert required in result and all(text not in result for text in forbidden)


def test_rejected_sources_do_not_consume_the_history_window(chat, projection, monkeypatch):
    send(chat, 10, INITIAL, "好")
    send(chat, 20, CHANGED + "。", "好")
    idle(chat, 20)
    for i in range(25):
        send(chat, 300 + 10 * i, f"受限标记{i}", "受限答复")
    permitted = decisions.permitted

    def allowed(db, service, row, cache=None):
        return not (row["prompt"] or "").startswith("受限") and permitted(db, service, row, cache)

    monkeypatch.setattr(decisions, "permitted", allowed)
    result = send(chat, 600, NOW, "答")
    assert len(result["history"]) == 20 and usage(chat, result)["compacted"]
    assert CHANGED in content(result) and INITIAL not in content(result) and "受限" not in content(result)


def test_cancelling_superseded_date_does_not_cancel_its_replacement(chat, projection):
    send(chat, 10, INITIAL, "好")
    send(chat, 20, CHANGED + "。", "好")
    send(chat, 30, "取消原定周三。", "好")
    idle(chat, 20)
    body = content(send(chat, 400, NOW, "好"))
    assert CHANGED in body and "周三" not in body and "已取消" not in body


def test_rejoining_same_id_under_a_new_label_preserves_current_value_and_saved_default(chat, projection):
    mem.enable(chat)
    pid = mem.manage(chat, "createProject", label="星 桥项目")["currentProject"]
    mem.save(chat, "period", "week", "project")
    send(chat, 10, "更正星桥项目统计周期为自然月。", "好")
    mem.manage(chat, "detach")
    with chat.store._connect() as db:
        db.execute("UPDATE conversation_memory_projects SET label='蓝 桐' WHERE id=?", (pid,))
    mem.manage(chat, "attach", id=pid)
    idle(chat, 20)
    body = content(send(chat, 400, "蓝桐项目统计周期如何约定？", "好"))
    assert "自然月" in body and "自然周" not in body
    assert "自然周" in send(chat, 410, "我保存的项目统计周期是什么？")["directReply"]


def test_identically_named_projects_of_two_people_share_neither_defaults_nor_corrections(
    chat, projection, monkeypatch
):
    from agentbridge.core import conversation_skills as skills

    # Both users are in the same store. Only route discovery and skill selection are synthetic.
    other = copy(chat)
    other.routes = {
        k: dict(v, key=v["key"].replace(":7", ":8"), generation="other-first")
        for k, v in chat.routes.items()
    }
    other.call = partial(other.call, owner="other")
    routes = {"owner": chat.routes, "other": other.routes}
    monkeypatch.setattr(mem.conv, "endpoints", lambda db, subject: routes.get(subject, {}))
    monkeypatch.setattr(skills, "resolve", lambda *args, **kwargs: {})
    with store_transaction(chat.store) as db:
        other.cid = mem.conv.create(db, "other", "shared", other.routes, list(other.routes))
        mem.conv.point(db, "other", "web", other.cid)
        db.execute("UPDATE conversation_cursors SET changed=changed-2 WHERE subject='other'")

    def change(op, **data):
        with store_transaction(chat.store) as db:
            return mem.memory.manage(
                db,
                "other",
                other.routes,
                dict(
                    action="memory",
                    operation=op,
                    conversationId=other.cid,
                    expectedRevision=mem.conv.cursor(db, "other")["revision"],
                    memoryRevision=mem.memory.settings(db, "other")["revision"],
                    requestId=uuid4().hex,
                    data=data,
                ),
            )

    mem.enable(chat)
    pid = mem.manage(chat, "createProject", label="星桥")["currentProject"]
    mem.save(chat, "period", "week", "project")
    change("settings", reading=True, writing=True)
    second = change("createProject", label="星桥")["currentProject"]
    assert pid != second
    change("save", field="period", value="month", scope="project", days=30, audience="both")
    with pytest.raises(mem.WorkspaceConflictError):
        change("attach", id=pid)
    with pytest.raises(mem.WorkspaceConflictError):
        mem.manage(chat, "attach", id=second)
    send(chat, 10, "更正当前项目统计周期为自然季度。", "好")
    send(other, 10, "更正当前项目统计周期为自然年。", "好")
    for client, own, foreign, saved in (
        (chat, "自然季度", "自然年", "自然周"),
        (other, "自然年", "自然季度", "自然月"),
    ):
        idle(client, 20)
        answer = content(send(client, 400, "星桥项目统计周期如何约定？", "好", host="nanobot"))
        assert own in answer and foreign not in answer and "自然周" not in answer and "自然月" not in answer
        assert send(client, 410, "我保存的项目统计周期是什么？")["directReply"] == "项目统计周期 · " + saved


def test_outage_summary_index_and_read_disabled_catches_up_after_restore(chat, projection, monkeypatch):
    from agentbridge.core.conversation_controls import ENV

    send(chat, 10, INITIAL, "好")
    monkeypatch.setenv(ENV, "summary-read,summary-index")
    send(chat, 20, CHANGED + "。", "好")
    idle(chat, 21)
    monkeypatch.delenv(ENV)
    restored = content(send(chat, 400, NOW, "答", host="nanobot"))
    assert "周五" in restored and "周三" not in restored
    with chat.store._connect() as db:
        assert not db.execute(
            "SELECT 1 FROM conversation_turn_contexts WHERE json_extract(options,'$.pendingFacts') IS NOT NULL"
        ).fetchone()


def test_legacy_rebuild_on_skip_memory_turn_defers_instead_of_permanent_incomplete(chat, projection):
    mem.enable(chat)
    mem.save(chat, "length", "short")
    send(chat, 10, INITIAL, "好")
    send(chat, 20, CHANGED + "。", "好")
    idle(chat, 21)
    with chat.store._connect() as db:
        db.execute("DELETE FROM conversation_fact_index")
        db.execute("DELETE FROM conversation_fact_progress")
    skipped = content(send(chat, 400, "本轮不用记忆，" + NOW, "暂不核对", host="nanobot"))
    assert facts.GAP in skipped and "周三" not in skipped and "周五" not in skipped
    with chat.store._connect() as db:
        prog = db.execute("SELECT incomplete FROM conversation_fact_progress").fetchone()
        assert prog is None or prog[0] == 0
    normal = content(send(chat, 410, NOW, "答", host="nanobot"))
    assert "周五" in normal and "周三" not in normal and facts.GAP not in normal

