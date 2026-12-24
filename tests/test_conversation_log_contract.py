"""Independent scope, parent and full-text checks for shared log decisions."""
from datetime import datetime

import pytest

from agentbridge.database.independent import IndependentDatabase
from agentbridge.workspace.stores import WorkspaceConflictError
from tests import test_conversation_skills as skills
from tests import test_conversation_log_followups as flow
from tests.support import skill_three_host_scenarios as scenarios

lab, chat, reads = skills.lab, flow.chat, flow.reads
COMMENTS = flow.COMMENTS
LOGS = "database.logs.query"
ASK = "按这条日志的评论判断是否完成"


@pytest.mark.parametrize("mode", [None, skills.MODE])
@pytest.mark.parametrize("query", [
    "人员编号 1 7 昨天", "人员编号 17\n18 昨天", "人员编号17 项目编号3　2 昨天",
    "人员编号17 昨天9点", "人员编号17 在2026-08-30 九点", "人员编号17 昨天上午十点半",
    "人员编号17 昨天 9时30分", "人员编号17 昨天 09:00", "人员编号17 昨天 9 点到11 点",
    f"人员编号{2**63} 昨天", "人员编号0 昨天",
])
def test_partial_selector_cannot_expand_to_an_entire_day_or_join_ids(lab, chat, reads, mode, query):
    denied = chat("请总结合成日志库中" + query + "的工作日志", choose=mode)
    assert denied["directReply"] and not reads and not lab.service.skills.load_history(skills.OWNER)


@pytest.mark.parametrize("mode", [None, skills.MODE])
def test_switch_preserves_delimiters_and_timezone(chat, reads, mode):
    receipt_time = datetime.fromisoformat("2026-03-01T00:00:01+08:00")
    chat(skills.LOGS, "日志汇总", choose=mode)
    for query in ["换成项目编号3 2", "换成人员编号1\n7", "改查昨天九点的日志", "换成周一九点"]:
        assert "未重新查询" in chat(query, choose=mode, reply=1)["directReply"]
    assert len(reads) == 1
    chat("不要查，只改写成三点", "三点", choose=mode, reply=1)
    chat("那昨天呢？", "新日", choose=mode, admitted_at=receipt_time)
    assert len(reads) == 2 and reads[-1][1]["start_date"] == "2026-02-28"
    chat("换成人员编号９００７１９９２５４７４０９９２", "大编号", choose=mode)
    assert reads[-1][1]["user_id"] == str(2**53)
    for stamp, text, start, end in [
        ("2024-03-01T00:00:01+08:00", "那昨天呢", "2024-02-29", "2024-03-01"),
        ("2024-03-04T00:00:00+08:00", "换成上周", "2024-02-26", "2024-03-04"),
        ("2024-03-04T23:59:59+08:00", "换成本周", "2024-03-04", "2024-03-05"),
    ]:
        previous = len(reads)
        chat(text, "按受理日读取", choose=mode, reply=1, admitted_at=datetime.fromisoformat(stamp))
        assert len(reads) == previous + 1
        assert (reads[-1][1]["start_date"], reads[-1][1]["end_date_exclusive"]) == (start, end)


@pytest.mark.parametrize("mode", [None, skills.MODE])
@pytest.mark.parametrize("query", [
    "请只根据该条日志下的评论判断是否完成",
    "请仅凭评论确认是否完成",
    "只看留言，工作完成了吗？",
    "只依据评论看下是否做完了",
    "只看评语，忽略最后一条，再说说办完了吗？",
    "补充情况" * 30 + "，请仅凭评论确认是否完成",
    "仅凭评论确认是否完成，但请不要查询",
    "不要查，只补充上周日志的新进展",
    "再核实一下，" + "情况" * 50 + "，不要查",
    "不要查询，只补证新的日志结论",
])
def test_unavailable_or_conflicting_reads_do_not_reuse_quoted_summary(chat, reads, mode, query):
    chat(skills.LOGS, "原总结不应作为证据")
    result = chat(query, choose=mode, reply=1)
    assert len(reads) == 1 and "原总结不应作为证据" not in str(result)
    assert "skillSystem" not in result and result["directReply"]


