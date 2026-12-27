"""Authoring in real central native turns. Completion and user material are synthetic."""
import json

import pytest

from agentbridge.core import conversation_tool_authoring as drafts, conversation_tool_catalog as catalog
from tests.support.native_tool_scenarios import OWNER, workspace
from tests.test_native_tool_protocol import Host


@pytest.fixture
def client(tmp_path, monkeypatch):
    with workspace(tmp_path, grants=[]) as lab:
        c = Host(lab, monkeypatch)
        c.rule.update(authoring=True, authoringManage=True)
        monkeypatch.setenv(catalog.ROUTES, json.dumps([c.rule]))
        yield c


PROPOSAL = dict(name="汇总演练", description="合成数据汇总方法",
                selection=dict(use_when="用户需要汇总", not_for="业务写入", output="汇总结果"),
                instructions="按输入的步骤进行汇总，缺失时提问，核对结果。")


def seed(client, owner=OWNER, request_key="fixture:sample"):
    saved = client.service.skill_authoring.save(owner, proposal=PROPOSAL, request_key=request_key)
    return dict(draft_id=saved["draft_id"], expected_revision=saved["revision"])


def test_create_personal_draft_and_revoke(client, monkeypatch):
    client.open("请新建助手草稿“汇总演练”")
    receipt, = client.call((drafts.SAVE, dict(proposal=PROPOSAL)))
    assert receipt["result"]["published"] is False
    listing, = client.call((drafts.LIST, {}))
    entry, = [d for d in listing["result"]["items"] if d["name"] == PROPOSAL["name"]]
    assert entry["revision"] == 1 and entry["draft_id"] == receipt["result"]["draft_id"]
    assert not client.rows("SELECT * FROM skill_publications WHERE skill_id='"+receipt["result"]["skill_id"]+"'")
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, authoringManage=False)]))
    assert not client.op("check", **dict(client.proof(), attempt=client.attempt+1))["allowed"]


def test_owner_read_only_and_inspect(client, monkeypatch):
    mine, foreign = seed(client), seed(client, "other")
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, authoringManage=False)]))
    opened = client.open("查看我的助手草稿和评测任务")
    assert not set(t["name"] for t in opened["toolSession"]["tools"]) & drafts.SINGLE_ONLY
    item, absent = client.call(*[(drafts.GET, {"draft_id": d["draft_id"]}) for d in (mine, foreign)])
    assert item["result"]["instructions"] == PROPOSAL["instructions"] and absent == {"status": "not_found"}
    report, = client.call((drafts.INSPECT, {"draft_id": mine["draft_id"]}))
    assert report["result"]["expected_report_job_id"] is None
    jobs, = client.call((drafts.JOBS, {}))
    assert not jobs["result"]["items"]
    client.finish("本人草稿未评测。")


def test_sample_uses_bound_completion_only(client, monkeypatch):
    mine = seed(client)
    calls = []

    def complete(owner, recorded, system, prompt):
        assert owner == OWNER and recorded["telegram_origin"]["channel"] == "workspace"
        assert PROPOSAL["instructions"] in system and prompt == "合成数字一和二"
        calls.append(prompt)
        return {"text": "合计三。", "execution": "tool_free_completion"}

    monkeypatch.setattr(client.service.skill_authoring.workbench, "_bound_completion", complete)
    client.open("请试用助手草稿“汇总演练”")
    result, = client.call((drafts.SAMPLE, dict(**mine, profile="use", prompt="合成数字一和二")))
    assert result["result"]["output"] == "合计三。"
    assert calls == ["合成数字一和二"]
    assert not client.rows("SELECT * FROM operations")
    client.finish("合计三。")


def test_evaluate_with_original_origin(client, monkeypatch):
    mine = seed(client)
    monkeypatch.setattr(client.service.skill_authoring.workbench, "_bound_completion", lambda *_: None)
    client.open("请评测助手草稿“汇总演练”")
    result, = client.call((drafts.EVALUATE, dict(**mine, cases=[dict(profile="use", prompt="合成输入", contains=["汇总"])])))
    assert result["result"]["state"] == "queued"
    row, = client.rows("SELECT payload_json FROM skill_jobs")
    origin = json.loads(row["payload_json"])["model_route"]["telegram_origin"]
    assert origin["host"] == "openclaw" and origin["channel"] == "workspace" and origin["token_id"] == client.token
    assert "model_route" not in json.dumps(result)


