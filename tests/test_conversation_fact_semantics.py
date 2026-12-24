"""Policy-4 regressions for mixed speech, named entities and inherited evidence."""

import json

import pytest

from agentbridge.core import conversation_facts as facts
from tests import test_conversation_fact_scope as fixtures

chat, projection, send = fixtures.chat, fixtures.projection, fixtures.send
idle, mem, usage, content = fixtures.idle, fixtures.mem, fixtures.usage, fixtures.content
INITIAL, CHANGED, NOW = fixtures.INITIAL, fixtures.CHANGED, fixtures.NOW


@pytest.mark.parametrize("gap", [0, 21])
@pytest.mark.parametrize("question", ["如果例会日冲突怎么办？", "例会日是‘周四’吗？", "“周四”是例会日吗？"])
@pytest.mark.parametrize("reverse", [False, True])
def test_f02_local_qualifiers(chat, projection, question, gap, reverse):
    send(chat, 10, INITIAL, "好")
    combined = question + CHANGED + "。" if reverse else CHANGED + "，" + question
    send(chat, 20, combined, "答")
    idle(chat, gap)
    result = content(send(chat, 400, NOW, "答", host="nanobot"))
    assert CHANGED in result and "周三" not in result and "周四" not in result
    with chat.store._connect() as db:
        assert [r[0] for r in db.execute("SELECT field FROM conversation_fact_index WHERE ticket=2")] == [
            "delivery"
        ]


@pytest.mark.parametrize("gap", [0, 21])
@pytest.mark.parametrize("verb", ["不取消", "暂不取消", "别取消", "不要撤回", "未取消", "不会废止"])
def test_f03_negations_do_not_void_a_value(chat, projection, gap, verb):
    send(chat, 10, INITIAL, "好")
    send(chat, 20, f"星桥项目{verb}周三交付。", "好")
    idle(chat, gap)
    result = content(send(chat, 400, NOW, "答"))
    assert INITIAL in result and "已取消" not in result and verb not in result


@pytest.mark.parametrize("gap", [0, 21])
def test_f03_old_value_inside_replacement_is_not_current(chat, projection, gap):
    send(chat, 10, INITIAL, "好")
    send(chat, 20, "星桥项目交付日由周三改为周五。", "好")
    send(chat, 30, "取消原定周三。", "收到")
    idle(chat, gap)
    result = content(send(chat, 400, NOW, "答"))
    assert "周五" in result and "已取消" not in result and "取消原定周三" not in result
    send(chat, 410, "取消原定周五。", "收到")
    assert "已取消" in content(send(chat, 420, NOW, "答"))


@pytest.mark.parametrize("gap", [0, 21])
@pytest.mark.parametrize("reverse", [False, True])
def test_f04_distinct_parallel_clauses(chat, projection, gap, reverse):
    send(chat, 10, INITIAL, "好")
    send(chat, 20, "蓝桐项目交付日约定为周日。", "好")
    clauses = ["星桥项目交付日为周五", "蓝桐项目交付日为周四"]
    send(chat, 30, "更正" + "、".join(clauses[::-1] if reverse else clauses) + "。", "好")
    idle(chat, gap)
    star = content(send(chat, 400, NOW, "答"))
    blue = content(send(chat, 410, "蓝桐项目交付日是哪天？", "答"))
    assert "周五" in star and "蓝桐" not in star and "周三" not in star
    assert "周四" in blue and "星桥" not in blue and "周日" not in blue


@pytest.mark.parametrize("gap", [0, 21])
@pytest.mark.parametrize("name", ["系统更新", "系统取消", "系统更正", "更新计划"])
def test_m01_m02_name_precedes_verb(chat, projection, gap, name):
    mem.enable(chat)
    mem.manage(chat, "createProject", label="星桥")
    send(chat, 10, f"{name}项目统计周期约定为自然月。", "好")
    send(chat, 20, "星桥项目统计周期约定为自然周。", "好")
    idle(chat, gap)
    own = content(send(chat, 400, f"{name}项目统计周期是什么？", "答"))
    assert "自然月" in own and "自然周" not in own
    send(chat, 410, f"更正{name}项目统计周期为自然年。", "好")
    idle(chat, gap, 420)
    star = content(send(chat, 700, "当前项目统计周期是什么？", "答"))
    assert "自然周" in star and "自然年" not in star and name not in star
    same = content(send(chat, 710, f"{name}项目统计周期是什么？", "答"))
    assert "自然年" in same and "自然月" not in same and "自然周" not in same


