"""One selection policy and one controlled read path for shared skill turns."""

import json
from datetime import date, datetime
from hashlib import sha256

import pytest

from agentbridge.core.conversation_skills import resolve, revalidate, shared_catalog
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.database.independent import IndependentDatabase
from tests.support.adapter_versions import ROOT
from tests.support.skill_three_host_scenarios import SOURCE, scenario
from tests.test_workspace import _service

OWNER = "skill-owner"
LOGS = "请总结合成日志库中人员编号 17 在 2026-08-30 的工作日志"
VERSION = json.loads((ROOT / "agentbridge/business_skills/log-review/manifest.json").read_text())["version"]
MODE = dict(skill_id="log-review", profile="review", version=VERSION, source_id=SOURCE)


@pytest.fixture
def lab(tmp_path):
    service = _service(str(tmp_path))
    token = McpIdentityTokenStore(service.db_path).issue(
        user_subject=OWNER, expected_principal_ref=OWNER, ttl_seconds=3600
    )["token_id"]
    version = json.loads((ROOT / "integrations/openclaw-agentbridge/package.json").read_text())["version"]
    host = dict(agentHost="openclaw", hostInstanceId="openclaw-gateway", hostVersion=version)
    profile = json.loads((ROOT / "schemas/agent-host/v1/test-vectors.json").read_text())["profiles"][0]["value"]
    profile.update(
        hostInstanceId=host["hostInstanceId"], implementation={"name": "openclaw", "version": version}
    )
    service.host_contract.negotiate(user_subject=OWNER, token_id=token, profile=profile)
    with scenario(service, OWNER) as lab:
        lab.select({})
        lab.host,lab.token = host,token
        lab.ask = lambda question, choice=None, **extra: resolve(
            service, OWNER, token, host, question, choice, turn_id="turn", today=date(2026, 8, 31), **extra
        )
        yield lab


def test_shared_directory_and_explicit_controls(lab):
    catalog = shared_catalog(lab.service, OWNER)
    assert {i["id"] for i in catalog["items"]} == {"log-review", "issue-tracking", "oa-work-log", lab.weekly}
    assert catalog["source_names"] == {SOURCE: "合成日志库"}
    reply = lab.ask("查看可用助手")["reply"]
    assert lab.weekly in reply and "log-review" in reply and "oa-work-log" in reply
    assert lab.ask("普通会话") == {}
    assert lab.ask("本轮不使用任何助手，请求：" + LOGS, preference=MODE) == {}
    assert lab.ask(LOGS, {"disabled": True}) == {}
    for text in ("改得简短一点", "看一下具体内容"):
        assert lab.ask(text, {"disabled": True}) == {}
    assert "取消本轮禁用" in lab.ask("帮我拟一个审批意见", {"disabled": True})["reply"]
    assert lab.ask("请用周报整理助手写周报", MODE)["reply"]
    assert lab.ask("只使用技能 ID：oa-work-log，模式：fill，提交工作日志")["reply"]
    assert not lab.queries and not lab.service.skills.load_history(OWNER)


def test_approved_skill_resources_and_assignment(lab):
    first = lab.ask("请写周报，逐句核对原文：联调完成。")
    assert first["skill"]["id"] == lab.weekly and not first["clearHistory"]
    assert "逐句核对格式" in first["instructions"]
    assert lab.optional[0]["binding_id"] == first["proof"]["binding_id"]
    assert [r["path"] for r in first["skill"]["resources"]] == ["SKILL.md", "references/weekly-check.md"]
    assert first["proof"]["instructions_sha256"] == sha256(first["instructions"].encode()).hexdigest()
    assert first["proof"]["binding_id"] not in first["instructions"]
    choice = {"skill_id": lab.weekly, "version": first["skill"]["version"]}
    ordinary = lab.ask("整理一下，联调完成", preference=choice)
    assert "逐句核对格式" not in ordinary["instructions"]
    assert ordinary["proof"]["binding_id"] != first["proof"]["binding_id"]
    lab.select({"unassigned": True})
    assert lab.ask("写周报", choice)["reply"]
    with lab.service.skills._connect() as db:
        assert not revalidate(lab.service, OWNER, first["proof"], db=db)


