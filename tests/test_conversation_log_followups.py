"""A changed date consumes a verified single-person selector, never an answer."""

import json
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from agentbridge.core import conversation_decisions as decisions
from agentbridge.core import conversation_turns as turns
from agentbridge.core import conversations as conv
from agentbridge.core.store_transactions import store_transaction
from agentbridge.database.independent import IndependentDatabase
from tests import test_conversation_skills as skills

lab = skills.lab
OWNER = skills.OWNER


@pytest.fixture
def chat(lab, monkeypatch):
    service = lab.service
    routes = {
        "lab": {
            "id": "lab",
            "channel": "web",
            "hostType": "openclaw",
            "instanceId": "openclaw-default",
            "key": "test",
            "label": "Web",
            "credential": lab.token,
            "generation": "a",
        }
    }
    monkeypatch.setattr(conv, "endpoints", lambda db, subject: routes if subject == OWNER else {})
    with store_transaction(service.tasks) as db:
        cid = conv.create(db, OWNER, "摘要", routes, ["lab"])
        conv.point(db, OWNER, "web", cid)
        conv.point(db, OWNER, "lab", cid)

    def ask(text, answer=None, *, choose=None, reply=None, admitted_at=None):
        run = uuid4().hex
        with store_transaction(service.tasks) as db:
            view = conv.view(db, OWNER, routes, service=service)
            selected = view["context"]
            if reply:
                selected["reply"] = reply
            tid = turns._enqueue(
                db, OWNER, cid, routes, "lab", run, turns._hash(text), text, context=selected
            )
            if admitted_at:
                db.execute("UPDATE conversation_turns SET created=? WHERE id=?", (admitted_at.timestamp(), tid))
            if choose:
                db.execute(
                    "INSERT INTO conversation_decisions(turn,choice) VALUES(?,?)", (tid, json.dumps(choose))
                )
            row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
            claim = decisions.claim(db, row, run, text)
        result = decisions.resolve_claim(service.workspace, service, lab.host, lab.token, claim)
        assert result["mode"] == "shared"
        data = {**result, "runId": run}
        with store_transaction(service.tasks) as db:

            def current():
                return db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()

            if answer:
                assert "directReply" not in result
                receipt = (
                    {"loadedHash": decisions.digest(result["skillSystem"])} if "skillSystem" in result else {}
                )
                assert turns._operate(db, current(), "check", {**data, "attempt": 1, **receipt}, service)[
                    "allowed"
                ]
            else:
                answer = result["directReply"]
            assert turns._operate(db, current(), "finish", {**data, "answer": answer}, service)["allowed"]
        return result

    return ask


def test_log_followup_exact_scope_and_rewrite_do_not_mix_other_turns(lab, chat):
    first = chat(skills.LOGS, "总结一 · 不用其他资料", choose=skills.MODE)
    assert not first["history"] and len(lab.queries) == 1
    chat("无关工作", "不要带入")
    rewrite = chat("把上面的总结改成三点", "三点 · 人员编号18", reply=1)
    assert rewrite["history"] == [{"prompt": skills.LOGS, "answer": "总结一 · 不用其他资料"}]
    assert len(lab.queries) == 1 and "蓝湾资料" not in str(rewrite)
    chat("改成一句话", "一句话")
    now = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    daily = chat("换成昨天的日志", "昨天的总结")
    assert not daily["history"] and str(now - timedelta(days=1)) in daily["skillSystem"]
    assert "蓝湾资料" not in str(daily)
    assert len(lab.queries) == 2 and lab.queries[-1]["arguments"]["user_id"] == 17
    next_day = chat("改查2026-08-30的工作日志", "当日摘要")
    assert len(lab.queries) == 3 and "蓝湾资料" in next_day["skillSystem"]
    assert len(lab.service.skills.load_history(OWNER)) == 3


def test_no_authority_from_ordinary_messages_and_no_retry_after_revocation(lab, chat):
    chat("请写一句话", "合成日志库 人员编号17 已查")
    assert "未重新查询" in chat("换成昨天的日志")["directReply"]
    assert not lab.queries
    chat(skills.LOGS, "总结")
    grants = IndependentDatabase(lab.service.home).grants
    grants.set(OWNER, [], source_id=skills.SOURCE)
    grants.set(OWNER, ["database.directory", "database.logs.query"], source_id=skills.SOURCE)
    assert "未重新查询" in chat("换成昨天的日志")["directReply"]
    assert len(lab.queries) == 1


def test_choice_cannot_change_original_person_or_database(lab, chat):
    chat(skills.LOGS, "总结")
    assert "未重新查询" in chat("换成昨天的日志", choose={**skills.MODE, "source_id": "other"})["directReply"]
    assert len(lab.queries) == 1


