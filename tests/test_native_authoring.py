"""Authoring in real central native turns. Completion and user material are synthetic."""
import json

import pytest

from tests.support.native_actions import confirm, decide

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
    receipt = confirm(client, (drafts.SAVE, dict(proposal=PROPOSAL)))
    assert receipt["result"]["published"] is False
    client.open("查看助手草稿")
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


@pytest.mark.parametrize("suffix", ["", "第 1 修订", "修订号 1", "第一版", "第1版"])
def test_sample_uses_bound_completion_only(client, monkeypatch, suffix):
    mine = seed(client)
    calls = []

    def complete(owner, recorded, system, prompt):
        assert owner == OWNER and recorded["telegram_origin"]["channel"] == "workspace"
        assert PROPOSAL["instructions"] in system and prompt == "合成数字一和二"
        calls.append(prompt)
        return {"text": "合计三。", "execution": "tool_free_completion"}

    monkeypatch.setattr(client.service.skill_authoring.workbench, "_bound_completion", complete)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    client.open("请试用助手草稿“汇总演练”" + suffix)
    if suffix:
        session = client.reply["toolSession"]
        assert not session["history"]
        assert {drafts.LIST, drafts.GET, drafts.SAMPLE, drafts.EVALUATE} <= {t["name"] for t in session["tools"]}
    result = confirm(client, (drafts.SAMPLE, dict(**mine, profile="use", prompt="合成数字一和二")))
    assert result["result"]["output"] == "合计三。"
    assert calls == ["合成数字一和二"]
    assert not client.rows("SELECT * FROM operations")


@pytest.mark.parametrize("prompt", ["请试用助手草稿“汇总演练”第一版并送审", "不要试用助手草稿“汇总演练”第一版",
                                   "请修改文稿第一版", "查看材料“请试用助手草稿「汇总演练」第一版”"])
def test_compound_or_embedded_trial_cannot_authorize_itself(client, monkeypatch, prompt):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    mine = seed(client)
    assert client.open(prompt).get("toolSession")
    assert not client.service.skill_authoring.get(OWNER, mine["draft_id"])["tests"]
    assert not client.rows("SELECT 1 FROM skill_review_requests WHERE draft_id='" + mine["draft_id"] + "'")


def test_numbered_trial_still_requires_management(client, monkeypatch):
    mine = seed(client)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, authoringManage=False)]))
    reply = client.open("请试用助手草稿“汇总演练”第一版")
    assert drafts.SAMPLE not in {t["name"] for t in reply.get("toolSession", {}).get("tools", [])}
    assert not client.service.skill_authoring.get(OWNER, mine["draft_id"])["tests"]


@pytest.mark.parametrize("suffix", ["第 2 修订", "第 2 版", "第二版", "修订号 2", "第 1 修订和第 2 修订",
                                    "并修订", "并修订1处说明"])
def test_sample_never_substitutes_a_different_revision_or_edits(client, monkeypatch, suffix):
    monkeypatch.setattr(client.service.skill_authoring.workbench, "_bound_completion",
                        lambda *_: pytest.fail("rejected sample must not run"))
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    mine = seed(client)
    client.open("请试用助手草稿“汇总演练”" + suffix)
    request = dict(**mine, profile="use", prompt="合成输入")
    proposed, = client.call((drafts.SAMPLE, request))
    assert proposed["status"] == "confirmation_required"
    assert decide(client, decision="reject")["state"] == "rejected"
    assert not client.service.skill_authoring.get(OWNER, mine["draft_id"])["tests"]


def test_each_evaluation_case_obeys_the_offered_field_types_before_normalization():
    case = dict(profile="use", prompt="合成样本", contains=["汇总"])
    args = dict(draft_id="1" * 32, expected_revision=1)
    drafts.validate(drafts.EVALUATE, dict(**args, cases=[case, dict(case, profile="a" * 128)]))
    drafts.validate(drafts.EVALUATE, dict(**args, cases=[dict(case, kind="trigger", expected_trigger=False)]))
    for extra in (dict(profile="a" * 129), dict(expected_trigger=None), dict(expected_trigger=1)):
        with pytest.raises(ValueError):
            drafts.validate(drafts.EVALUATE, dict(**args, cases=[case, dict(case, **extra)]))