@pytest.mark.parametrize("gap", [0, 21, 40])
@pytest.mark.parametrize("prefix", ["", "根据上条回复，"])
def test_f07_m03_restatement_is_never_an_independent_agreement(chat, projection, gap, prefix):
    mem.enable(chat)
    mem.manage(chat, "createProject", label="星桥")
    item = mem.save(chat, "delivery", "5", "project")
    assert "周五" in content(send(chat, 10, NOW, "交付日是周五"))
    suffix = "" if prefix else "，以上仅为你刚给我的回答"
    send(chat, 20, prefix + "星桥项目交付日是周五" + suffix + "。", "周五")
    idle(chat, gap)
    skipped = send(chat, 600, "本轮不用 记忆，" + NOW, "待核对", host="nanobot")
    assert "周五" not in content(skipped)
    assert "周五" in content(send(chat, 610, NOW, "周五"))
    mem.manage(chat, "delete", id=item["id"])
    assert "周五" not in content(send(chat, 620, NOW, "待核对"))
    assert "周五" not in str(mem.visible(chat))
    send(chat, 630, "我本人重新确认星桥项目交付日为周六。", "好")
    assert "周六" in content(send(chat, 640, NOW, "答"))


def test_m04_actual_fields_only(chat, projection):
    mem.enable(chat)
    mem.manage(chat, "createProject", label="星桥")
    mem.save(chat, "period", "week", "project")
    item = mem.save(chat, "delivery", "5", "project")
    result = send(chat, 10, "星桥项目统计周期是什么？", "独立周期")
    assert "自然周" in content(result) and "周五" not in content(result)
    assert usage(chat, result)["memoryFields"] == ["项目统计周期"]
    mem.manage(chat, "delete", id=item["id"])
    assert "独立周期" in str(mem.visible(chat))


@pytest.mark.parametrize(
    "ask",
    [
        "星桥项目已保存的默认统计周期是什么？",
        "我保存的星桥项目统计周期呢？",
        "查看星桥项目已确认的统计周期",
        "星桥项目存档的统计周期是多少？",
    ],
)
def test_m05_stored_and_active_stay_distinct(chat, projection, ask):
    mem.enable(chat)
    mem.manage(chat, "createProject", label="星桥")
    mem.save(chat, "period", "week", "project")
    send(chat, 10, "星桥项目统计周期改为自然月。", "好")
    assert "自然月" in content(send(chat, 20, "当前项目统计周期是什么？", "好"))
    out = send(chat, 30, ask)
    assert out["directReply"] == "项目统计周期 · 自然周" and not out["history"]
    assert "未设置" in send(chat, 40, "本轮不使用记忆，" + ask)["directReply"]
    assert "自然周" not in str(send(chat, 50, ask.replace("星桥", "蓝桐")))


def test_v3_tampering_cannot_revive_an_earlier_value(chat, projection):
    send(chat, 10, INITIAL, "好")
    send(chat, 20, CHANGED + "。", "好")
    with chat.store._connect() as db:
        values = db.execute(
            """SELECT f.*,t.*,c.options FROM conversation_fact_index f JOIN conversation_turns t ON t.id=f.turn
               JOIN conversation_turn_contexts c ON c.turn=f.turn"""
        ).fetchall()
        for old in values:
            digest = facts.checksum(
                old,
                json.loads(old["options"]),
                old["scope"],
                old["project"],
                old["start"],
                old["end"],
                old["field"],
                old["kind"],
                1,
                policy=3,
            )
            db.execute(
                "UPDATE conversation_fact_index SET policy=3,digest=? WHERE turn=?", (digest, old["turn"])
            )
        db.execute("DELETE FROM conversation_fact_progress")
        db.execute("INSERT INTO conversation_fact_progress VALUES(?,1,999,999,0)", ("v3:" + chat.cid,))
        db.execute("UPDATE conversation_fact_index SET digest='bad' WHERE ticket=2")
    idle(chat, 21)
    result = content(send(chat, 400, NOW, "答"))
    assert facts.GAP in result and "周三" not in result and "周五" not in result
    chat.management("clear")
    with chat.store._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_fact_progress").fetchone()