@pytest.mark.parametrize("mode", [None, skills.MODE])
@pytest.mark.parametrize("query", [
    "按评论复核", "请仅凭评论确认是否完成", "只看留言，工作完成了吗？",
    "只依据评论看下是否做完了", "仅根据评语，判断工作是否已经办结。",
])
def test_switch_back_from_comments_does_not_inherit_comment_mode(lab, chat, reads, mode, query):
    flow.grant_comments(lab)
    chat(skills.LOGS, "原日志", choose=mode)
    result = chat(query, "评论总结", choose=mode, reply=None if query == "按评论复核" else 1)
    assert not result["history"] and "评论独有标记" in result["skillSystem"]
    assert "蓝湾资料" not in str(result) and "原日志" not in str(result)
    chat("换成昨天", "仍查评论", choose=mode)
    result = chat("改查2026-08-30的工作日志总结", "仅日志", choose=mode)
    assert [k for k, _ in reads] == [LOGS, COMMENTS, COMMENTS, LOGS]
    assert "蓝湾资料" in result["skillSystem"] and "评论独有标记" not in str(result)


@pytest.mark.parametrize("mode", [None, skills.MODE])
@pytest.mark.parametrize("query", [
    "改查日志，不看评论",
    "请改查原范围的工作日志正文，不再看留言。",
    "不看评语，改看日志内容",
    "只看日志正文，不含评论",
])
def test_explicit_log_only_recheck_keeps_original_scope(chat, reads, mode, query):
    # The original grant covers logs only. Excluding comments cannot require
    # comment access or change the person, day, project, or source.
    chat(skills.LOGS + "，项目编号32", "原总结标记", choose=mode)
    result = chat(query, "本轮核实", choose=mode, reply=1)
    assert len(reads) == 2 and reads[0] == reads[1] and reads[1][0] == LOGS
    assert not result["history"] and "蓝湾资料" in result["skillSystem"]
    assert "原总结标记" not in str(result) and "评论独有标记" not in str(result)


@pytest.mark.parametrize("mode", [None, skills.MODE])
def test_excluding_comments_never_overrides_a_read_restriction(lab, chat, reads, mode):
    flow.grant_comments(lab)
    question = "改查日志，不看评论"
    assert chat(question, choose=mode)["directReply"] and not reads
    chat(skills.LOGS, "原日志摘要", choose=mode)
    chat("请仅凭评论确认是否完成", "旧评论标记", choose=mode, reply=2)
    for conflict in (
        "不要查，" + question, question + "，不要再查", "改查日志，不看评论也不看正文",
        "不看评论，改查日志，按评论复核", "改查全部人员的日志，不看评论",
        "改查日志，不看评论，只限标题包含项目的记录", "只用本轮内容，" + question,
    ):
        blocked = chat(conflict, choose=mode, reply=3)
        assert blocked["directReply"] and not blocked["history"] and "skillSystem" not in blocked
    assert [k for k, _ in reads] == [LOGS, COMMENTS]
    resumed = chat(question, "仅日志", choose=mode, reply=3)
    assert not resumed["history"] and "蓝湾资料" in resumed["skillSystem"]
    assert "评论独有标记" not in str(resumed) and "旧评论标记" not in str(resumed)
    assert len(reads) == 3 and reads[-1] == reads[0]
    IndependentDatabase(lab.service.home).grants.set(skills.OWNER, [], source_id=skills.SOURCE)
    with pytest.raises(WorkspaceConflictError, match="CONVERSATION_CHANGED"):
        chat(question, choose=mode, reply=2)
    assert len(reads) == 3


@pytest.mark.parametrize("mode", [None, skills.MODE])
def test_new_sibling_log_cannot_supply_its_comments(lab, chat, reads, monkeypatch, mode):
    flow.grant_comments(lab)
    before = scenarios.RECORDS
    monkeypatch.setattr(scenarios, "RECORDS", before[1:])
    chat(skills.LOGS, "仅日志72", choose=mode)
    monkeypatch.setattr(scenarios, "RECORDS", before)
    answer = chat(ASK, choose=mode)
    assert "未查到评论" in answer["directReply"] and "评论独有标记" not in str(answer)
    assert reads[-1][0] == COMMENTS and str(reads[-1][1]["log_id"]) == "72"