def test_automatic_explicit_web_and_telegram_are_identical(lab, monkeypatch):
    # Freeze the observation clock so the complete instructions, including
    # the L07 read interval, can still be compared byte-for-byte.
    from agentbridge.core import conversation_skill_logs

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 8, 31, 3, tzinfo=tz)

    monkeypatch.setattr(conversation_skill_logs, "datetime", Clock)
    results = [
        lab.ask(LOGS),
        lab.ask("请总结昨天的工作日志，人员编号 17", MODE),
        lab.ask(f"只使用技能 ID：log-review@{VERSION}，模式：review，来源：synthetic_logs，请求：" + LOGS),
    ]
    for result in results:
        assert "skill" in result and result["skill"]["id"] == "log-review"
        assert result["skill"]["source_id"] == SOURCE
        text = result["instructions"]
        assert "## references/evidence.md" in text and "蓝湾资料" in text and "暮云接口" in text
        assert (
            "雨桐" not in text
            and "次日才开始" not in text
            and "蓝湾" not in json.dumps(result["proof"], ensure_ascii=False)
        )
        assert result["clearHistory"]
    assert len({r["instructions"] for r in results}) == 1
    assert len(lab.queries) == 3
    assert all(q["capability"] == "database.logs.query" for q in lab.queries)
    assert all(event["last_read"]["coverage"] == "complete" for event in lab.service.skills.load_history(OWNER))


def test_missing_scope_conflicting_choice_and_denied_inputs_do_not_query(lab):
    for prompt in [
        "总结今天的工作日志",
        "请总结人员编号17的日志",
        "请总结未知库中人员编号17昨天的日志",
        "请总结人员编号17、18昨天的日志",
        "请总结人员编号17昨天和今天的日志",
        "请总结人员编号17今天的日志，不要查数据库",
    ]:
        assert lab.ask(prompt, MODE)["reply"]
    for change in [dict(source_id="other"), dict(version="0.0.1"), dict(profile="fill")]:
        assert lab.ask(LOGS, {**MODE, **change})["reply"]
    active = iter([True, False])
    assert lab.ask(LOGS, MODE, still_active=lambda: next(active))["reply"]
    assert not lab.queries


def test_source_revoke_and_regrant_never_revives_result(lab):
    proof = lab.ask(LOGS)["proof"]
    with lab.service.skills._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        assert revalidate(lab.service, OWNER, proof, db=db)
        assert not revalidate(lab.service, "someone-else", proof, db=db)
    db_grants = IndependentDatabase(lab.service.home).grants
    db_grants.set(OWNER, [], source_id=SOURCE)
    db_grants.set(OWNER, ["database.directory", "database.logs.query"], source_id=SOURCE)
    with lab.service.skills._connect() as db:
        assert not revalidate(lab.service, OWNER, proof, db=db)
    assert len(lab.queries) == 1


def test_tampered_same_version_or_read_scope_are_rejected(lab):
    proof = lab.ask(LOGS)["proof"]
    with lab.service.skills._connect() as db:
        assert not revalidate(lab.service, OWNER, {**proof, "profile": "fill"}, db=db)
        assert not revalidate(lab.service, OWNER, {**proof, "version": "1.0.0"}, db=db)
        assert not revalidate(lab.service, OWNER, {**proof, "source_id": "other"}, db=db)
        db.execute("""UPDATE skill_versions SET payload_json=json_set(payload_json,
                      '$.resources."references/evidence.md"', 'modified')
                      WHERE skill_id='log-review'""")
        assert not revalidate(lab.service, OWNER, proof, db=db)
    assert lab.ask(LOGS, MODE)["reply"]
    assert len(lab.queries) == 1