@pytest.mark.parametrize(
    "condition",
    [
        "如果星桥项目交付日为周六，蓝桐项目交付日为周一。",
        "他说星桥项目交付日为周六，蓝桐项目交付日为周一。",
        "“星桥项目交付日为周六。‘蓝桐项目交付日为周一。’”",
        "星桥项目交付日为周六。蓝桐项目交付日为周一。以上仅为你刚给我的回答。",
    ],
)
def test_f02_attribution_is_preserved_across_clause_boundaries(condition):
    assert not list(facts.parse(condition))
    mixed = condition + CHANGED + "。"
    spans = list(facts.parse(mixed))
    assert [mixed[s.start : s.end] for s in spans] == [CHANGED + "。"]


def test_m02_unbound_homonym_requires_an_explicit_project(chat, projection):
    mem.enable(chat)
    one = mem.manage(chat, "createProject", label="系统更新")["currentProject"]
    mem.save(chat, "period", "year", "project")
    mem.manage(chat, "createProject", label="系统 更新")
    mem.save(chat, "period", "month", "project")
    mem.manage(chat, "detach")
    question = "系统更新项目统计周期是什么？"
    result = send(chat, 10, question)
    assert "选择项目" in result["directReply"] and "自然" not in result["directReply"]
    mem.manage(chat, "attach", id=one)
    after = content(send(chat, 20, question, "好"))
    assert "自然年" in after and "自然月" not in after


def test_m05_explicit_comparison_retains_both_authorized_sources(chat, projection):
    mem.enable(chat)
    mem.manage(chat, "createProject", label="星桥")
    mem.save(chat, "period", "week", "project")
    send(chat, 10, "星桥项目统计周期改为自然月。", "好")
    idle(chat, 21)
    ask = "星桥项目当前约定与已保存的默认统计周期分别是什么？"
    result = send(chat, 400, ask, "两项")
    assert "自然月" in content(result) and "项目统计周期 · 自然周" in content(result)
    assert usage(chat, result)["memoryFields"] == ["项目统计周期"]
    skip = content(send(chat, 410, "本轮跳过记忆，" + ask, "本轮只看约定"))
    assert "自然月" in skip and "自然周" not in skip


def test_f07_derived_answer_revalidates_standalone_span_and_predecessor(chat, projection):
    send(chat, 10, INITIAL, "收到")
    send(chat, 20, CHANGED + "。", "收到")
    idle(chat, 21)
    result = send(chat, 400, NOW, "依据该更正")
    assert "周五" in content(result) and "依据该更正" in str(mem.visible(chat))
    with chat.store._connect() as db:
        db.execute("UPDATE conversation_fact_index SET prior_ticket=NULL WHERE ticket=2")
    assert "依据该更正" not in str(mem.visible(chat))
    again = content(send(chat, 410, NOW, "待核对"))
    assert "周三" not in again and "周五" not in again and facts.GAP in again


def test_f07_migration_catches_up_change_in_order_after_restart(chat, projection):
    send(chat, 10, INITIAL, "好")
    idle(chat, 99)
    send(chat, 1200, "更正星桥项目交付日为周四。", "好")
    fixtures._restore_v2(chat)
    send(chat, 1210, CHANGED + "，如果例会日冲突怎么办？", "已记录")
    with chat.store._connect() as db:
        assert json.loads(
            db.execute(
                """SELECT c.options FROM conversation_turn_contexts c JOIN conversation_turns t
               ON t.id=c.turn WHERE t.ticket=102"""
            ).fetchone()[0]
        )["pendingFacts"]
        fixtures.compact.initialize(db)
    current = content(send(chat, 1220, NOW, "好"))
    assert "周五" in current and "周三" not in current and "周四" not in current
    with chat.store._connect() as db:
        assert (
            db.execute(
                "SELECT prior_ticket FROM conversation_fact_index WHERE policy=4 AND ticket=102"
            ).fetchone()[0]
            == 101
        )
        assert not db.execute(
            "SELECT 1 FROM conversation_turn_contexts WHERE json_extract(options,'$.pendingFacts') IS NOT NULL"
        ).fetchone()


