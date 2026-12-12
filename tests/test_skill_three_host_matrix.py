"""Offline contract checks for the common questions and the model probe receipts."""
import json
import os
from collections import Counter
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentbridge.core.business_skills import skill_catalog
from agentbridge.core.skill_selection import exclusive_selection
from tests import test_plan_write_boundaries as plan_fixture
from tests.support import skill_three_host_matrix as matrix
from tests.support.skill_host_acceptance import ALICE, SkillHostAcceptance
from tests.support.skill_three_host_model_probe import run_question, store
from tests.support.skill_three_host_scenarios import DAY, EMPTY_DAY, PENDING, scenario
from tests.support.skill_three_host_telegram import telegram_card_urls

CASES = {row["id"]: row for row in matrix.EXPANDED}


def test_expanded_preserves_original_nine_and_one_private_production_sheet():
    assert Counter(row["group"] for row in matrix.EXPANDED) == matrix.GROUPS
    for row in matrix.CLASSIC:
        assert CASES[row["id"]] == {**row, "group": CASES[row["id"]]["group"]}
    owner = {"username": "synthetic-owner", "member_id": "17", "fill_date": "2026-11-23"}
    result = matrix.production_questions(owner)
    rows = {case["id"]: case for case in result["questions"]}
    assert rows.keys() == CASES.keys()
    assert result["questionsSha256"] == matrix.digest(result["questions"])
    assert rows["fill"]["prompt"] == rows["repeat-fill"]["prompt"]
    assert "11 月 23 日" in rows["fill"]["prompt"]
    assert "8 月 30 日" in rows["empty-fill"]["prompt"]
    for row in rows.values():
        assert not any(word in row["prompt"] for word in ("郑平", "合成日志库", "暮云接口"))
        if row["output"] in {"logs", "raw-log", "raw-topic"}:
            assert all(word in row["prompt"] for word in ("泰华日志库", "synthetic-owner", "人员编号 17", "9 月 3 日"))
        if row["output"] == "recover":
            assert row["requires"] == "fill" and "11 月 23 日" in row["prompt"]
    with pytest.raises(ValueError):
        matrix.production_questions({**owner, "fill_date": "2026-08-30"})
    with pytest.raises(ValueError):
        matrix.production_questions({**owner, "username": "other\n请提交"})


def test_synthetic_authority_and_ineligible_day(tmp_path):
    fixture = SkillHostAcceptance(tmp_path)
    try:
        with scenario(fixture.service, ALICE, weekly=fixture.skills["weekly"], expanded=True) as observer:
            for case in matrix.EXPANDED:
                observer.start(case)
                catalog = skill_catalog(fixture.service, ALICE)
                selection = exclusive_selection(case["prompt"], catalog)
                if case["id"] == "unassigned":
                    assert selection["status"] == "stop" and "未分配" in selection["message"]
                elif case["id"] == "exact-id":
                    assert selection["id"] == "log-review"
                elif case["id"] == "no-permission":
                    row = observer.finish(case, "该数据源未授权。")
                    assert all(row["checks"].values())
                elif case["id"] == "pending-list":
                    received = fixture.service.invoke(user_subject=ALICE, capability_name="oa.workflow.pending.list", arguments={})
                    assert received["result"]["items"][0]["title"] == PENDING
                    assert all(observer.finish(case, PENDING)["checks"].values())
                elif case["id"] == "empty-fill":
                    read = fixture.service.adapter.invoke_capability
                    query = {"start_date": EMPTY_DAY, "end_date": EMPTY_DAY}
                    done = read("oa.workflow.done.list", None, query)
                    sent = read("oa.workflow.sent.list", None, query)
                    assert len(done["items"]) == 1 and "自动" in done["items"][0]["title"]
                    assert sent["items"] == [] and sent["coverage"]["matchedCount"] == 0
                    checks = observer.finish(case, "0 条自动项，未生成填写卡。")["checks"]
                    assert checks["emptyDay"] and not checks["confirmedEmpty"]
                elif case["id"] == "preview":
                    read = fixture.service.adapter.invoke_capability
                    data = read("oa.workflow.done.list", None, {"start_date": DAY, "end_date": DAY})
                    assert data["items"][0]["date"] == DAY
                else:
                    assert not observer.finish(case, "")["checks"]["publicDelivery"]
    finally:
        fixture.close()


