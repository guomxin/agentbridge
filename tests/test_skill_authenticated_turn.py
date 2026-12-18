"""Exercise current-turn routing against a real catalog and revoked assignments."""
from copy import deepcopy
import pytest

from agentbridge.core.business_skills import skill_catalog
from agentbridge.core.skill_selection import exclusive_selection, runtime_selection
from tests.support.skill_host_acceptance import ALICE, SkillHostAcceptance
from tests.support.skill_three_host_matrix import production_questions
from tests.support.skill_three_host_scenarios import SOURCE, scenario


@pytest.fixture
def configured(tmp_path):
    fixture = SkillHostAcceptance(tmp_path)
    try:
        with scenario(fixture.service, ALICE, weekly=fixture.skills["weekly"], expanded=True) as observer:
            sheet = production_questions(dict(username="fixture_person", member_id="27", fill_date="2026-09-10"))
            observer.start(sheet["questions"][0])
            methods = {}
            catalog = skill_catalog(fixture.service, ALICE, source_names=True, methods=methods)
            catalog["source_names"][SOURCE] = "泰华日志库"
            yield catalog, methods, {row["id"]: row for row in sheet["questions"]}
    finally:
        fixture.close()


def route(data, query):
    catalog, methods, _ = data
    return runtime_selection(catalog, query, exclusive_selection(query, catalog), methods=methods)


def test_turn_does_not_reuse_a_previous_load(configured):
    catalog, _, sheet = configured
    before = deepcopy(catalog)
    for name, row in sheet.items():
        if name == "unassigned":
            continue  # Fixture keeps the other weekly assignment for this sequence.
        result = route(configured, row["prompt"])
        scope = result.get("log_request")
        if row["output"] in {"raw-log", "raw-topic", "logs"}:
            assert scope == dict(source_id=SOURCE, owner_id="27", start_date="2026-09-03", end_date_exclusive="2026-09-04")
        else:
            assert not scope
        if row["output"] in {"logs", "weekly", "pending-check"}:
            pin = result["preload"]
            assert pin["profile"] == row["profile"]
            match = next(i for i in catalog["items"] if i["id"] == pin["skill_id"])
            assert match["version"] == pin["expected_version"]
            assert "周报" in match["name"] if row["output"] == "weekly" else match["id"] == row["expected_skill"]
            if row["output"] == "pending-check":
                assert pin == result["pending_check"]
        else:
            assert "preload" not in result
        assert result.get("optional_resource") == row.get("resource")
    assert catalog == before
    assert route(configured, sheet["no-permission"]["prompt"])["permission_check"] == {"source_id":"skill_read_restricted"}


@pytest.mark.parametrize("modifier", [
    "翻译这句：", "只作示例，", "不要读取，", "部门全体人员，", "另一个日志库中，",
    "另含人员编号 54，", "上一天 2025-09-02 至", "昨天和", "本轮不使用助手，",
])
def test_ambiguous_or_quoted_material_never_builds_an_automatic_query(configured, modifier):
    text = modifier + configured[2]["summary"]["prompt"]
    assert "log_request" not in route(configured, text)


def test_no_silent_source_substitution(configured):
    catalog, _, sheet = configured
    text = sheet["summary"]["prompt"]
    item = next(i for i in catalog["items"] if i["id"] == "log-review")
    state = item["profiles"]["review"]
    state["read_paths"][SOURCE] = ["database.logs.content_analyze"]
    assert "log_request" not in route(configured, text)
    state["available"] = False
    assert "preload" not in route(configured, text)
    assert "preload" not in route(configured, sheet["exact-id"]["prompt"])
    state["available"] = True
    item["settings"]["source_id"] = "other"
    assert "preload" not in route(configured, text)
    item["settings"]["source_id"] = SOURCE
    catalog["source_names"]["other"] = "泰华日志库"
    assert "preload" not in route(configured, text)


def test_no_assumed_weekly_or_write_authority(configured):
    catalog, methods, sheet = configured
    weekly = next(i for i in catalog["items"] if "周报" in i["name"])
    methods[weekly["id"], "use"]["text_only"] = False
    assert "preload" not in route(configured, sheet["optional"]["prompt"])
    methods[weekly["id"], "use"]["text_only"] = True
    catalog["items"].append(dict(weekly, id="alternatively"))
    methods["alternatively","use"] = methods[weekly["id"],"use"]
    assert "preload" not in route(configured, sheet["weekly"]["prompt"])
    assert "preload" not in route(configured, "只用技能 ID oa-work-log，帮我填报。")
    assert "preload" not in route(configured, "只回复标题：写周报。")


def test_each_turn_can_supply_the_required_source_without_changing_assignments(tmp_path):
    fixture = SkillHostAcceptance(tmp_path)
    try:
        with scenario(fixture.service, ALICE, expanded=True, continuous=True) as observer:
            sheet = production_questions(dict(username="synthetic", member_id="17", fill_date="2026-11-26"))
            observer.start(sheet["questions"][0])
            methods = {}
            catalog = skill_catalog(fixture.service, ALICE, source_names=True, methods=methods)
            data = (catalog, methods, None)
            item = next(i for i in catalog["items"] if i["id"] == "log-review")
            state = item["profiles"]["review"]
            assert state["needs_source"] and not state["available"]
            for row in sheet["questions"]:
                if row["output"] not in {"raw-log", "raw-topic", "logs"}:
                    continue
                text = row["prompt"].replace("泰华日志库", "合成日志库")
                result = route(data, text)
                assert result["log_request"]["source_id"] == SOURCE
                assert ("preload" in result) == (row["output"] == "logs")
            text = "总结合成日志库中人员编号 17 在 2026 年 9 月 3 日的工作日志"
            for query in (text.replace("合成", "未配置"), text.replace("人员编号 17", "本人")):
                assert "log_request" not in route(data, query)
                assert "preload" not in route(data, query)
            state["missing"] = ["revoked"]
            assert "preload" not in route(data, text)
            assert "log_request" not in route(data, text)
    finally:
        fixture.close()


def test_whole_week_is_resolved_only_for_an_explicit_source_and_owner(configured, monkeypatch):
    from datetime import datetime
    from agentbridge.core import skill_selection
    class Clock:
        @staticmethod
        def now(tz):
            return datetime.fromisoformat("2026-12-31T16:01:00Z").astimezone(tz)
    monkeypatch.setattr(skill_selection, "datetime", Clock)
    question = "总结泰华日志库中人员编号27本周的全部工作日志"
    current = route(configured, question)
    assert "本周为2026-12-28至2027-01-01" in current["calendar"]
    assert current["log_request"] == dict(source_id=SOURCE, owner_id="27", start_date="2026-12-28",
                                          end_date_exclusive="2027-01-02")
    previous = route(configured, question.replace("本周", "上周"))["log_request"]
    assert (previous["start_date"], previous["end_date_exclusive"]) == ("2026-12-21", "2026-12-28")
    for patch in ("上周五", "昨天和本周", "本周工作日", "本周和上周", "最近一周"):
        assert "log_request" not in route(configured, question.replace("本周", patch))
    assert "log_request" not in route(configured, question + "，只看标题带甲的")
    assert "log_request" not in route(configured, question.replace("人员编号27", ""))