@pytest.mark.parametrize("comment", [True, False])
@pytest.mark.parametrize("length", [0, 16000])
@pytest.mark.parametrize("damage", ["missing", "replaced", "first", "middle"])
def test_any_truncated_or_altered_tail_stops_the_whole_read(lab, monkeypatch, comment, length, damage):
    flow.grant_comments(lab)
    content = "已完成" + "甲" * length + "\n更正，尚未完成"
    monkeypatch.setattr(scenarios, "COMMENT_TEXT", content)
    monkeypatch.setitem(scenarios.RECORDS[1], "content", content)
    execute = IndependentDatabase.execute
    faults = []

    def damaged(*args, **kw):
        page = execute(*args, **kw)
        for row in page["rows"]:
            passages = row["passages"]
            if damage in ("first", "middle") and not faults and passages:
                text = passages[0]["text"]
                offset = 0 if damage == "first" else len(text) // 2
                passages[0]["text"] = text[:offset] + "丙" + text[offset + 1:]
                faults.append(True)
            elif damage in ("missing", "replaced") and passages and "尚未完成" in passages[-1]["text"]:
                if damage == "missing":
                    passages.pop()
                else:
                    passages[-1]["text"] = passages[-1]["text"].replace("尚未", "已经")
                faults.append(True)
        return page

    monkeypatch.setattr(IndependentDatabase, "execute", damaged)
    result = lab.ask(skills.LOGS + ("下的评论，按评论复核" if comment else ""))
    assert faults and set(result) == {"reply"}
    stats = lab.service.skills.load_history(skills.OWNER)[0]["read_summary"]
    assert stats["coverage"] == "invalid" and stats["returned"] == 0
    monkeypatch.setattr(IndependentDatabase, "execute", execute)
    recovered = lab.ask(skills.LOGS + ("下的评论，按评论复核" if comment else ""))
    assert "更正，尚未完成" in recovered["instructions"]


def comment(cid, parent, content, *, log_day=scenarios.DAY, posted=scenarios.DAY, log_text=None):
    return dict(
        id=cid, work_log_id=parent, user_id=17, commenter_id=18, log_date=log_day,
        created_at=posted + " 11:23:00", project_id=32, content=content,
        log_content=log_text or next(row["content"] for row in scenarios.RECORDS if row["log_id"] == parent),
    )