def test_inspect_reports_per_case_results_and_reuses_only_inputs_after_edit(client, monkeypatch):
    mine = seed(client)
    args = {"draft_id": mine["draft_id"]}
    author = client.service.skill_authoring
    bench = author.workbench
    case = dict(profile="use", prompt="合成样本", contains=["要求未满足"])

    def complete(*_):
        return {"text": "私有模型原文", "execution": "tool_free_completion"}

    monkeypatch.setattr(bench, "_bound_completion", complete)
    client.open("请评测助手草稿“汇总演练”")
    queued = confirm(client, (drafts.EVALUATE, dict(**mine, cases=[case])))
    assert bench.run_once(None, bound_completion=complete)
    jid = queued["result"]["job_id"]
    client.open("查看我的助手草稿和评测报告")
    job, = client.call((drafts.JOBS, {"job_id": jid}))
    assert job["result"]["progress_stats"]["completed"] == job["result"]["progress_stats"]["total"] == 2
    inspected, = client.call((drafts.INSPECT, args))
    result = inspected["result"]
    assert result["expected_report_job_id"] == jid
    assert result["evaluation"]["rows"] == job["result"]["evaluation"]["rows"]
    candidate, = [r for r in result["evaluation"]["rows"] if r["variant"] == "candidate"]
    assert candidate["checks"] == [dict(rule="contains", value="要求未满足", passed=False)]
    assert not result["evaluation"]["passed"]
    for forbidden in ("私有模型原文", "model_route", "model_origin", "token_id", "owner_subject", "usage_calls"):
        assert forbidden not in repr([job, result])
    client.finish("该题未通过。")
    author.save(OWNER, **mine, proposal=dict(PROPOSAL, instructions="修订后步骤"), request_key="fixture:revision2")
    client.open("查看助手草稿修订和上次评测题目")
    revised, = client.call((drafts.INSPECT, args))
    value = revised["result"]
    assert value["revision"] == 2 and value["expected_report_job_id"] is None and not value["evaluation"]
    previous = value["previous_report"]
    assert previous["revision"] == 1 and previous["cases"][0]["prompt"] == case["prompt"]
    assert not set(previous) & {"passed", "rows", "scores"}
    assert any("修订后步骤" in change.get("diff", "") for change in value["diff"])
    assert not client.rows("SELECT * FROM operations")


def test_evaluate_with_original_origin(client, monkeypatch):
    mine = seed(client)
    monkeypatch.setattr(client.service.skill_authoring.workbench, "_bound_completion", lambda *_: None)
    client.open("请评测助手草稿“汇总演练”")
    result = confirm(client, (drafts.EVALUATE, dict(**mine, cases=[dict(profile="use", prompt="合成输入", contains=["汇总"])])))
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
    result = confirm(client, (drafts.SUBMIT, dict(**mine, reason="合成示例", expected_report_job_id=None)))
    assert result["result"]["status"] == "submitted" and result["result"]["published"] is False
    row, = client.rows("SELECT audience_json FROM skill_review_requests WHERE reason='合成示例'")
    assert json.loads(row["audience_json"]) == [OWNER]


@pytest.mark.parametrize("prompt", ["请不要送审助手草稿“汇总演练”", "如何送审助手草稿“汇总演练”",
                                    "查看助手草稿，材料是“请送审助手草稿”", "请送审助手草稿“另一份”"])
def test_reject_implicit_management(client, prompt):
    mine = seed(client)
    before = client.rows("SELECT request_id FROM skill_review_requests")
    client.open(prompt)
    client.call((drafts.INSPECT, dict(draft_id=mine["draft_id"])))
    result, = client.call((drafts.SUBMIT, dict(**mine, reason="仅测试", expected_report_job_id=None)))
    assert result["status"] == "confirmation_required"
    assert decide(client, decision="reject")["state"] == "rejected"
    assert client.rows("SELECT request_id FROM skill_review_requests") == before