@pytest.mark.parametrize("restriction", ["仅用我本轮提供的两句话", "只用如下两句", "只用这两句"])
def test_c04_missing_material_cannot_be_taken_from_a_previous_turn(restriction):
    assert fixtures.compact.current_only_notice("请写周报，" + restriction + "。联调已完成。")
    assert not fixtures.compact.current_only_notice(restriction + "写周报：联调已完成，测试还没补。")
    assert not fixtures.compact.only_current("只根据我引用的原文")


@pytest.mark.parametrize(
    ("field", "old", "new"),
    [
        ("交付日", "2026-08-22", "2026-08-23"),
        ("统计周期", "自然周", "自然月"),
        ("估算单位", "人日", "人时"),
    ],
)
def test_f03_cancellation_compares_canonical_active_value(chat, projection, field, old, new):
    send(chat, 10, f"星桥项目{field}约定为{old}。", "收到")
    send(chat, 20, f"星桥项目{field}由{old}改为{new}。", "好")
    send(chat, 30, f"星桥项目取消原定{field}{old}。", "收到")
    idle(chat, 21)
    ask = f"星桥项目{field}是什么？"
    current = content(send(chat, 400, ask, "答"))
    assert new in current and "已取消" not in current
    send(chat, 410, f"星桥项目取消原定{field}{new}。", "收到")
    assert "已取消" in content(send(chat, 420, ask, "答"))


def test_m03_legacy_derivative_has_no_independent_grant(chat, projection):
    mem.enable(chat)
    mem.manage(chat, "createProject", label="星桥")
    item = mem.save(chat, "delivery", "5", "project")
    source = send(chat, 10, NOW, "旧偏好回答")
    derivative = send(chat, 20, "独立的普通问题", "旧派生回答")
    other = send(chat, 30, "另一个问题", "无关回答")
    with chat.store._connect() as db:
        # Recreate the obsolete whole-turn digest with no standalone span
        # attestation; a policy-3 derivative could have lost its memory edge.
        row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (source["turnId"],)).fetchone()
        db.execute(
            "INSERT INTO conversation_dependencies VALUES(?,?,?)",
            (derivative["turnId"], row["id"], fixtures.compact._hash(row)),
        )
    assert "旧派生回答" in str(mem.visible(chat)) and "周五" not in content(other)
    mem.manage(chat, "delete", id=item["id"])
    visible = str(mem.visible(chat))
    assert "旧派生回答" not in visible and "无关回答" in visible


@pytest.mark.parametrize("prefix", ["请分别说明", "帮我逐项列出", "麻烦再详细回忆", "请你依次核对"])
def test_disambiguate_instruction_modifiers_before_project_names(prefix):
    assert not facts.projects(prefix + "项目最初和现在的交付日、运输上限与第二期代号。")
    assert facts.projects(prefix + "系统更新项目的统计周期。") == {"系统更新"}
    assert facts.projects(prefix + "查看更新项目的统计周期。", "查看更新") == {"查看更新"}