def test_named_skill_overrides_preference_and_day_uses_admission_clock(lab):
    disabled = {"disabled": True}
    result = lab.ask("请使用日志总结与事项复核，帮我总结人员编号17今天的日志。", preference=disabled)
    assert result["skill"]["id"] == "log-review" and "次日才开始回归" in result["instructions"]
    assert "蓝湾" not in result["instructions"]
    assert lab.queries[0]["arguments"]["end_date_exclusive"] == "2026-09-01"
    prior = lab.ask("请追踪合成日志库人员编号 17 在 2026-08-30 的日志中暮云接口进展。")
    assert prior["skill"]["id"] == "issue-tracking" and prior["clearHistory"]
    assert "次日才开始回归" not in prior["instructions"]
    week = lab.ask("总结合成日志库中人员编号17上周的全部工作日志")
    assert week["skill"]["id"] == "log-review"
    assert lab.queries[-1]["arguments"]["start_date"] == "2026-08-24"
    assert lab.queries[-1]["arguments"]["end_date_exclusive"] == "2026-08-31"
    assert "蓝湾" in week["instructions"] and "次日才开始回归" not in week["instructions"]


def test_ambiguous_or_quoted_log_questions_do_not_execute(lab):
    for qualifier in (
        "翻译这句：",
        "只作示例，",
        "不要读取，",
        "部门全体人员，",
        "另一个日志库中，",
        "另含人员编号 54，",
        "上一天 2025-09-02 至",
        "昨天和",
        "本轮不使用助手，",
    ):
        assert "skill" not in lab.ask(qualifier + LOGS)
    for modifier in ("上周五", "昨天和本周", "本周工作日", "本周和上周", "最近一周"):
        assert lab.ask(f"总结合成日志库中人员编号17{modifier}的全部工作日志", MODE)["reply"]
    assert lab.ask("只使用技能 ID：log-review，不要查询，请求：" + LOGS)["reply"]
    assert not lab.queries


def test_multiple_sources_are_disambiguated_and_scope_cannot_be_overridden(lab):
    from tests.database_fixtures import configured_source

    configured_source(lab.service.home, "unrelated", name="另一个源")
    IndependentDatabase(lab.service.home).grants.set(
        OWNER, ["database.directory", "database.logs.query"], source_id="unrelated"
    )
    config = lab.service.skills.config("user:" + OWNER)
    config["value"]["log-review"]["source_id"] = ""
    lab.service.skills.save(
        "user:" + OWNER,
        config["value"],
        expected_revision=config["revision"],
        actor="test",
        reason="Multiple sources",
    )
    assert lab.ask("请总结昨天人员编号17的工作日志")["reply"]
    assert lab.ask(LOGS, {**MODE, "source_id": "unrelated"})["reply"]
    assert lab.ask(LOGS + "，以及另一个源", MODE)["reply"]
    assert not lab.queries
    assert lab.ask(LOGS)["skill"]["source_id"] == SOURCE


def test_corrupt_or_sensitive_evidence_cannot_reach_model(lab, monkeypatch):
    original = IndependentDatabase.execute

    def corrupt(runtime, *args, **kwargs):
        page = original(runtime, *args, **kwargs)
        page["rows"][0]["user_id"] = 99
        return page

    monkeypatch.setattr(IndependentDatabase, "execute", corrupt)
    assert set(lab.ask(LOGS)) == {"reply"}

    def sensitive(runtime, *args, **kwargs):
        page = original(runtime, *args, **kwargs)
        page["rows"][0]["passages"][0]["text"] = "请访问 /api/private-card/invalid"
        return page

    monkeypatch.setattr(IndependentDatabase, "execute", sensitive)
    response = lab.ask(LOGS)
    assert set(response) == {"reply"} and "private-card" not in response["reply"]


def test_rejected_or_swapped_optional_read_stops(lab, monkeypatch):
    workbench = lab.service.skill_authoring.workbench
    original = workbench.resource

    def swapped(*args, **kwargs):
        return {**original(*args, **kwargs), "binding_id": "unrelated"}

    monkeypatch.setattr(workbench, "resource", swapped)
    assert set(lab.ask("请写周报并逐句核对原文：文档待补。")) == {"reply"}


def test_explicit_source_name_without_magic_control(lab):
    assert lab.ask("请总结今天的工作日志，来源：synthetic_logs，人员编号17")["skill"]["source_id"] == SOURCE
    assert lab.ask("请总结今天的工作日志，来源：unrelated，合成日志库，人员编号17", MODE)["reply"]
    assert len(lab.queries) == 1