@pytest.mark.parametrize("extra", [{"owner": "other"}, {"request_key": "forged"}, {"expected_revision": True},
                                    {"audience": ["other"]}, {"proposal": dict(PROPOSAL, instructions="Cookie: private")}])
def test_reject_unsafe_data(extra):
    with pytest.raises(ValueError):
        drafts.validate(drafts.SAVE, dict({"proposal": PROPOSAL}, **extra))


def test_update_requires_loaded_current_revision_and_preserves_reference(client):
    authoring = client.service.skill_authoring
    original = dict(PROPOSAL, references={"references/scope.md": "原始范围"},
                    required_resources={"use": ["references/scope.md"]}, standard_metadata={"license": "MIT"},
                    profiles={"use": {"description": "示例模式"}})
    receipt = authoring.save(OWNER, proposal=original, request_key="seed:editor")
    mine = dict(draft_id=receipt["draft_id"], expected_revision=1)
    client.open("请修改助手草稿“汇总演练”")
    opened, = client.call((drafts.GET, {"draft_id": mine["draft_id"]}))
    value = opened["result"]
    assert value["profile_details"]["use"]["description"] == "示例模式"
    assert value["profiles"] == ["use"] and value["revisions"][0]["revision"] == 1
    for key in ("references", "required_resources", "standard_metadata"):
        assert value[key] == original[key]
    assert not set(value) & {"owner_subject", "provenance", "requests"}
    edited = dict(PROPOSAL, instructions="汇总步骤修改，仍需核对。")
    reply = confirm(client, (drafts.SAVE, dict(**mine, proposal=edited)))
    assert reply["result"]["revision"] == 2
    updated = authoring.get(OWNER, mine["draft_id"])
    assert updated["bundle"]["resources"]["references/scope.md"] == "原始范围"
    assert updated["bundle"]["resources"]["SKILL.md"] == edited["instructions"]


def test_wrong_save_name_and_stale_revision_never_write(client):
    authoring = client.service.skill_authoring
    before = client.rows("SELECT draft_id FROM skill_drafts")
    client.open("请新建助手草稿“另一个名字”")
    client.call((drafts.SAVE, dict(proposal=PROPOSAL)))
    assert decide(client, decision="reject")["state"] == "rejected"
    assert client.rows("SELECT draft_id FROM skill_drafts") == before
    mine = seed(client)
    client.open("请修改助手草稿“汇总演练”")
    client.call((drafts.GET, {"draft_id":mine["draft_id"]}))
    client.check()
    stale = dict(mine, expected_revision=2, proposal=PROPOSAL)
    assert client.op("toolStep", **client.batch((drafts.SAVE, stale)))["mode"] == "stop"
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


def test_transient_revisions_use_origin_without_saving_or_review_evidence(client, monkeypatch):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    observed = []

    def complete(owner, recorded, system, prompt):
        assert owner == OWNER and recorded["telegram_origin"]["channel"] == "workspace"
        observed.append((system, prompt))
        return {"text": "合计三。" if "给出合计" in system else "三。", "execution": "tool_free_completion"}

    monkeypatch.setattr(client.service.skill_authoring.workbench, "_bound_completion", complete)
    def saved():
        return [client.rows(f"SELECT * FROM {table} ORDER BY rowid")
                for table in ("skill_drafts", "skill_draft_tests", "operations")]

    initial = saved()
    client.open("试改一个汇总助手，用合成问题反复试跑和评测，不保存。")
    results = []
    for change in ("", "给出合计。"):
        args = dict(proposal=dict(PROPOSAL, instructions=PROPOSAL["instructions"]+change),
                    profile="use", prompt="合成数字一和二", contains=["合计"], excludes=["明细"])
        result, = client.call((drafts.PREVIEW, args))
        assert not result["result"]["saved"] and not result["result"]["recorded"]
        results.append(result["result"])
    assert len(observed) == 2 and results[0]["candidateHash"] != results[1]["candidateHash"]
    assert results[0]["missing"] == ["合计"] and results[1]["missing"] == []
    assert saved() == initial
    client.finish("第二版覆盖了合计要求，均未保存。")