@pytest.mark.parametrize("mode", [None, skills.MODE])
@pytest.mark.parametrize("budget", [4000, 12000])
def test_pinned_parent_rechecked_across_pages_fragments_rewrites_and_requeries(lab, chat, monkeypatch, mode, budget):
    import json
    from agentbridge.database.content import plain_text

    flow.grant_comments(lab)
    original = scenarios.RECORDS
    monkeypatch.setattr(scenarios, "RECORDS", original[1:])
    chat(skills.LOGS + "，项目编号32", "摘要", choose=mode)
    chat("不要查，只改写成三点", "三点")
    monkeypatch.setattr(scenarios, "RECORDS", original)
    first = " 合成一\r\n\r\n" + "甲🙂" * 3400 + "  尾部不能遗漏\n"
    second = "<p>合成二</p><p>" + "乙" * 6000 + "</p>\n  更正，尚未完成"
    monkeypatch.setattr(scenarios, "COMMENT_ROWS", [
        comment(91, 71, "旁行禁止进入"),
        comment(92, 72, first),
        comment(93, 72, second, posted="2026-09-01"),
    ])
    calls = []
    execute = IndependentDatabase.execute

    def observe(runtime, subject, capability, args, sid):
        calls.append((capability, args))
        return execute(runtime, subject, capability, {**args, "max_chars": budget, "page_size": 1}, sid)

    monkeypatch.setattr(IndependentDatabase, "execute", observe)
    for wording in ("请只根据该条日志下的评论判断是否完成", ASK, "再核实一下"):
        calls.clear()
        result = chat(wording, "据评论不能认定完成", choose=mode)
        assert not result["history"]
        system = result["skillSystem"]
        assert all(v not in system for v in ("旁行禁止进入", "蓝湾资料", "暮云接口", "log_receipt", "comment_scope"))
        evidence = json.loads(system.splitlines()[-1])
        assert not {"owner_id", "project_id", "log_id", "source_id", "parent"}.intersection(evidence)
        assert [c["content"] for c in evidence["comments"]] == [plain_text(first), plain_text(second)]
        assert [c["log_date"] for c in evidence["comments"]] == [scenarios.DAY] * 2
        assert all(cap == COMMENTS and args["log_id"] == "72" and args["project_id"] == "32"
                   and args["date_basis"] == "log_date" for cap, args in calls)
        assert any("after" in args for _, args in calls)
        pieces = [args for _, args in calls if "text_offset" in args]
        assert pieces and all("after" not in args and {"expected_revision", "comment_scope", "comment_id"} <= args.keys()
                              for args in pieces)
        stats = lab.service.skills.load_history(skills.OWNER)[0]["read_summary"]
        assert stats["matching"] == 2 and stats["parents"] == 1 and stats["pinned"]
        assert stats["pages"] == 2 and stats["fragments"] == len(pieces)
        assert stats["calls"] == stats["received"] == len(calls)
    calls.clear()
    monkeypatch.setattr(scenarios, "COMMENT_ROWS", None)
    chat("换成昨天", "新日期", choose=mode)
    assert calls[0][0] == COMMENTS and "log_id" not in calls[0][1]


@pytest.mark.parametrize("fault", ["parent", "revision", "identity", "date", "last_parent", "last_revision", "authority"])
def test_bad_parent_or_lost_authority_never_reaches_the_model(lab, chat, monkeypatch, fault):
    flow.grant_comments(lab)
    monkeypatch.setattr(scenarios, "RECORDS", scenarios.RECORDS[:1])
    chat(skills.LOGS, "摘要")
    monkeypatch.setattr(scenarios, "COMMENT_TEXT", "完成" + "甲" * 16000 + "更正，尚未完成")
    execute = IndependentDatabase.execute
    injected = []

    def corrupt(runtime, subject, capability, args, sid):
        result = execute(runtime, subject, capability, args, sid)
        row = result["rows"][0]
        if not fault.startswith("last") or ("text_offset" in args and row["next_text_offset"] is None):
            injected.append(True)
            if fault == "authority":
                runtime.grants.set(subject, ["database.logs.query"], source_id=sid)
            elif fault == "identity":
                row["user_id"] = 18
            elif fault == "date":
                row["log_date"] = "2026-08-31"
            elif fault.endswith("revision"):
                row["log_revision_hash"] = "a" * 64
            else:
                row["work_log_id"] = 72
        return result

    monkeypatch.setattr(IndependentDatabase, "execute", corrupt)
    answer = chat(ASK)
    assert injected and answer["directReply"] and "skillSystem" not in answer
    assert lab.service.skills.load_history(skills.OWNER)[0]["read_summary"]["coverage"] == "invalid"


def test_comments_may_point_to_one_or_multiple_parents_and_honor_date_basis(lab, chat, reads, monkeypatch):
    flow.grant_comments(lab)
    monkeypatch.setattr(scenarios, "COMMENT_ROWS", [
        comment(81, 71, "早写晚评", log_day="2026-08-27"),
        comment(82, 72, "当天日志晚间回复", posted="2026-09-02"),
        comment(83, 71, "当天另一条", log_day="2026-08-27"),
        comment(84, 73, "另一父日志", posted="2026-09-02", log_text="另一父日志正文"),
    ])
    result = chat(skills.LOGS + "下的评论，按评论发表日期复核", "原评论")
    assert "早写晚评" in result["skillSystem"] and "当天日志晚间回复" not in str(result)
    chat(ASK, "锁定同一父日志")
    assert reads[-1][1]["log_id"] == "71"
    result = chat("改按日志日期复核评论", "按日志")
    assert "早写晚评" not in str(result) and "当天日志晚间回复" in result["skillSystem"]
    assert "log_id" not in reads[-1][1]
    assert "未重新查询" in chat(ASK)["directReply"] and len(reads) == 3