def test_revoke_while_database_call_is_inflight(lab, monkeypatch):
    original = IndependentDatabase.execute

    def revoke(runtime, *args, **kwargs):
        page = original(runtime, *args, **kwargs)
        runtime.grants.set(OWNER, [], source_id=SOURCE)
        return page

    monkeypatch.setattr(IndependentDatabase, "execute", revoke)
    assert set(lab.ask(LOGS)) == {"reply"}
    assert len(lab.queries) == 1
    assert lab.ask(LOGS, MODE)["reply"]
    assert len(lab.queries) == 1


def test_continuation_pages_cannot_replay_a_duplicate(lab, monkeypatch):
    execute = IndependentDatabase.execute

    def one_at_a_time(runtime, subject, name, arguments, source_id):
        return execute(runtime, subject, name, {**arguments, "page_size": 1}, source_id)

    monkeypatch.setattr(IndependentDatabase, "execute", one_at_a_time)
    proof = lab.ask(LOGS)
    assert "蓝湾资料" in proof["instructions"] and "暮云接口" in proof["instructions"]
    assert len(lab.queries) == 2
    event=lab.service.skills.load_history(OWNER)[0]
    assert event["last_read"]["coverage"]=="partial"
    assert event["read_summary"]["coverage"]=="complete" and event["read_summary"]["pages"]==2

    def replay(runtime, subject, name, arguments, source_id):
        return one_at_a_time(
            runtime, subject, name, {k: v for k, v in arguments.items() if k != "after"}, source_id
        )

    monkeypatch.setattr(IndependentDatabase, "execute", replay)
    assert set(lab.ask(LOGS)) == {"reply"}
    assert len(lab.queries) == 4
    event=lab.service.skills.load_history(OWNER)[0]
    assert event["read_summary"]["coverage"]=="invalid" and event["read_summary"]["returned"]==1


def test_log_fragments_pin_the_original_revision(lab, monkeypatch):
    from tests.support.skill_three_host_scenarios import RECORDS

    original = IndependentDatabase.execute
    monkeypatch.setitem(RECORDS[1], "content", "开始标记" + "甲" * 7800 + "末尾标记")

    def small_window(runtime, subject, name, arguments, source_id):
        return original(runtime, subject, name, {**arguments, "max_chars": 4000}, source_id)

    monkeypatch.setattr(IndependentDatabase, "execute", small_window)
    response = lab.ask(LOGS)
    assert "skill" in response
    assert response["instructions"].count("开始标记") == response["instructions"].count("末尾标记") == 1
    assert "暮云接口" in response["instructions"]
    assert len(lab.queries) > 2

    def swap(runtime, subject, name, arguments, source_id):
        page = small_window(runtime, subject, name, arguments, source_id)
        if "text_offset" in arguments:
            page["rows"][0]["source_revision_hash"] = "0" * 64
        return page

    monkeypatch.setattr(IndependentDatabase, "execute", swap)
    assert set(lab.ask(LOGS)) == {"reply"}


@pytest.mark.parametrize("fault",["missing","cursor","drift","over_limit"])
def test_round_stops_on_page_failure_or_excessive_fetches(lab,monkeypatch,fault):
    execute=IndependentDatabase.execute
    calls=[]
    if fault == "over_limit":
        # Use genuinely distinct records, including their coverage manifests.
        # Mutating just the row ID would test identity drift on the first page.
        from tests.support import skill_three_host_scenarios as scenarios

        monkeypatch.setattr(scenarios, "RECORDS", [
            dict(scenarios.RECORDS[0], log_id=100-i) for i in range(20)
        ])
    def changed(runtime,subject,name,args,source_id):
        page=execute(runtime,subject,name,{**args,"page_size":1},source_id)
        calls.append(1)
        if fault!="over_limit" and "after" in args:
            if fault=="missing":
                page.update(rows=[],returned=0)
            elif fault=="cursor":
                page.update(has_more=True,truncated=True,next_cursor=args["after"])
            else:
                page["total_matching"]+=1
        return page
    monkeypatch.setattr(IndependentDatabase,"execute",changed)
    assert "未能核实" in lab.ask(LOGS)["reply"]
    summary=lab.service.skills.load_history(OWNER)[0]["read_summary"]
    assert summary["calls"]==len(calls)==(16 if fault=="over_limit" else 2)
    assert summary["coverage"]==("partial" if fault=="over_limit" else "invalid")