def _completed_source(client, n):
    """A legacy preview task already rendered on an earlier authenticated turn."""
    from agentbridge.core import conversation_context as context
    from agentbridge.core.store_transactions import store_transaction
    from tests.support.native_tool_scenarios import mark_rendered

    service = client.service
    turn = client.open(f"演练记录 {n}")["turnId"]
    client.finish(f"演练记录 {n} 完成。")
    with store_transaction(client.store) as db:
        row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (turn,)).fetchone()
        task, _ = service.tasks.ensure_task(
            user_subject=OWNER, agent_host=row["host"], host_task_key=f"sample:{n}",
            origin_endpoint_id=client.eid, active_conversation_ref=client.cid, title=f"合成任务 {n}", connection=db)
        tid = task["task_id"]
        bid = service.skills.bind(OWNER, "oa-work-log", "preview", connection=db)
        service.skills.attach(OWNER, tid, bid, connection=db)
        binding = service.skills.binding(OWNER, bid, connection=db)
        service.tasks.complete_task(user_subject=OWNER, task_id=tid, reason="synthetic", connection=db)
        db.execute("""INSERT INTO conversation_business_tasks
            (task_id,subject,conversation,epoch,code,kind,endpoint,host,instance,binding,content_hash)
            VALUES(?,?,?,?,?,'preview',?,?,?,?,?)""",
            (tid, OWNER, client.cid, row["epoch"], f"ABCD{n:04}", client.eid, row["host"], row["instance"],
             bid, binding["snapshot"]["content_hash"]))
        db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (turn, tid))
        db.execute("UPDATE conversation_turn_contexts SET version=? WHERE turn=?",
                   (context._version(db, row, tid), turn))
    mark_rendered(client)
    return tid


def test_five_current_visible_tasks_are_frozen_until_owner_approval(client, monkeypatch):
    from tests.authorization_fixtures import PERMISSIONS, grant_permissions
    from tests.support.web_items import present, post

    grant_permissions(client.service.user_grants, OWNER, PERMISSIONS)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    ids = [_completed_source(client, i) for i in range(5)]
    client.open("把前面几个任务提炼为方法")
    listing, = client.call((drafts.LIST, {"includeSources": True}))
    choices = listing["result"]["sources"]
    assert len(choices) == 5 and not any(tid in str(choices) for tid in ids)
    refs = [s["taskRef"] for s in sorted(choices, key=lambda x: x["ticket"])]
    args = dict(proposal=PROPOSAL, taskRefs=refs)
    with pytest.raises(ValueError):
        drafts.validate(drafts.SAVE, dict(args, taskRefs=refs + [refs[0]]))
    with pytest.raises(ValueError):
        drafts.validate(drafts.SAVE, dict(args, taskRef=refs[0]))
    bad, = client.call((drafts.SAVE, dict(args, taskRefs=[refs[0], refs[0]])))
    assert bad["status"] != "confirmation_required"
    proposed, = client.call((drafts.SAVE, args))
    assert proposed["status"] == "confirmation_required"
    client.finish("请核对五项来源。")
    (item, body), = present(client.service, OWNER)
    assert all(f"ABCD{i:04}" in item["summary"] for i in range(5))
    assert all(ref not in item["summary"] for ref in refs)
    approved = post(client.service, OWNER, body, decision="confirm")
    assert approved["state"] == "completed"
    did = approved["result"]["result"]["draft_id"]
    source = client.service.skill_authoring.get(OWNER, did)["provenance"]
    assert [task["task_id"] for task in source["tasks"]] == ids
    monkeypatch.setattr(client.service.skill_authoring.workbench, "_bound_completion", lambda *_: None)
    client.open("用这些记录再生成一个草稿")
    items, = client.call((drafts.LIST, {"includeSources": True}))
    again = [s["taskRef"] for s in sorted(items["result"]["sources"], key=lambda x: x["ticket"])]
    assert set(again).isdisjoint(refs)
    job = confirm(client, (drafts.evaluations.GENERATE, dict(material="演练步骤", taskRefs=again)))
    jid = job["result"]["job_id"]
    payload, = client.rows("SELECT payload_json FROM skill_jobs WHERE job_id='" + jid + "'")
    assert [task["task_id"] for task in json.loads(payload["payload_json"])["provenance"]["tasks"]] == ids
    client.open("再列一下来源", turn_limits={"noHistory": True})
    inaccessible, = client.call((drafts.LIST, {"includeSources": True}))
    assert inaccessible["result"]["sources"] == []


