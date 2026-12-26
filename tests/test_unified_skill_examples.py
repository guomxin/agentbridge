"""Exercise the shipped examples through the same picker and natural-language selection policy."""
import json
import re

import pytest

from agentbridge.core import skill_selection
from agentbridge.core.conversation_skills import shared_catalog
from tests import test_conversation_proposals as cases
from tests import test_conversation_skills as reading

oa_lab = cases.oa_lab
lab = reading.lab


@pytest.mark.parametrize("sid", ["issue-tracking", "log-review", "similar-cases"])
def test_picker_example_can_load_assigned_skill(lab, sid):
    store = lab.service.skills
    previous = store.config("user:" + reading.OWNER)
    extra = {"similar-cases": {"profiles": ["search"], "source_id": reading.SOURCE}}
    store.save("user:" + reading.OWNER, {**previous["value"], **extra},
               expected_revision=previous["revision"], actor="fixture", reason="问法回归")
    catalog = shared_catalog(lab.service, reading.OWNER)
    item = next(i for i in catalog["items"] if i["id"] == sid)
    picker = (cases.ROOT / "agentbridge/workspace/static/workspace_skill_choice.mjs").read_text()
    block = picker.split("const sharedExamples")[1].split("]);")[0]
    examples = dict(re.findall(r'\["([a-z-]+)", "([^"]+)"\]', block))
    prompt = examples[sid].replace("____", "17")
    result = lab.ask(prompt, {"skill_id": sid, "version": item["version"],
                              "profile": next(iter(item["profiles"]))})
    assert (result.get("skill") or {}).get("id") == sid, "目录示例填入有效人员编号后仍不能加载技能"
    guide, data = result["instructions"].rsplit("\n", 1)
    evidence = json.loads(data)
    assert len(lab.queries) == 1
    assert f"共读取 {evidence['count']} 条日志" in guide
    assert "## references/evidence.md" in guide and "逐篇" in guide
    assert not any(word in guide for word in ("input_schema", "next_cursor", "content_analyze", "首轮候选 A"))
    if sid == "similar-cases":
        assert "本轮未另行补查" in guide and "归并" in guide


@pytest.mark.parametrize("selector", ["使用 OA 待办办理", "只使用「OA 待办办理」", "使用 ＯＡ 待办办理", "使用 oa-pending", "id", "picker"])
def test_named_selector_matches_id(oa_lab, selector):
    version = oa_lab.service.skills.current("oa-pending")["manifest"]["version"]
    prefix = f"只使用技能 ID：oa-pending@{version}" if selector == "id" else selector
    if selector == "picker":
        _, opened = oa_lab.open_turn("查询我的 OA 待办", choice={"skill_id": "oa-pending", "version": version})
    else:
        _, opened = oa_lab.open_turn(prefix + "，查询我的 OA 待办")
    answer = opened.get("directReply", "")
    assert "样本一" in answer and "样本二" in answer, "使用完整名称和使用 ID 应解析出同一条查询"
    assert not oa_lab.oa.writes


@pytest.mark.parametrize("extra", ["不要读取，", "另一个日志库中，", "本轮不使用助手，", "请使用周报整理助手，"])
def test_named_selection_keeps_conflicts_and_restrictions(lab, extra):
    result = lab.ask("使用日志总结与事项复核，" + extra + reading.LOGS)
    assert result.get("reply") and not lab.queries


@pytest.mark.parametrize("profile", ["single", "batch"])
def test_pending_profile_pin_cannot_turn_the_directory_example_into_a_write(oa_lab, profile):
    version = oa_lab.service.skills.current("oa-pending")["manifest"]["version"]
    pin = {"skill_id": "oa-pending", "version": version, "profile": profile}
    for _ in range(2):
        req, opened = oa_lab.open_turn("查询我的 OA 待办", choice=pin)
        answer = opened["directReply"]
        assert "样本一" in answer and "样本二" in answer and "办理第 X 项" in answer
        assert not re.search(r"办理第\s*\d", answer)
        assert oa_lab.op(req, "finish", turnId=opened["turnId"], snapshotId=opened["snapshotId"],
                         answer=answer)["allowed"]
    with oa_lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_pending WHERE profile!='query'").fetchone()
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
    assert not oa_lab.oa.writes and not oa_lab.service.skills.load_history(cases.OA_OWNER)


def test_disabled_directory_entry_and_duplicate_names_never_trigger_implicit_reselection(lab):
    catalog = shared_catalog(lab.service, reading.OWNER)
    log = next(item for item in catalog["items"] if item["id"] == "log-review")
    prompt = "使用" + log["name"] + ",请总结"
    duplicate = {**log, "id": "other"}
    assert skill_selection.named_selector(prompt, {"items": [log, duplicate]})["reason"] == "skill_ambiguous"
    assert skill_selection.named_selector(prompt, {"items": [{**log, "assigned": False}]}) is None
    assert skill_selection.named_selector("使用" + log["name"] + "扩展版,请总结", catalog)["status"] == "stop"
    reply = lab.ask("使用技能 ID：not-assigned，" + reading.LOGS)["reply"]
    assert "查看可用助手" in reply and "退出共享" not in reply and not lab.queries


@pytest.mark.parametrize("prefix", ["使用 OA 待办办理，", "只使用技能 ID：oa-pending，", "使用「OA 待办办理」，"])
def test_named_pending_selection_uses_original_ordinal_without_authorizing(oa_lab, prefix):
    req, opened = oa_lab.open_turn("查询我的 OA 待办")
    assert oa_lab.op(req, "finish", turnId=opened["turnId"], snapshotId=opened["snapshotId"],
                     answer=opened["directReply"])["allowed"]
    _, result = oa_lab.open_turn(prefix + "办理第 1 条待办。")
    assert "原清单第 1 项" in result["directReply"] and "尚未提交" in result["directReply"]
    assert not oa_lab.oa.writes
    with oa_lab.service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM write_authorizations").fetchone()[0] == 0


@pytest.mark.parametrize("prefix", ["使用 OA 待办办理增强版，", "使用 OA 待办办理，模式：batch，",
                                     "使用 OA 待办办理，使用技能 ID：oa-work-log，",
                                     "使用 OA 待办办理，禁用助手，"])
def test_unverified_or_conflicting_selector_never_loads_or_proposes(oa_lab, prefix):
    _, opened = oa_lab.open_turn(prefix + "查询我的 OA 待办")
    assert opened.get("directReply") and "样本一" not in opened["directReply"] and not opened.get("proposals")
    assert not oa_lab.service.skills.load_history(cases.OA_OWNER)
    assert not oa_lab.oa.writes