@pytest.mark.parametrize("gap", [0, 21])
@pytest.mark.parametrize(
    "text",
    [
        "更正星桥项目交付日为周五。星桥项目例会日为周四。前一句仅为你刚给我的回答。",
        "更正星桥项目交付日为周五。例会日定在周四。上述例会日仅为示例。",
        "星桥项目例会日定在周四。更正星桥项目交付日为周五。上述例会日为转述。",
        "更正星桥项目交付日为周五，例会日定在周四，上述例会日仅为示例。",
    ],
)
def test_f02_scoped_attribution_preserves_unrelated_assertion(chat, projection, text, gap):
    send(chat, 10, INITIAL, "好")
    send(chat, 20, text, "好")
    idle(chat, gap)
    current = content(send(chat, 400, NOW, "答", host="nanobot"))
    assert CHANGED in current and "周四" not in current and "周三" not in current
    with chat.store._connect() as db:
        assert [r[0] for r in db.execute("SELECT field FROM conversation_fact_index WHERE ticket=2")] == [
            "delivery"
        ]


@pytest.mark.parametrize("negative", ["不打算再取消", "不准备再次撤回", "不会继续申请废止"])
def test_f03_negation_applies_through_modal_chain(chat, projection, negative):
    send(chat, 10, INITIAL, "好")
    send(chat, 20, f"星桥项目{negative}周三交付。", "好")
    idle(chat, 21)
    current = content(send(chat, 400, NOW, "答", host="nanobot"))
    assert INITIAL in current and "已取消" not in current and negative not in current
    send(chat, 410, "取消星桥项目原定周三交付。", "好")
    assert "已取消" in content(send(chat, 420, NOW, "答"))


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("gap", [0, 21])
def test_f04_parallel_predicate_ellipsis_is_local(chat, projection, reverse, gap):
    send(chat, 10, INITIAL, "好")
    send(chat, 20, "蓝桐项目交付日约定为周日。", "好")
    clauses = ["星桥项目交付日为周五", "蓝桐项目交付日周四"]
    send(chat, 30, "更正" + "、".join(clauses[::-1] if reverse else clauses) + "。", "好")
    idle(chat, gap)
    star = content(send(chat, 400, NOW, "答", host="nanobot"))
    blue = content(send(chat, 410, "蓝桐项目交付日是哪天？", "答"))
    assert "周五" in star and "蓝桐" not in star and "周三" not in star
    assert "周四" in blue and "星桥" not in blue and "周日" not in blue


def test_retroactive_scope_and_parallel_value_guards():
    first = "更正星桥项目交付日为周五。"
    second = "蓝桐项目交付日周四。"
    for suffix, expected in [
        ("上述星桥项目交付日仅为示例。", [second]),
        ("上句是转述。", [first]),
        ("以上仅为你刚给我的回答。", []),
    ]:
        prompt = first + second + suffix
        assert [prompt[x.start : x.end] for x in facts.parse(prompt)] == expected
    for text in ["查一下星桥项目交付日周四", "星桥项目交付日周四还是周五？", "蓝桐项目交付日周四吗？"]:
        assert not list(facts.parse(text))
    assert len(list(facts.parse("更正星桥项目交付日为周五、蓝桐项目交付日周四。"))) == 2


@pytest.mark.parametrize("negative", ["不予取消", "不打算立即取消", "未正式撤回", "禁止擅自作废"])
def test_f03_unresolved_negation_never_publishes_a_withdrawal(chat, projection, negative):
    send(chat, 10, INITIAL, "好")
    send(chat, 20, f"星桥项目{negative}周三交付。", "收到")
    with chat.store._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_fact_index WHERE ticket=2").fetchone()
    for step, gap in ((30, 0), (400, 21)):
        idle(chat, gap)
        current = content(send(chat, step, NOW, "答", host="nanobot"))
        assert INITIAL in current and "已取消" not in current and negative not in current
    send(chat, 410, "星桥项目正式取消周三交付，日期待定。", "好")
    current = content(send(chat, 420, NOW, "答", host="nanobot"))
    assert "已取消" in current and "日期待定" in current and INITIAL not in current


def test_f03_skip_memory_does_not_negate_an_independent_withdrawal(chat, projection):
    send(chat, 10, INITIAL, "好")
    send(chat, 20, "本轮不用记忆，星桥项目取消原定周三交付，日期待定。", "好")
    idle(chat, 21)
    current = content(send(chat, 400, NOW, "答", host="nanobot"))
    assert "已取消" in current and "待定" in current and INITIAL not in current