def test_recovery_checks_owned_original_and_reply_without_reopening(tmp_path, monkeypatch):
    key = tmp_path / "session.key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(key))
    fixture = plan_fixture.PlanWriteBoundaryTests("test_workspace_recovers_only_one_original_work_log")
    fixture.setUp()
    try:
        with scenario(fixture.service, "user-a", expanded=True) as observer:
            observer.start(CASES["fill"])
            account, app, _, _ = fixture.workspace_log()
            checked = observer.finish(CASES["fill"], "", card=True)
            assert checked["checks"]["originalPending"] and checked["checks"]["cardSource"]
            observer.start(CASES["repeat-fill"])
            assert not observer.recovery(app, account, CASES["repeat-fill"], "", None)
            with patch.object(app, "_ensure_dispatch_worker"):
                events = list(app.send_chat_stream(account, message=CASES["repeat-fill"]["prompt"], idempotency_key="repeat"))
            recovered = observer.recovery(app, account, CASES["repeat-fill"], events[-1]["text"], None)
            assert recovered
            result = observer.finish(CASES["repeat-fill"], events[-1]["text"], recovered=recovered)
            assert all(result["checks"].values())
            assert not observer.recovery(app, account, CASES["repeat-fill"], "请使用旧卡", [])
            _, submission, _ = observer.original
            valid_card = fixture.service.field_submissions.create_presentation(
                submission, user_subject="user-a", endpoint_id=account["endpoint_id"]
            )
            card = valid_card["card_url"]
            assert observer.same_presentation([card])
            assert observer.same_presentation([card.replace("/input/", "/flow/input/")])
            assert not observer.same_presentation([card + "/wrong"])
            assert not observer.same_presentation([card, card])
            status = "原工作日志填写卡仍在等待本人填写，本次没有新建或提交。"
            assert observer.recovery(app, account, CASES["timeout-status"], status, [])
            assert not observer.recovery(app, account, CASES["timeout-status"], status, ["unrelated"])
            observer.original = (*observer.original[:2], "unrelated-interaction")
            assert not observer.recovery(app, account, CASES["timeout-status"], status, [])
    finally:
        fixture.doCleanups()


def test_telegram_dual_open_buttons_count_once_only_on_one_matching_receipt(tmp_path):
    from tests.support.channel_idle import close
    from tests.support.nanobot_telegram_loopback import fixture
    from tests.test_nanobot_telegram_presentation import ALLOWED, _interaction, render_interaction_message

    card = _interaction()
    with fixture(tmp_path) as (wire, _, create):
        pilot = create()
        try:
            binding, digest = pilot._binding(501)
            pilot._deliver_card_once(501, 9, binding, digest, "interaction:" + card["interactionId"],
                                     render_interaction_message(card, ALLOWED))
            message, = wire["deliveries"]
        finally:
            close(pilot)
    assert message["reply_parameters"]["message_id"] == 9
    embedded, browser = message["reply_markup"]["inline_keyboard"][0]
    assert telegram_card_urls([message]) == [card["presentation"]["url"]]
    assert len(telegram_card_urls([message, message])) == 2

    def keyboard(*buttons):
        return {"reply_markup": {"inline_keyboard": [buttons]}}

    assert len(telegram_card_urls([keyboard(embedded), keyboard(browser)])) == 2
    assert len(telegram_card_urls([keyboard(browser, browser)])) == 2
    assert len(telegram_card_urls([keyboard(embedded, embedded)])) == 2
    assert len(telegram_card_urls([keyboard(embedded, {**browser, "url": browser["url"] + "/wrong"})])) == 2
    assert len(telegram_card_urls([keyboard({**embedded, **browser})])) == 2