@pytest.mark.parametrize("question", ["那昨天呢？", "换成昨天", "昨天的呢", "再核实一下", "改查2026-09-01"])
def test_refresh_and_rewrite_do_not_leak_previous_material(lab, chat, question):
    chat(skills.LOGS, "旧总结")
    assert chat("改三条", "三条旧证据")["history"][0]["answer"] == "旧总结"
    assert chat("不要查，只改写", "保留不确定")["history"]
    assert len(lab.queries) == 1
    answer = chat(question, "结果")
    assert not answer["history"] and len(lab.queries) == 2
    assert "旧证据" not in str(answer) and "保留不确定" not in str(answer)
    expected = (
        "2026-08-30"
        if "核实" in question
        else "2026-09-01"
        if "09-01" in question
        else str(datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=1))
    )
    assert lab.queries[-1]["arguments"]["start_date"] == expected


def test_switch_and_clarification_require_unambiguous_parameters(lab, chat):
    chat(skills.LOGS, "原范围")
    for prompt in [
        "换个人",
        "换成项目蓝湾",
        "换成昨天和前天",
        "换成2026-02-29",
        "不要查，只根据评论判断是否完成",
    ]:
        assert "未重新查询" in chat(prompt, reply=1)["directReply"]
    assert len(lab.queries) == 1
    chat("换成人员编号18", "换人", reply=1)
    assert lab.queries[-1]["arguments"]["user_id"] == 18
    chat("换成昨天", "新日期")
    assert lab.queries[-1]["arguments"]["user_id"] == 18
    chat("换成项目编号32", "项目范围", reply=1)
    assert "蓝湾资料" in chat("再核实一下", "项目再读")["skillSystem"]


def test_comment_followup_has_separate_read_and_evidence(lab, chat):
    grant_comments(lab)
    chat(skills.LOGS, "日志总结")
    result = chat("按评论复核", "不能判断")
    assert not result["history"] and "评论独有标记" in result["skillSystem"]
    assert "关联日志禁入标记" not in str(result) and "蓝湾资料" not in str(result)
    assert [r["capability"] for r in lab.queries] == ["database.logs.query", COMMENTS]
    assert "未重新查询" in chat("按这条的评论判断是否完成", reply=1)["directReply"]
    assert len(lab.queries) == 2


COMMENTS = "database.comments.analyze"


def grant_comments(lab):
    IndependentDatabase(lab.service.home).grants.set(
        OWNER, ["database.directory", "database.logs.query", COMMENTS], source_id=skills.SOURCE
    )


@pytest.mark.parametrize("manual", [True, False])
def test_direct_comment_authorization_and_empty_evidence(lab, manual):
    prompt = skills.LOGS + "下的评论，只根据评论判断是否完成"
    mode = skills.MODE if manual else None
    assert "不能判断" in lab.ask(prompt, mode)["reply"]
    assert not lab.queries
    grant_comments(lab)
    result = lab.ask(prompt, mode)
    assert "评论独有标记" in result["instructions"] and "关联日志禁入标记" not in str(result)
    assert "未查到评论" in lab.ask(prompt.replace("17", "18"), mode)["reply"]
    assert all(q["capability"] == COMMENTS for q in lab.queries)
    assert {
        event["read_summary"]["coverage"]
        for event in lab.service.skills.load_history(OWNER)
        if "read_summary" in event
    } == {"complete", "empty"}


def test_round_receipt_covers_fragments_and_rejects_missing_tail(lab, monkeypatch):
    from tests.support import skill_three_host_scenarios as scenarios

    grant_comments(lab)
    prompt = skills.LOGS + "下的评论，只根据评论判断是否完成"
    text = "开头" + "甲" * 16000 + "仅尾部更正"
    monkeypatch.setattr(scenarios, "COMMENT_TEXT", text)
    assert text in lab.ask(prompt)["instructions"]
    receipt = lab.service.skills.load_history(OWNER)[0]["read_summary"]
    assert receipt["coverage"] == "complete" and receipt["pages"] == 1 and receipt["fragments"] > 0
    original = IndependentDatabase.execute

    def corrupt(runtime, subject, capability, args, sid):
        page = original(runtime, subject, capability, args, sid)
        if "text_offset" in args:
            page["rows"][0]["passages"][0]["text"] = "缺失"
        return page

    monkeypatch.setattr(IndependentDatabase, "execute", corrupt)
    assert "不能判断" in lab.ask(prompt)["reply"]
    receipt = lab.service.skills.load_history(OWNER)[0]["read_summary"]
    assert receipt["coverage"] == "invalid" and receipt["returned"] == 0