@pytest.mark.parametrize(
    "ask",
    [
        "请问星桥项目已保存的默认统计周期是什么？",
        "星桥项目已保存的默认统计周期是多久？",
        "请问　星桥项目已保存的默认统计周期有多长？",
    ],
)
def test_m05_archive_question_stays_out_of_session_facts(chat, projection, ask):
    mem.enable(chat)
    mem.manage(chat, "createProject", label="星桥")
    mem.save(chat, "period", "week", "project")
    send(chat, 10, "星桥项目统计周期改为自然季度。", "好")
    for n, gap in ((20, 0), (400, 21)):
        idle(chat, gap)
        saved = send(chat, n, ask, host="nanobot")
        assert saved["directReply"] == "项目统计周期 · 自然周" and not saved["history"]
        assert usage(chat, saved)["memoryFields"] == ["项目统计周期"]
    skipped = send(chat, 410, "本轮不用记忆，" + ask, host="nanobot")
    assert "未设置" in skipped["directReply"] and not skipped["history"]
    assert "自然季度" in content(send(chat, 420, "星桥项目统计周期是什么？", "答"))


@pytest.mark.parametrize(
    "ask",
    [
        "星桥项目已保存的默认统计周期按部门划分是什么？",
        "本轮不用记忆，星桥项目已保存的统计周期和交付日分别是什么？",
    ],
)
def test_m05_unknown_archive_qualifiers_request_clarification_without_history(chat, projection, ask):
    mem.enable(chat)
    mem.manage(chat, "createProject", label="星桥")
    mem.save(chat, "period", "week", "project")
    send(chat, 10, "星桥项目统计周期改为自然月。", "好")
    uncertain = send(chat, 20, ask, host="nanobot")
    assert "请" in uncertain["directReply"] and not uncertain["history"]
    assert "自然月" not in str(uncertain) and "自然周" not in str(uncertain)
    with chat.store._connect() as db:
        assert not db.execute(
            "SELECT 1 FROM conversation_memory_sources WHERE turn=?", (uncertain["turnId"],)
        ).fetchone()
    assert send(chat, 30, "星桥项目已保存的默认统计周期是什么？")["directReply"] == "项目统计周期 · 自然周"


def test_m02_m05_polite_prefix_cannot_hide_a_colliding_project_alias(chat, projection):
    mem.enable(chat)
    other = mem.manage(chat, "createProject", label="更正星桥")["currentProject"]
    mem.save(chat, "period", "month", "project")
    mem.manage(chat, "createProject", label="星桥")
    mem.save(chat, "period", "week", "project")
    for n, field in enumerate(("统计周期", "已保存的默认统计周期"), 1):
        ambiguous = send(chat, 10 * n, "请问更正星桥项目" + field + "是什么？", host="nanobot")
        assert "选择项目" in ambiguous["directReply"] and not ambiguous["history"]
        assert "自然周" not in str(ambiguous) and "自然月" not in str(ambiguous)
    mem.manage(chat, "attach", id=other)
    correct = send(chat, 30, "请问更正星桥项目已保存的默认统计周期是什么？")
    assert correct["directReply"] == "项目统计周期 · 自然月"


@pytest.mark.parametrize(
    "sentence",
    [
        "交付日是周五，对吗？",
        "星桥项目交付日是周五，对吗？",
        "星桥项目交付日是周五，例会日是周四，对吗？",
        "请问，星桥项目交付日是周五。",
        "取消原定周三交付，是否属实？",
    ],
)
def test_f02_tag_questions_and_tentative_clauses_never_assert_or_cancel(chat, projection, sentence):
    assert not list(facts.parse(sentence))
    send(chat, 10, INITIAL, "好")
    send(chat, 20, sentence, "待核对")
    idle(chat, 21)
    current = content(send(chat, 400, NOW, "答", host="nanobot"))
    assert INITIAL in current and "周五" not in current and "已取消" not in current