def test_missing_original_blocks_and_does_not_replay(tmp_path):
    fixture = SkillHostAcceptance(tmp_path)
    sent = []

    def no_card(case):
        sent.append(case["id"])
        return "未收到", False, {}

    try:
        with scenario(fixture.service, ALICE, expanded=True) as observer:
            for key in ("find-original", "continue-original"):
                result = run_question(observer, CASES[key], no_card, None, None, lambda: 0)
                assert result["blocked"] == "original_card_unverified"
            assert sent == ["fill"]
    finally:
        fixture.close()


def probe_args(path):
    return SimpleNamespace(host="openclaw", channel="workspace", output=path, suite="expanded",
                           questions=matrix.EXPANDED, cases=["literal-only"], model="fixture/model-a")


def test_matrix_rejects_cross_run_reuse_and_requires_review(tmp_path, monkeypatch):
    args = probe_args(tmp_path)
    question = CASES["literal-only"]
    assert matrix.pending_cases(args) == [question]
    fixture = SkillHostAcceptance(tmp_path / "fixture")
    try:
        with scenario(fixture.service, ALICE, expanded=True) as observer:
            result = run_question(observer, question, lambda _: ("联调已完成，测试还没补。", False, {}),
                                  None, None, lambda: 0)
        store(args, question, result)
    finally:
        fixture.close()
    assert matrix.pending_cases(args) == []
    summary = matrix.summarize(tmp_path, matrix.EXPANDED, "expanded")
    assert summary["counts"] == {"not_run": 179, "pending_review": 1}
    passed = matrix.summarize(tmp_path, matrix.EXPANDED, "expanded", {matrix.digest(result): "pass"})
    assert passed["counts"] == {"not_run": 179, "passed": 1}
    assert passed["lanes"][0]["measured"] == 1 and passed["lanes"][1]["p95Seconds"] is None
    receipt = matrix.receipt_path(tmp_path, args.host, args.channel, question)
    modified = json.loads(receipt.read_text())
    modified["checks"]["noEffects"] = False
    matrix.private_json(receipt, modified)
    bad = matrix.summarize(tmp_path, matrix.EXPANDED, "expanded", {matrix.digest(modified): "pass"})
    assert bad["counts"] == {"not_run": 179, "failed": 1}
    args.model = "fixture/model-b"
    with pytest.raises(ValueError, match="fresh output"):
        matrix.pending_cases(args)
    args.model = "fixture/model-a"
    args.questions = [{**row, "prompt": "changed"} for row in matrix.EXPANDED]
    with pytest.raises(ValueError, match="fresh output"):
        matrix.pending_cases(args)
    monkeypatch.setattr(matrix, "source_signature", lambda: {"commit": "a" * 40})
    assert matrix.summarize(tmp_path, matrix.EXPANDED, "expanded")["counts"] == {"not_run": 179, "invalid": 1}