@pytest.mark.parametrize("suffix", ["，北桥项目", "，要求严格同一时点的结论", "，不要查，只根据评论判断"])
def test_unsupported_filters_do_not_widen_scope(lab,suffix):
    assert "reply" in lab.ask(skills.LOGS+suffix,skills.MODE)
    assert not lab.queries


def test_comment_mode_does_not_lose_explicit_day_basis_or_project(lab):
    grant_comments(lab)
    prompt=skills.LOGS+"下的评论，项目编号32，按评论日期复核"
    result=lab.ask(prompt)
    assert "comment_created_at" in result["instructions"]
    assert "评论独有标记" in result["instructions"]
    assert "关联日志禁入标记" not in str(result)


@pytest.fixture
def reads(monkeypatch):
    """Observe actual arguments at the synthetic database boundary."""
    execute = IndependentDatabase.execute
    seen = []

    def check(runtime, subject, capability, args, sid):
        assert subject == OWNER and sid == skills.SOURCE
        seen.append((capability, dict(args)))
        return execute(runtime, subject, capability, args, sid)

    monkeypatch.setattr(IndependentDatabase, "execute", check)
    return seen


@pytest.mark.parametrize("mode", [None, skills.MODE])
def test_filters_require_complete_recognition_before_read_or_load(lab, chat, reads, mode):
    grant_comments(lab)
    for suffix in (
        "，项目编号32、33",
        "，项目ＩＤ：３２，３３",
        "，项目编号32和33",
        "，项目编号32、项目编号33",
        "，项目编号32，标题包含考勤",
        "，仅限标题包含考勤的记录",
        "，只要进度大于一半的记录",
        "，上午九点以后",
        "下的评论，仅限评论人编号18",
        "下的评论，按日志日期和评论发表日期复核",
    ):
        denied = chat(skills.LOGS + suffix, choose=mode)
        assert "directReply" in denied and "skillSystem" not in denied
    assert not reads and not lab.queries and not lab.service.skills.load_history(OWNER)
    result = chat(skills.LOGS + "，项目编号32，请用三点概括", "新总结", choose=mode)
    assert "蓝湾资料" in result["skillSystem"]
    assert len(reads) == 1 and reads[0][1]["project_id"] == "32"
    assert lab.service.skills.load_history(OWNER)[0]["read_summary"]["coverage"] == "complete"


@pytest.mark.parametrize("wording", ["评论发表日期", "评论发布日期", "评论创建时间", "评论的发表时间"])
def test_comment_basis_switch_and_refresh_keep_the_explicit_filter(lab, chat, reads, wording):
    grant_comments(lab)
    first = chat(skills.LOGS + f"下的评论，项目编号32，按{wording}复核", "初读")
    assert "comment_created_at" in first["skillSystem"]
    chat("改三条", "改写")
    chat("再核实一下", "按发表日期重查")
    chat("改按日志日期复核评论", "改按日志日期")
    chat("再核实一下", "按日志日期重查")
    chat("按评论发表日期复核", "再次切换")
    assert [p["date_basis"] for _, p in reads] == [
        "comment_created_at", "comment_created_at", "log_date", "log_date", "comment_created_at"
    ]
    assert all(c == COMMENTS and p["project_id"] == "32" for c, p in reads)


@pytest.mark.parametrize(
    "week,start,end", [("上周", "2026-12-21", "2026-12-28"), ("本周", "2026-12-28", "2027-01-02")]
)
@pytest.mark.parametrize("formatting", [
    "不要查，只改写", "不要查，只改写成三点", "请不要再查询，仅改写成三条",
    "不查库，只把上面的总结改成三点", "只改写三条", "请只改写为两句",
])
def test_week_recheck_preserves_both_endpoints_across_midnight_and_rewrite(
    lab, chat, reads, week, start, end, formatting
):
    grant_comments(lab)
    now = datetime.fromisoformat("2027-01-01T23:59:59+08:00")
    later = now + timedelta(days=3)
    original = f"请总结合成日志库中人员编号17{week}的全部工作日志"
    chat(original, "原周总结", admitted_at=now)
    rewritten = chat(formatting, "三点", admitted_at=later)
    assert [x["answer"] for x in rewritten["history"]] == ["原周总结"]
    assert len(reads) == 1
    check = chat("再核实一下", "复核结果", admitted_at=later)
    comments = chat("按评论复核", "评论结果", admitted_at=later)
    assert not check["history"] and not comments["history"]
    assert "原周总结" not in str(check) and "评论独有标记" in comments["skillSystem"]
    assert [c for c, _ in reads] == ["database.logs.query", "database.logs.query", COMMENTS]
    assert all((p["start_date"], p["end_date_exclusive"], p["user_id"]) == (start, end, 17) for _, p in reads)
    assert reads[-1][1]["date_basis"] == "log_date"
    chat("换成昨天", "新日期", admitted_at=later)
    assert (reads[-1][1]["start_date"], reads[-1][1]["end_date_exclusive"]) == ("2027-01-03", "2027-01-04")
    chat("换成上周", "新周", admitted_at=later)
    assert (reads[-1][1]["start_date"], reads[-1][1]["end_date_exclusive"]) == ("2026-12-28", "2027-01-04")