def test_f03_open_vocabulary_cancellation_matches_active_value(chat, projection):
    send(chat, 10, "星桥项目负责人约定为张三。", "收到")
    send(chat, 20, "星桥项目负责人改为李四。", "好")
    send(chat, 30, "取消星桥项目负责人张三。", "收到")
    send(chat, 40, "取消星桥项目原负责人张三。", "收到")
    idle(chat, 21)
    ask = "星桥项目负责人是谁？"
    current = content(send(chat, 400, ask, "答"))
    assert "李四" in current and "已取消" not in current
    send(chat, 410, "取消星桥项目原定负责人李四。", "收到")
    assert "已取消" in content(send(chat, 420, ask, "答"))
    send(chat, 430, "星桥项目负责人改为王五。", "好")
    send(chat, 440, "取消星桥项目负责人。", "收到")
    assert "已取消" in content(send(chat, 450, ask, "答"))


@pytest.mark.parametrize(
    "conflict",
    [
        "更正星桥项目交付日为周五，更正星桥项目交付日为周六。",
        "更正星桥项目交付日为周五，改为周六。",
    ],
)
def test_f04_conflicting_same_turn_changes_require_confirmation(chat, projection, conflict):
    send(chat, 10, INITIAL, "好")
    send(chat, 20, conflict, "请确认")
    idle(chat, 21)
    result = content(send(chat, 400, NOW, "请确认", host="nanobot"))
    assert facts.GAP in result and all(v not in result for v in ("周三", "周五", "周六"))
    send(chat, 410, "星桥项目交付日约定为周一，最终更正星桥项目交付日为周二。", "收到")
    resolved = content(send(chat, 420, NOW, "答"))
    assert "周二" in resolved and all(v not in resolved for v in ("周一", "周三", "周五", "周六"))


def test_f07_fullwidth_space_attribution_never_registers_independent_fact(chat, projection):
    prompt = "星桥项目交付日是周五，以\u3000上仅为你刚给我的回答。"
    assert not list(facts.parse(prompt))
    send(chat, 10, INITIAL, "好")
    send(chat, 20, prompt, "收到")
    idle(chat, 21)
    current = content(send(chat, 400, NOW, "答", host="nanobot"))
    assert INITIAL in current and "周五" not in current


@pytest.mark.parametrize("phrase", ["本轮禁止使用记忆", "本轮严禁参考记忆", "请本轮忽略记忆"])
def test_m03_prohibition_skip_memory_variants(chat, projection, phrase):
    from agentbridge.core import conversation_memory as memory

    assert not memory.skip_requested("不要记住回复简短")
    mem.enable(chat)
    mem.save(chat, "length", "short")
    reply = send(chat, 10, f"{phrase}，我的对话详略偏好是什么？")
    assert "未设置" in reply["directReply"] and usage(chat, reply)["memorySkipped"]


def test_m04_project_name_with_field_keyword_does_not_inject_unrelated_field(chat, projection):
    mem.enable(chat)
    mem.manage(chat, "createProject", label="交付平台")
    delivery_item = mem.save(chat, "delivery", "5", "project")
    mem.save(chat, "period", "week", "project")
    result = send(chat, 10, "交付平台项目统计周期是什么？", "按自然周统计")
    assert "自然周" in content(result) and "周五" not in content(result)
    assert usage(chat, result)["memoryFields"] == ["项目统计周期"]
    mem.manage(chat, "delete", id=delivery_item["id"])
    assert "按自然周统计" in str(mem.visible(chat))


@pytest.mark.parametrize(
    "ask",
    [
        "星桥项目保存的默认统计周期是什么？",
        "星桥项目保存的统计周期默认值是什么？",
    ],
)
def test_m05_saved_default_without_yi_prefix_resolves_archive(chat, projection, ask):
    mem.enable(chat)
    mem.manage(chat, "createProject", label="星桥")
    mem.save(chat, "period", "week", "project")
    send(chat, 10, "星桥项目统计周期改为自然季度。", "好")
    saved = send(chat, 20, ask, host="nanobot")
    assert saved["directReply"] == "项目统计周期 · 自然周" and not saved["history"]
    assert usage(chat, saved)["memoryFields"] == ["项目统计周期"]