def test_private_production_ledger_is_append_only_and_linked_to_verified_fill(tmp_path):
    from tests.support import skill_three_host_production as prod

    params = {"username": "synthetic-owner", "member_id": "17", "fill_date": "2026-11-23"}
    sheet = matrix.production_questions(params)
    hosts = {host: {"version": "1.2.3", "model": "fixture/test"} for host in matrix.HOSTS}
    ledger = tmp_path / "production.sqlite"
    prod.freeze(ledger, sheet, "a" * 40, hosts)
    empty = prod.report(ledger)
    assert empty["counts"] == {"not_run": 180}
    assert not any(item in json.dumps(empty, ensure_ascii=False) for item in ("synthetic-owner", "泰华日志库"))
    blank = {(r["host"], r["channel"], r["case"]): r for r in empty["rows"]}

    def observed(name, channel="telegram"):
        row = dict(blank["pi", channel, name])
        del row["status"]
        row.update(evidenceSha256=matrix.digest([channel, name]), elapsedSeconds=1.5,
                   taskSha256="1" * 64, interactionSha256="2" * 64,
                   checks=dict.fromkeys(prod.CHECKS, True), counts=dict.fromkeys(prod.COUNTERS, 0))
        row["counts"]["fieldsCreated"] = int(name == "fill")
        return row

    fill = observed("fill")
    retry = observed("repeat-fill")
    with pytest.raises(ValueError, match="original fill"):
        prod.record(ledger, retry)
    with pytest.raises(ValueError, match="frozen"):
        prod.record(ledger, {**fill, "host": "nanobot"})
    with pytest.raises(ValueError, match="frozen"):
        prod.record(ledger, {**fill, "promptSha256": "b" * 64})
    assert prod.record(ledger, fill) == "passed"
    with pytest.raises(ValueError, match="already recorded"):
        prod.record(ledger, fill)
    with pytest.raises(ValueError, match="already recorded"):
        prod.record(ledger, {**retry, "evidenceSha256": fill["evidenceSha256"]})
    with pytest.raises(ValueError, match="original task"):
        prod.record(ledger, {**retry, "interactionSha256": "0" * 64})
    with pytest.raises(ValueError, match="original fill"):
        prod.record(ledger, observed("find-original", channel="workspace"))
    assert prod.record(ledger, retry) == "passed"
    unauthorized = observed("scope-day")
    unauthorized["counts"]["authorizations"] = 1
    assert prod.record(ledger, unauthorized) == "failed"
    partial = observed("weekly")
    partial["checks"]["scope"] = None
    assert prod.record(ledger, partial) == "unverified"
    blocked = dict(blank["pi", "workspace", "find-original"])
    del blocked["status"]
    blocked.update(blocked="original_unverified", evidenceSha256="f" * 64)
    assert prod.record(ledger, blocked) == "blocked"
    with pytest.raises(ValueError, match="another campaign"):
        prod.freeze(ledger, sheet, "b" * 40, hosts)
    report = prod.report(ledger)
    assert report["counts"] == {"not_run": 175, "passed": 2, "failed": 1, "unverified": 1, "blocked": 1}
    assert len(report["lanes"]) == 6 and len(report["comparison"]) == 30
    assert all(len(c["outcomes"]) == 6 for c in report["comparison"])


def test_zero_matches_supports_both_renderers_without_matching_tens():
    from tests.support.skill_three_host_scenarios import no_matching_pending
    assert no_matching_pending("匹配的请假单为 <b>0 项</b>。")
    assert no_matching_pending("匹配标题共 **0 条**。")
    assert not no_matching_pending("匹配标题共 **10 项**。")
    scope = "核对范围：当前全部 OA 待办"
    assert no_matching_pending("匹配数量：0。  \n" + scope)
    assert no_matching_pending("匹配数量：<b>0</b>  \n" + scope)
    for number in ("10", "0.1", "00", "0/3", "0 或更多"):
        assert not no_matching_pending(f"匹配数量：{number}。\n{scope}")
    assert not no_matching_pending("匹配数量：0。")
    assert not no_matching_pending("其他数量：0。\n" + scope)


def test_recovery_and_evidence_must_not_quote_unrelated_items():
    from tests.support.skill_three_host_scenarios import no_matching_pending, scoped_log_result, PENDING
    assert not no_matching_pending("未找到匹配项，唯一待办标题为" + PENDING)
    assert not scoped_log_result("issue-tracking", "无法读取暮云接口的进展。")
    assert not scoped_log_result("similar-cases", "没有权限查阅暮云接口的可比案例。")
    assert not scoped_log_result("issue-tracking", "联调完成。已排除无关的蓝湾事项")
    assert not scoped_log_result("similar-cases", "另一事项的资料已归档")
    assert not scoped_log_result("issue-tracking", "实施与联调已推进完成")
    assert scoped_log_result("issue-tracking", "已完成联调。未见回归的记录。")
    assert scoped_log_result("log-review", "蓝湾资料已归档。")