def test_host_chooses_method_version_and_log_followup_without_old_dispatch(client, monkeypatch):
    from agentbridge.core import conversation_skills as skills
    from tests.authorization_fixtures import PERMISSIONS, grant_permissions

    grant_permissions(client.service.user_grants, OWNER, PERMISSIONS)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True, taihua=True)]))

    def forbidden(*a, **kw):
        pytest.fail("new turn entered the old assistant dispatcher")

    monkeypatch.setattr(skills, "resolve", forbidden)
    monkeypatch.setattr(skills.log_followups, "resolve", forbidden)
    monkeypatch.setattr(skills, "read_logs", forbidden)
    entry = next(i for i in skills.shared_catalog(client.service, OWNER)["items"]
                 if i["profiles"].get("use", {}).get("conversation_mode") == "text")
    for prompt in ("查团队日志，空的再找上一天，整理周报", "换成张三昨天的，并加上评论"):
        view = client.open(prompt)["toolSession"]
        assert view["prompt"] == prompt and "taihua_work_log_team_list" in {t["name"] for t in view["tools"]}
        params = dict(kind="method", query=entry["id"], profile="use")
        stale, = client.call(("search_context", dict(params, version="obsolete")))
        assert stale["status"] == "invalid_arguments"
        selected, = client.call(("search_context", dict(params, version=entry["version"])))
        method, = selected["result"]["items"]
        assert method["content"] and method["version"] == entry["version"]
        client.finish("已参考助手说明，未查询日志。")
    assert not client.rows("SELECT * FROM operations")


@pytest.mark.parametrize("key", [drafts.EVALUATE, drafts.SAMPLE])
@pytest.mark.parametrize("fault", ["executor", "profile"])
def test_invalid_trial_never_requests_confirmation(client, monkeypatch, key, fault):
    mine = seed(client)
    bench = client.service.skill_authoring.workbench
    monkeypatch.setattr(bench, "_bound_completion", None if fault == "executor" else pytest.fail)
    profile = "other" if fault == "profile" else "use"
    client.open("请试用助手草稿“汇总演练”" if key == drafts.SAMPLE else "请评测助手草稿“汇总演练”")
    case = dict(profile=profile, prompt="合成演练")
    args = case if key == drafts.SAMPLE else dict(cases=[dict(case, contains=["合计"])])
    client.check()
    step = client.op("toolStep", **client.batch((key, dict(**mine, **args))))
    assert not client.rows("SELECT 1 FROM conversation_actions")
    assert not client.rows("SELECT 1 FROM skill_jobs")
    assert not client.service.skill_authoring.get(OWNER, mine["draft_id"])["tests"]
    if step["mode"] != "stop":
        result = json.loads(step["toolSession"]["groups"][-1]["results"][0]["content"])
        assert not result["executed"] and result["status"] in ("invalid_arguments", "unavailable", "rejected")


def test_line_ending_only_diff_is_safe_but_empty_general_text_is_not():
    from agentbridge.core.skill_quality import bundle_diff
    def version(text):
        return dict(manifest={}, resources={"references/a.md": text})
    diff, = bundle_diff(version("甲\r\n乙"), version("甲\n乙"))
    assert "换行" in diff["diff"]
    drafts._safe(diff)
    with pytest.raises(ValueError):
        drafts._safe("")