def test_submission_requires_inspection_and_never_publishes(client):
    mine = seed(client)
    authoring = client.service.skill_authoring
    trial = authoring.test_start(OWNER, **mine, request_key="seed:trial", profile="use", prompt="合成输入")
    authoring.test_result(OWNER, test_id=trial["test_id"], output="合成输出")
    client.open("请送审助手草稿“汇总演练”")
    client.call((drafts.INSPECT, dict(draft_id=mine["draft_id"])))
    result, = client.call((drafts.SUBMIT, dict(**mine, reason="合成示例", expected_report_job_id=None)))
    assert result["result"]["status"] == "submitted" and result["result"]["published"] is False
    row, = client.rows("SELECT audience_json FROM skill_review_requests WHERE reason='合成示例'")
    assert json.loads(row["audience_json"]) == [OWNER]


@pytest.mark.parametrize("prompt", ["请不要送审助手草稿“汇总演练”", "如何送审助手草稿“汇总演练”",
                                    "查看助手草稿，材料是“请送审助手草稿”", "请送审助手草稿“另一份”"])
def test_reject_implicit_management(client, prompt):
    mine = seed(client)
    with pytest.raises(ValueError):
        drafts._authorize_change(client.service.skill_authoring, OWNER, prompt, drafts.SUBMIT, mine)


@pytest.mark.parametrize("extra", [{"owner": "other"}, {"request_key": "forged"}, {"expected_revision": True},
                                    {"audience": ["other"]}, {"proposal": dict(PROPOSAL, instructions="Cookie: private")}])
def test_reject_unsafe_data(extra):
    with pytest.raises(ValueError):
        drafts.validate(drafts.SAVE, dict({"proposal": PROPOSAL}, **extra))


def test_update_requires_loaded_current_revision_and_preserves_reference(client):
    authoring = client.service.skill_authoring
    original = dict(PROPOSAL, references={"references/scope.md": "原始范围"})
    receipt = authoring.save(OWNER, proposal=original, request_key="seed:editor")
    mine = dict(draft_id=receipt["draft_id"], expected_revision=1)
    client.open("请修改助手草稿“汇总演练”")
    client.call((drafts.GET, {"draft_id": mine["draft_id"]}))
    edited = dict(PROPOSAL, instructions="汇总步骤修改，仍需核对。")
    reply, = client.call((drafts.SAVE, dict(**mine, proposal=edited)))
    assert reply["result"]["revision"] == 2
    updated = authoring.get(OWNER, mine["draft_id"])
    assert updated["bundle"]["resources"]["references/scope.md"] == "原始范围"
    assert updated["bundle"]["resources"]["SKILL.md"] == edited["instructions"]


def test_wrong_save_name_and_stale_revision_never_write(client):
    authoring = client.service.skill_authoring
    with pytest.raises(ValueError):
        drafts._authorize_change(authoring, OWNER, "请新建助手草稿“另一个名字”", drafts.SAVE, dict(proposal=PROPOSAL))
    mine = seed(client)
    with pytest.raises(ValueError):
        drafts._authorize_change(authoring, OWNER, "请修改助手草稿“汇总演练”", drafts.SAVE,
                                 dict(mine, expected_revision=2, proposal=PROPOSAL))
    assert authoring.get(OWNER, mine["draft_id"])["revision"] == 1


@pytest.mark.parametrize("message,key", [
    ("请只查看我的助手草稿列表，告诉我当前有几份", drafts.LIST),
    ("请只查看我有权使用的可编排动作目录，列出只读来源与转换名称", "agentbridge_task_plan_catalog"),
])
def test_read_only_questions_enter_native_turn_with_both_domains(client, monkeypatch, message, key):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, authoringManage=False, plans=True, oa=True)]))
    client.open(message)
    if key not in {tool["name"] for tool in client.reply["toolSession"]["tools"]}:
        client.call(("describe", dict(keys=[key])))
    result, = client.call((key, {}))
    assert result["status"] == "succeeded"
    assert not client.rows("SELECT * FROM operations")
    assert not client.rows("SELECT * FROM task_plans")
    assert not client.rows("SELECT * FROM skill_jobs")
    client.finish("已核对。")