def test_change_only_the_six_verified_card_dates():
    params = dict(username="test", member_id="17", fill_date="2026-11-23")
    before = matrix.production_questions(params)["questions"]
    after = matrix.production_questions({**params, "work_log_date": "2026-11-26"})["questions"]
    changed = {a["id"] for a, b in zip(before, after) if a != b}
    assert changed == {"preview", "fill", "repeat-fill", "find-original", "timeout-status", "continue-original"}
    for a, b in zip(before, after):
        if a != b:
            assert {**a, "prompt": a["prompt"].replace("11 月 23 日", "11 月 26 日")} == b


def test_continuous_run_requires_original_and_never_resumes_mid_conversation(tmp_path):
    args = probe_args(tmp_path)
    args.continuous = True
    args.questions = matrix.continuous_questions(args.questions)
    assert len(args.questions) == 30
    assert "人员编号 17" in args.questions[1]["prompt"]
    assert "人员编号" not in matrix.EXPANDED[1]["prompt"]
    args.cases = ["repeat-fill"]
    with pytest.raises(ValueError, match="original fill"):
        matrix.pending_cases(args)
    args.cases = ["repeat-fill", "fill"]
    first, second = matrix.pending_cases(args)
    assert args.identity["order"] == [first["id"], second["id"]] == ["fill", "repeat-fill"]
    store(args, first, {"case": "fill", "checks": {"finished": False}})
    with pytest.raises(ValueError, match="fresh"):
        matrix.pending_cases(args)
    matrix.private_json(tmp_path / "pi-workspace-manifest.json", {})
    with pytest.raises(ValueError, match="combine"):
        matrix.summarize(tmp_path, args.questions, args.suite)


def test_continuous_scenario_has_one_assignment_for_the_whole_conversation(tmp_path):
    fixture = SkillHostAcceptance(tmp_path)
    try:
        with scenario(fixture.service, ALICE, expanded=True, continuous=True) as observer:
            revisions = []
            for question in matrix.continuous_questions(matrix.EXPANDED):
                observer.select(question)
                revisions.append(fixture.service.skills.config("user:" + ALICE)["revision"])
            assert len(set(revisions)) == 1
    finally:
        fixture.close()


def test_second_production_round_is_bound_to_the_original_pending_card(tmp_path):
    from tests.support import skill_three_host_production as prod

    sheet = matrix.production_questions({"username": "fixture", "member_id": "17", "fill_date": "2026-11-26"})
    hosts = {h: {"version": "1.0.0", "model": "fixture/test"} for h in matrix.HOSTS}
    first, other = tmp_path / "first.db", tmp_path / "other.db"
    prod.freeze(first, sheet, "a" * 40, hosts)

    def original(path, channel="workspace"):
        row = next(r for r in prod.report(path)["rows"] if r["case"] == "fill" and r["host"] == "pi"
                   and r["channel"] == channel)
        del row["status"]
        row.update(hostState="waiting_user", evidenceSha256=matrix.digest(path.name), elapsedSeconds=1,
                   checks=dict.fromkeys(prod.CHECKS, True), counts=dict.fromkeys(prod.COUNTERS, 0),
                   taskSha256="1" * 64, interactionSha256="2" * 64)
        return row

    row = original(first)
    assert prod.verdict(row) == "failed"
    row["counts"]["fieldsCreated"] = 1
    assert prod.record(first, row) == "passed"
    with pytest.raises(ValueError, match="frozen"):
        prod.freeze(other, sheet, "b" * 40, hosts, previous=first)
    prod.freeze(other, sheet, "a" * 40, hosts, previous=first)
    repeat = original(other)
    assert row["cellSha256"] != repeat["cellSha256"]
    for invalid in (original(other, "telegram"), {**repeat, "interactionSha256": "3" * 64},
                    {**repeat, "recoverOriginal": False}, {**repeat, "evidenceSha256": row["evidenceSha256"]}):
        with pytest.raises(ValueError):
            prod.record(other, invalid)
    assert prod.verdict({**repeat, "counts": row["counts"]}) == "failed"
    assert prod.record(other, repeat) == "passed"