def test_switch_one_selector_keeps_the_other_and_rejects_ambiguous_ranges(lab, chat, reads):
    chat(skills.LOGS + "，项目编号32", "原总结")
    for prompt in ("换成项目编号32、33", "换成项目编号32，标题包含考勤", "换成上周五", "换成人员编号18、19"):
        assert "未重新查询" in chat(prompt, reply=1)["directReply"]
    assert "未重新查询" in chat("改查2026-02-30的日志", reply=1)["directReply"]
    assert "未重新查询" in chat("换成昨天和前天")["directReply"]
    assert len(reads) == 1
    chat("换成人员编号18", "换人", reply=1)
    chat("换成项目编号33", "换项目")
    chat("再核实一下", "复核")
    assert [(p["user_id"], p["project_id"]) for _, p in reads] == [
        (17, "32"), (18, "32"), (18, "33"), (18, "33")
    ]


@pytest.mark.parametrize("fault", ["earlier_filter", "receipt", "proof"])
def test_previous_inconsistent_selector_or_window_cannot_trigger_another_read(lab, chat, reads, fault):
    chat(skills.LOGS, "合成总结")
    with store_transaction(lab.service.tasks) as db:
        if fault == "earlier_filter":
            db.execute("UPDATE conversation_turns SET prompt=prompt||'，仅限标题包含考勤的记录' WHERE ticket=1")
        elif fault == "receipt":
            db.execute("""UPDATE skill_load_events SET payload_json=json_set(
                          payload_json,'$.last_read.end_date_exclusive','2026-09-02')""")
        else:
            db.execute("""UPDATE conversation_decisions SET proof=json_set(
                          proof,'$.end_date_exclusive','2026-09-02')""")
    if fault == "proof":
        # §6.2. A broken sealed scope is no longer present in a new view.
        # A stale reply is refused at admission, before any model dispatch.
        from agentbridge.workspace.stores import WorkspaceConflictError

        with pytest.raises(WorkspaceConflictError, match="CONVERSATION_CHANGED"):
            chat("再核实一下", reply=1)
        assert "未重新查询" in chat("再核实一下日志")["directReply"]
    else:
        assert "未重新查询" in chat("再核实一下", reply=1)["directReply"]
    assert len(reads) == 1


def test_explicit_private_selector_and_natural_query_shapes_remain_usable(chat, reads):
    selected = f"只使用技能 ID：log-review@{skills.VERSION}，模式：review，来源：synthetic_logs，请求："
    chat(selected + skills.LOGS, "授权范围")
    chat("把上面的总结改成三点", "三点")
    chat("再核实一下", "重查")
    assert len(reads) == 2 and reads[0] == reads[1]
    chat(skills.LOGS + "，请用三点概括", "概括")
    chat("请帮忙总结人员编号17在2026年8月30日的日志，仅限项目编号32", "限定项目")
    chat("请根据合成日志库中人员编号17在2026-08-30的工作日志，追踪暮云接口的进展。", "跟进")
    assert len(reads) == 5 and reads[3][1]["project_id"] == "32"
    assert all(p["start_date"] == "2026-08-30" and p["user_id"] == 17 for _, p in reads)


@pytest.mark.parametrize("suffix", ["", "下的评论，按评论发表日期复核"])
def test_evidence_exposes_only_the_receipt_window_without_snapshot_claims(lab, monkeypatch, suffix):
    from agentbridge.core import conversation_skill_logs

    grant_comments(lab)
    expected = {"started": "2026-08-30T23:59:59+00:00", "finished": "2026-08-31T00:00:02+00:00"}
    stamps = iter(expected.values())

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls.fromisoformat(next(stamps)).astimezone(tz)

    monkeypatch.setattr(conversation_skill_logs, "datetime", Clock)
    response = lab.ask(skills.LOGS + suffix)
    evidence = json.loads(response["instructions"].splitlines()[-1])
    receipt = lab.service.skills.load_history(OWNER)[0]["read_summary"]
    assert evidence["read_window_utc"] == expected == {k: receipt[k] for k in expected}
    assert evidence["start_date"] == "2026-08-30" and evidence["end_date_exclusive"] == "2026-08-31"
    assert "同一时点快照" in response["instructions"]
    assert response["proof"]["binding_id"] not in response["instructions"]
    assert not {"read_summary", "source_revision", "comment_scope"}.intersection(evidence)