@pytest.mark.parametrize("fault", ["old", "changed", "partial", "receipt_swap"])
def test_followup_requires_the_original_sealed_receipt(lab, chat, reads, monkeypatch, fault):
    from agentbridge.core.store_transactions import store_transaction

    flow.grant_comments(lab)
    monkeypatch.setattr(scenarios, "RECORDS", scenarios.RECORDS[:1])
    chat(skills.LOGS, "摘要一")
    chat(skills.LOGS, "摘要二")
    with store_transaction(lab.service.tasks) as db:
        if fault == "partial":
            db.execute("UPDATE skill_load_events SET payload_json=json_set(payload_json,'$.read_summary.coverage','partial')")
        elif fault == "receipt_swap":
            db.execute("""UPDATE conversation_decisions SET proof=json_set(proof,'$.log_receipt',(
                            SELECT json_extract(proof, '$.log_receipt') FROM conversation_decisions
                            JOIN conversation_turns ON id=turn WHERE ticket=1))""")
        elif fault == "changed":
            db.execute("UPDATE conversation_decisions SET proof=json_set(proof,'$.parents',5)")
        else:
            db.execute("UPDATE conversation_decisions SET proof=json_remove(proof,'$.log_receipt')")
    if fault == "partial":
        assert "未重新查询" in chat(ASK, reply=2)["directReply"]
    else:
        with pytest.raises(WorkspaceConflictError, match="CONVERSATION_CHANGED"):
            chat(ASK, reply=2)
        assert "未重新查询" in chat(ASK)["directReply"]
    assert len(reads) == 2


@pytest.mark.parametrize("comment", [True, False])
@pytest.mark.parametrize("fault", ["first", "middle", "wrong_offset", "duplicate", "short", "length", "budget", "legacy"])
def test_every_fragment_contributes_to_the_exact_body(lab, monkeypatch, comment, fault):
    flow.grant_comments(lab)
    text = "正文" + "🙂甲\n\n " * 19 + "乙" * 14500 + "末尾更正"
    monkeypatch.setattr(scenarios, "COMMENT_TEXT", text)
    monkeypatch.setitem(scenarios.RECORDS[1], "content", text)
    execute = IndependentDatabase.execute
    faults = []

    def corrupt(*args):
        page = execute(*args)
        row = page["rows"][0]
        pieces = row["passages"]
        if not faults and (fault == "first" or row["text_offset"] > 0):
            if fault == "legacy":
                page.pop("evidence_format")
            elif fault == "wrong_offset":
                row["text_offset"] += 1
            elif fault == "duplicate":
                pieces.append(pieces[-1])
            elif fault == "short":
                row["next_text_offset"] = None
            elif fault == "length":
                row["total_text_chars"] += 1
            elif fault == "budget":
                raise TimeoutError("mock timeout")
            else:
                pieces[0]["text"] = "丙" + pieces[0]["text"][1:]
            faults.append(True)
        return page

    monkeypatch.setattr(IndependentDatabase, "execute", corrupt)
    result = lab.ask(skills.LOGS + ("下的评论，按评论复核" if comment else ""))
    assert set(result) == {"reply"}
    stats = lab.service.skills.load_history(skills.OWNER)[0]["read_summary"]
    if fault == "budget":
        assert stats["coverage"] == "unknown" and stats["received"] + 1 == stats["calls"]
    else:
        assert faults and stats["coverage"] == "invalid"
    assert stats["returned"] == 0


@pytest.mark.parametrize("size", [16, 17])
def test_physical_call_cap_preserves_all_sixteen_verified_rows(lab, monkeypatch, size):
    execute = IndependentDatabase.execute
    monkeypatch.setattr(scenarios, "RECORDS", [
        dict(scenarios.RECORDS[0], log_id=i + 1, content=f"第{i}行") for i in range(size)
    ])

    def one(runtime, subject, capability, args, sid):
        return execute(runtime, subject, capability, {**args, "page_size": 1}, sid)

    monkeypatch.setattr(IndependentDatabase, "execute", one)
    answer = lab.ask(skills.LOGS)
    stats = lab.service.skills.load_history(skills.OWNER)[0]["read_summary"]
    assert stats["matching"] == stats["requested"] == size
    assert stats["received"] == stats["pages"] == stats["returned"] == stats["calls"] == 16
    if size == 16:
        assert stats["coverage"] == "complete" and all(f"第{i}行" in answer["instructions"] for i in range(16))
    else:
        assert stats["coverage"] == "partial" and stats["stop"] == "read_limit" and set(answer) == {"reply"}


@pytest.mark.parametrize("comment", [True, False])
def test_cutoff_applies_to_initial_read_and_original_rewrite(lab, chat, reads, monkeypatch, comment):
    from agentbridge.core.conversation_controls import ENV
    flow.grant_comments(lab)
    query = skills.LOGS + ("下的评论，按评论复核" if comment else "")
    chat(query, "首次读出")
    monkeypatch.setenv(ENV, "comments-read" if comment else "logs-read")
    with pytest.raises(WorkspaceConflictError, match="CONVERSATION_CHANGED"):
        chat("不要查，只改写成三点", reply=1)
    assert "directReply" in chat("不要查，只把日志改成三点")
    assert "directReply" in chat(query)
    assert len(reads) == 1
    monkeypatch.delenv(ENV)
    chat(query, "恢复")
    assert len(reads) == 2


def test_legacy_proof_hidden_without_retargeting_and_clear_discards_new_locators(lab, chat, reads, monkeypatch):
    from agentbridge.core import conversations as conv
    from agentbridge.core.store_transactions import store_transaction

    flow.grant_comments(lab)
    monkeypatch.setattr(scenarios, "RECORDS", scenarios.RECORDS[:1])
    chat(skills.LOGS, "可信摘要")
    chat(skills.LOGS, "旧策略摘要")
    with store_transaction(lab.service.tasks) as db:
        db.execute("""UPDATE conversation_decisions SET proof=json_remove(
                      proof,'$.log_receipt','$.pinned','$.parents')
                      WHERE turn IN (SELECT id FROM conversation_turns WHERE ticket=2)""")
    # Reopen after a simulated upgrade. The older visible item must not be
    # selected implicitly, but an intentional explicit selection still works.
    with lab.service.skills._connect() as db:
        routes = conv.endpoints(db, skills.OWNER)
        current = conv.view(db, skills.OWNER, routes, service=lab.service)
        assert [m["text"] for m in current["messages"]] == [skills.LOGS, "可信摘要"]
    assert "未重新查询" in chat(ASK)["directReply"] and len(reads) == 2
    result = chat(ASK, "只看原条", reply=1)
    assert scenarios.COMMENT_TEXT in result["skillSystem"] and len(reads) == 3
    with store_transaction(lab.service.tasks) as db:
        status = conv.cursor(db, skills.OWNER)
        assert db.execute("""SELECT count(*) FROM conversation_decisions
                           WHERE json_extract(proof,'$.log_receipt') IS NOT NULL""").fetchone()[0] == 2
        conv.handle_web(db, skills.OWNER, None, None, routes, {
            "action": "clear", "expectedRevision": status["revision"], "conversationId": status["active"],
        }, service=lab.service)
        assert not db.execute("SELECT 1 FROM conversation_decisions").fetchone()
    assert "未重新查询" in chat(ASK)["directReply"] and len(reads) == 3


@pytest.mark.parametrize("mode", [None, skills.MODE])
def test_scoped_first_read_followed_by_trailing_no_read_and_ack_only(lab, chat, reads, monkeypatch, mode):
    flow.grant_comments(lab)
    monkeypatch.setattr(scenarios, "RECORDS", scenarios.RECORDS[:1])
    query = "请查询合成日志库中人员编号17 2026-08-30 的工作日志"
    initial = chat(query, "原结论", choose=mode)
    assert "暮云接口" in initial["skillSystem"]
    rewrite = chat("把上面的总结改成三点，不用再查库。", "原结论分点", choose=mode)
    assert len(reads) == 1 and rewrite["history"][0]["answer"] == "原结论"
    monkeypatch.setattr(scenarios, "COMMENT_TEXT", " 收到。")
    ack = chat(ASK, choose=mode)
    assert "不能据此判断" in ack["directReply"] and "skillSystem" not in ack
    assert len(reads) == 2 and reads[-1][0] == COMMENTS


def test_only_current_rejects_external_evidence_even_with_pinned_skill(lab, chat, reads):
    result = chat("只用本轮内容，" + skills.LOGS, choose=skills.MODE)
    assert "directReply" in result and not reads and not lab.service.skills.load_history(skills.OWNER)


@pytest.mark.parametrize("query", ["只按评论复核", "请仅凭评论确认是否完成", "只看留言，工作完成了吗？"])
def test_disabled_helper_cannot_use_explicit_old_summary_for_new_comments(lab, chat, reads, query):
    flow.grant_comments(lab)
    chat(skills.LOGS, "已完成旧总结")
    answer = chat(query, choose={"disabled": True}, reply=1)
    assert "不能判断" in answer["directReply"] and "已完成旧总结" not in str(answer)
    assert len(reads) == 1


def test_general_writing_question_about_comments_does_not_require_log_evidence(chat, reads):
    result = chat("请给这篇寓言写一段读者评论。", "读者评论")
    assert "skillSystem" not in result and not reads


def test_scoped_hint_respects_numeric_boundaries_before_date_and_format_parsing():
    from agentbridge.core import skill_turn

    for selector in ("人员编号 1 7 在 2026-08-30", "人员编号 17\n18 在 2026-08-30",
                     "人员编号17 在2026-08-30 九点", "人员编号17 在2026-08-30 09:00"):
        assert not skill_turn._scope(skill_turn._normalize(selector), skills.SOURCE)
    valid = skill_turn._normalize("人员编号17 2026-08-30 的工作日志，请总结成三点")
    assert skill_turn._scope(valid, skills.SOURCE)["owner_id"] == "17"


def test_quoted_log_summary_reread_variants_never_reuse_old_summary(lab, chat, reads):
    flow.grant_comments(lab)
    chat(skills.LOGS, "旧日志总结内容")
    assert len(reads) == 1
    reread = chat("再看下昨天的工作日志", "昨天的新总结", reply=1)
    assert len(reads) == 2 and reads[-1][0] == LOGS and "旧日志总结内容" not in str(reread)
    latest_comments = chat("请只看最新的评论", reply=1)
    assert "directReply" in latest_comments and len(reads) == 2 and "旧日志总结内容" not in str(latest_comments)
    disabled_reread = chat("再看下昨天的工作日志", choose={"disabled": True}, reply=1)
    assert "directReply" in disabled_reread and len(reads) == 2 and "旧日志总结内容" not in str(disabled_reread)


def test_switching_back_to_body_from_pinned_comment_preserves_parent_log_filter(lab, chat, reads, monkeypatch):
    flow.grant_comments(lab)
    # Initial query returns only log 71.
    only_71 = [scenarios.RECORDS[0]]
    monkeypatch.setattr(scenarios, "RECORDS", only_71)
    chat(skills.LOGS, "单条日志总结")
    assert len(reads) == 1
    # Later log 72 appears for the same day/owner/project.
    monkeypatch.setattr(scenarios, "RECORDS", [only_71[0], only_71[0] | {"log_id": 72, "content": "新增同日日志72"}])
    # Checking comments on "这条日志" pins parent log 71.
    chat("按这条日志的评论判断是否完成", "评论结论")
    assert len(reads) == 2 and reads[-1][0] == COMMENTS and reads[-1][1].get("log_id") == "71"
    # Switching back to log body must retain parent log 71 filter and exclude newly added log 72.
    body_turn = chat("改查日志正文，不看评论", "正文结论")
    assert len(reads) == 3 and reads[-1][0] == LOGS and reads[-1][1].get("log_id") == "71"
    assert "新增同日日志72" not in body_turn["skillSystem"]
