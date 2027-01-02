"""J03/J04 local storage, verified OpenClaw endpoint and synthetic completions."""
import json
from uuid import uuid4

import pytest

from tests.support.native_actions import confirm, decide

from agentbridge.core import conversation_tool_authoring as drafts
from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core import conversation_tool_evaluations as tools
from agentbridge.core.store_transactions import store_transaction
from tests.support.native_tool_scenarios import OWNER
from tests.test_native_authoring import client, seed  # noqa: F401


VALUE = dict(cases=[dict(prompt="汇总两个合成数字", profile="use", kind="output", contains="合计", excludes="")],
             repeats="1")
SAVE = "请保存助手草稿“汇总演练”的待测题「汇总两个合成数字」，包含「合计」"
MATERIAL = "先核对合成输入，再汇总，最后标明不确定项。"
GENERATE = "请生成助手草稿，材料为「" + MATERIAL + "」"


def denied(c, key, args, *, decline=False):
    if decline:
        proposed, = c.call((key, args))
        assert proposed["status"] == "confirmation_required"
        assert decide(c, decision="reject")["state"] == "rejected"
        return
    c.check()
    assert c.op("toolStep", **c.batch((key, args)))["mode"] == "stop"


def pending(c, target):
    result, = c.call((tools.PENDING, target))
    return result["result"]


def job(c, jid):
    result, = c.call((drafts.JOBS, {"job_id": jid}))
    return result["result"]


def generate(c, monkeypatch):
    monkeypatch.setattr(c.service.skill_authoring.workbench, "_bound_completion", lambda *_: None)
    c.open(GENERATE)
    result = confirm(c, (tools.GENERATE, dict(material=MATERIAL)))
    assert result["result"]["state"] == "queued" and "model_route" not in json.dumps(result)
    return result["result"]["job_id"]


def test_pending_cases_hold_version_and_original_unfinished_assertions(client):
    mine = seed(client)
    client.open(SAVE)
    assert pending(client, mine)["expected_version"] == 0
    result = confirm(client, (tools.SAVE, dict(**mine, expected_version=0, value=VALUE)))
    assert result["result"]["version"] == 1 and result["result"]["count"] == 1
    client.open("查看助手草稿“汇总演练”的待测题")
    saved = pending(client, mine)
    assert saved["cases"][0]["prompt"] == VALUE["cases"][0]["prompt"]
    assert saved["source_revision"] == 1 and saved["expected_version"] == 1
    assert not client.rows("SELECT * FROM skill_jobs")


@pytest.mark.parametrize("fault", ["negative", "wrong", "quoted", "stale", "unseen", "permission", "invented"])
def test_pending_cases_never_accept_implied_or_raced_changes(client, monkeypatch, fault):
    mine = seed(client)
    prompt = {"negative": "不要" + SAVE, "wrong": SAVE.replace("汇总演练", "别的助手"),
              "quoted": "请解释“保存助手草稿待测题”"}.get(fault, SAVE)
    client.open(prompt)
    if fault != "unseen":
        pending(client, mine)
    if fault == "stale":
        client.service.skill_authoring.workbench.save_pending_cases(
            OWNER, **mine, expected_version=0, value={"cases": [], "repeats": "1"})
    if fault == "permission":
        monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, authoringManage=False)]))
        client.attempt += 1
        assert client.op("check", **client.proof())["allowed"] is False
        return
    value = dict(VALUE, cases=[dict(VALUE["cases"][0], prompt="杜撰问题")]) if fault == "invented" else VALUE
    denied(client, tools.SAVE, dict(**mine, expected_version=0, value=value), decline=fault not in ("stale", "unseen"))
    assert len(client.rows("SELECT * FROM skill_pending_cases")) == int(fault == "stale")


def test_authoring_read_switch_excludes_changes_and_other_hosts(client, monkeypatch):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, authoringManage=False)]))
    payload = client.open("请查看助手草稿的待测题")
    names = {tool["name"] for tool in payload["toolSession"]["tools"]}
    assert names.intersection(tools.KEYS) == {tools.PENDING}
    for host in ("pi", "nanobot"):
        offered = drafts.definitions(client.service, OWNER, client.token, dict(client.rule, host=host))
        assert not {t["name"] for t in offered}.intersection(tools.KEYS)


def test_set_and_remove_only_the_original_completed_evaluation(client, monkeypatch):
    mine = seed(client)
    bench = client.service.skill_authoring.workbench
    def complete(owner, binding, system, prompt):
        assert owner == OWNER and binding["telegram_origin"]["token_id"] == client.token
        return {"execution": "tool_free_completion", "text": "合计三。"}
    monkeypatch.setattr(bench, "_bound_completion", complete)
    client.open("请评测助手草稿“汇总演练”")
    result = confirm(client, (drafts.EVALUATE, dict(**mine, cases=[dict(profile="use", prompt="合成输入", contains=["合计"])])))
    jid = result["result"]["job_id"]
    for _ in range(8):
        if not bench.run_once(None, bound_completion=complete):
            break
    assert bench.jobs(OWNER, jid)["state"] == "succeeded"
    for clear in (False, True):
        client.open("请清除助手草稿“汇总演练”的回归基线" if clear else "请设置助手草稿“汇总演练”的回归基线 " + jid)
        assert pending(client, mine)["regression_job_id"] == (jid if clear else None)
        assert job(client, jid)["state"] == "succeeded"
        answer = confirm(client, (tools.REGRESSION, dict(**mine, job_id=None if clear else jid)))
        assert answer["result"]["regression_job_id"] == (None if clear else jid)
        assert bool(bench.regression(OWNER, mine["draft_id"])) is not clear


@pytest.mark.parametrize("fault", ["material", "quote", "implicit", "disabled"])
def test_generation_requires_user_material_and_bound_executor(client, monkeypatch, fault):
    if fault != "disabled":
        monkeypatch.setattr(client.service.skill_authoring.workbench, "_bound_completion", lambda *_: None)
    prompt = {"quote": "转述“请生成助手草稿”，材料为「" + MATERIAL + "」",
              "implicit": "是否" + GENERATE}.get(fault, GENERATE)
    client.open(prompt)
    denied(client, tools.GENERATE, dict(material="不是原材料" if fault == "material" else MATERIAL), decline=fault != "disabled")
    assert not client.rows("SELECT * FROM skill_jobs")


def test_completed_generation_identifies_new_draft_without_exposing_input_or_candidate(client, monkeypatch):
    from tests.test_native_authoring import PROPOSAL

    jid = generate(client, monkeypatch)
    bench = client.service.skill_authoring.workbench
    body = json.dumps({"kind": "method", "summary": "示例", "proposal": PROPOSAL})
    assert bench.run_once(None, bound_completion=lambda *_: {"text": body, "execution": "tool_free_completion"})
    client.open("查看助手后台任务 " + jid)
    receipt = job(client, jid)
    assert receipt["draft_id"] is None and receipt["saved"] and not receipt["has_candidate"]
    assert receipt["progress_stats"]["model_calls"] == 1
    generated = receipt["generated"]
    assert generated["revision"] == 1
    current = client.service.skill_authoring.get(OWNER, generated["draft_id"])
    assert current["skill_id"] == generated["skill_id"]
    assert not set(receipt) & {"model_route", "model_origin", "candidate", "material"}
    assert MATERIAL not in repr(receipt) and PROPOSAL["instructions"] not in repr(receipt)


def test_generation_is_pinned_and_queued_job_cancel_is_idempotent(client, monkeypatch):
    jid = generate(client, monkeypatch)
    row, = client.rows("SELECT * FROM skill_jobs")
    payload = json.loads(row["payload_json"])
    assert payload["model_route"]["telegram_origin"]["token_id"] == client.token
    assert payload["material"] == MATERIAL and payload["automatic"] is False
    client.open("请取消助手后台任务 " + jid)
    assert job(client, jid)["state"] == "queued"
    client.check()
    batch = client.batch((tools.CANCEL, {"job_id": jid}))
    answer = client.op("toolStep", **batch)
    assert answer["mode"] == "continue" and client.op("toolStatus", **batch) == answer
    assert client.rows("SELECT state FROM skill_jobs") == [{"state":"queued"}]
    client.reply = answer
    assert decide(client)["state"] == "completed"
    assert client.rows("SELECT state FROM skill_jobs") == [{"state":"canceled"}]
    assert len(client.rows("SELECT * FROM skill_authoring_events WHERE kind='job.canceled'")) == 1


@pytest.mark.parametrize("fault", ["wrong", "missing", "race", "forged_origin"])
def test_cancel_requires_exact_fresh_job_snapshot(client, monkeypatch, fault):
    jid = generate(client, monkeypatch)
    client.open("请取消助手后台任务 " + (str(uuid4()) if fault == "wrong" else jid))
    if fault != "missing":
        job(client, jid)
    if fault == "race":
        client.service.skill_authoring.workbench._job_queue().claim()
    if fault == "forged_origin":
        with store_transaction(client.store) as db:
            db.execute("UPDATE skill_jobs SET payload_json=json_remove(payload_json,'$.model_route')")
    denied(client, tools.CANCEL, {"job_id": jid}, decline=fault == "wrong")
    assert not client.rows("SELECT * FROM skill_jobs WHERE state='canceled'")


@pytest.mark.parametrize("prior_origin", [True, False])
def test_retry_requires_verifiable_response_on_this_attempt_and_original_route(client, monkeypatch, prior_origin):
    jid = generate(client, monkeypatch)
    if prior_origin:
        with store_transaction(client.store) as db:
            db.execute("UPDATE skill_jobs SET request_key=? WHERE job_id=?", ("old-bound:" + jid, jid))
    bench = client.service.skill_authoring.workbench
    assert bench.run_once(None, bound_completion=lambda *_: {"text": "malformed"})
    client.open("请重试助手后台任务 " + jid)
    assert job(client, jid)["state"] == "failed"
    result = confirm(client, (tools.RETRY, dict(job_id=jid)))
    assert result["result"]["state"] == "queued"
    def timeout(*_):
        raise TimeoutError
    assert bench.run_once(None, bound_completion=timeout)
    client.open("请重试助手后台任务 " + jid)
    assert job(client, jid)["state"] == "failed"
    denied(client, tools.RETRY, {"job_id": jid})
    with pytest.raises(ValueError):
        bench.retry(OWNER, jid)
    assert not bench.run_once(None, bound_completion=lambda *_: pytest.fail("unknown result replayed"))


@pytest.mark.parametrize("prior_origin", [True, False])
def test_expired_generation_lease_does_not_automatically_replay(client, monkeypatch, prior_origin):
    jid = generate(client, monkeypatch)
    if prior_origin:
        with store_transaction(client.store) as db:
            db.execute("UPDATE skill_jobs SET request_key=? WHERE job_id=?", ("old-bound:" + jid, jid))
    queue = client.service.skill_authoring.workbench._job_queue()
    assert queue.claim()["job_id"] == jid
    with store_transaction(client.store) as db:
        db.execute("UPDATE skill_jobs SET lease_until='2000-01-01' WHERE job_id=?", (jid,))
    assert queue.claim() is None
    assert queue.jobs(OWNER, jid)["state"] == "failed"
    with pytest.raises(ValueError):
        queue.retry(OWNER, jid)


def test_generate_new_revision_uses_only_explicit_material_and_preserves_draft_identity(client, monkeypatch):
    from tests.test_native_authoring import PROPOSAL

    mine = seed(client)
    bench = client.service.skill_authoring.workbench
    seen = []

    def complete(owner, binding, system, prompt):
        assert owner == OWNER and binding["telegram_origin"]["token_id"] == client.token
        request = json.loads(prompt)
        assert request["material"] == MATERIAL and request["existing"]["name"] == PROPOSAL["name"]
        seen.append(binding["telegram_origin"]["channel"])
        body = {"kind": "method", "summary": "合成方法更新", "proposal": dict(PROPOSAL, instructions=MATERIAL)}
        return {"execution": "tool_free_completion", "text": json.dumps(body)}

    monkeypatch.setattr(bench, "_bound_completion", complete)
    client.open("请重新生成助手草稿“汇总演练”，材料为「" + MATERIAL + "」")
    client.call((drafts.GET, dict(draft_id=mine["draft_id"])))
    answer = confirm(client, (tools.GENERATE, dict(**mine, material=MATERIAL)))
    assert bench.run_once(None, bound_completion=complete)
    assert seen == ["workspace"]
    assert bench.jobs(OWNER, answer["result"]["job_id"])["state"] == "succeeded"
    changed = client.service.skill_authoring.get(OWNER, mine["draft_id"])
    assert changed["revision"] == 2 and changed["bundle"]["resources"]["SKILL.md"] == MATERIAL
    assert mine["draft_id"] not in {r["draft_id"] for r in client.rows("SELECT draft_id FROM skill_review_requests")}
    assert not client.rows("SELECT * FROM operations")


@pytest.mark.parametrize("fault", ["unseen", "stale", "ambiguous", "wrong_revision", "wrong_title"])
def test_generate_cannot_silently_replace_a_draft(client, monkeypatch, fault):
    mine = seed(client)
    if fault == "ambiguous":
        seed(client, request_key="another")
    monkeypatch.setattr(client.service.skill_authoring.workbench, "_bound_completion", lambda *_: None)
    title = "另一位助手" if fault == "wrong_title" else "汇总演练"
    rev = "修订 2" if fault == "wrong_revision" else ""
    client.open("请重新生成助手草稿“" + title + "”" + rev + "，材料为「" + MATERIAL + "」")
    if fault != "unseen":
        client.call((drafts.GET, dict(draft_id=mine["draft_id"])))
    if fault == "stale":
        mine["expected_revision"] = 2
    denied(client, tools.GENERATE, dict(**mine, material=MATERIAL), decline=fault not in ("stale","unseen"))
    assert not client.rows("SELECT * FROM skill_jobs")


def test_pending_trigger_negative_case_is_data_not_negative_management_intent(client):
    mine = seed(client)
    client.open("请保存助手草稿“汇总演练”的待测题「展示图像」，不应触发")
    pending(client, mine)
    negative = dict(prompt="展示图像", profile="use", kind="trigger_false", contains="", excludes="")
    result = confirm(client, (tools.SAVE, dict(**mine, expected_version=0, value=dict(cases=[negative], repeats="1"))))
    assert result["result"]["count"] == 1


def test_multiple_drafts_pending_cases_keep_separate_proofs(client, monkeypatch):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    first, second = seed(client), seed(client, request_key="fixture:other")
    client.open("拟两套待测题，先保存第一套")
    for target in (first, second):
        assert pending(client, target)["expected_version"] == 0
    result = confirm(client, (tools.SAVE, dict(**first, expected_version=0, value=VALUE)))
    assert result["result"]["draft_id"] == first["draft_id"]
    client.open("复核另一份")
    assert pending(client, second)["expected_version"] == 0


@pytest.mark.parametrize("cancel", [True, False])
@pytest.mark.parametrize("edit,archive", [(True, False), (True, True), (False, True)])
def test_manage_prior_revision_job_after_draft_edit(client, monkeypatch, cancel, edit, archive):
    from tests.test_native_authoring import PROPOSAL
    mine = seed(client)
    author = client.service.skill_authoring
    bench = author.workbench
    def complete(*args):
        return {"execution": "tool_free_completion", "text": "合计三。"}

    monkeypatch.setattr(bench, "_bound_completion", complete)
    client.open("请评测助手草稿“汇总演练”")
    result = confirm(client, (drafts.EVALUATE, dict(**mine, cases=[dict(profile="use", prompt="合成输入", contains=["合计"])])))
    jid = result["result"]["job_id"]
    if not cancel:
        for _ in range(8):
            if not bench.run_once(None, bound_completion=complete):
                break
        client.open("请设置助手草稿“汇总演练”的回归基线 " + jid)
        pending(client, mine)
        job(client, jid)
        confirm(client, (tools.REGRESSION, dict(**mine, job_id=jid)))
    if edit:
        author.save(OWNER, **mine, proposal=dict(PROPOSAL, instructions="修订后步骤"), request_key="fixture:revision2")
    current = dict(mine, expected_revision=2 if edit else 1)
    if archive:
        bench.save_pending_cases(OWNER, **current, expected_version=0, value=VALUE)
        reply = author.archive(OWNER, **current)
        assert reply.get("active_jobs", 0) == int(cancel)
    client.open("请取消助手后台任务 " + jid if cancel else "请清除助手草稿“汇总演练”的回归基线")
    if not cancel:
        info = pending(client, current)
        assert info["regression_job_id"] == jid
        if archive:
            assert info["archived"] and "cases" not in info
    job(client, jid)
    call = (tools.CANCEL, dict(job_id=jid)) if cancel else (tools.REGRESSION, dict(**current, job_id=None))
    confirm(client, call)
    if cancel:
        assert bench.jobs(OWNER, jid)["state"] == "canceled"
        assert not bench.run_once(None, bound_completion=lambda *_: pytest.fail("canceled job executed"))
    else:
        assert not bench.regression(OWNER, mine["draft_id"])
        client.open("请设置助手草稿“汇总演练”的回归基线 " + jid)
        pending(client, current)
        job(client, jid)
        denied(client, tools.REGRESSION, dict(**current, job_id=jid))

    if archive:
        assert author.get(OWNER, mine["draft_id"])["state"] == "archived"


def test_archived_cleanup_does_not_reopen_pending_edits(client):
    mine = seed(client)
    author = client.service.skill_authoring
    author.workbench.save_pending_cases(OWNER, **mine, expected_version=0, value=VALUE)
    author.archive(OWNER, **mine)
    client.open(SAVE)
    assert "cases" not in pending(client, mine)
    denied(client, tools.SAVE, dict(**mine, expected_version=1, value=VALUE))


@pytest.mark.parametrize("fault", ["running", "race", "different_origin"])
def test_cancel_archived_job_still_requires_current_job_and_origin(client, monkeypatch, fault):
    from agentbridge.core.user_grants import UserGrantConflict
    mine = seed(client)
    author = client.service.skill_authoring
    bench = author.workbench
    monkeypatch.setattr(bench, "_bound_completion", lambda *_: pytest.fail("unwanted model call"))
    client.open("请评测助手草稿“汇总演练”")
    result = confirm(client, (drafts.EVALUATE, dict(**mine, cases=[dict(profile="use", prompt="样例", contains=["合计"])])))
    jid = result["result"]["job_id"]
    queue = bench._job_queue()
    if fault == "running":
        claimed = queue.claim()
    author.archive(OWNER, **mine)
    client.open("请取消助手后台任务 " + jid)
    job(client, jid)
    if fault == "race":
        queue.claim()
    if fault == "different_origin":
        original = drafts._binding
        def other(*args):
            return dict(original(*args), instance="another")
        monkeypatch.setattr(drafts, "_binding", other)
    if fault != "running":
        denied(client, tools.CANCEL, dict(job_id=jid))
        assert bench.jobs(OWNER, jid)["state"] != "canceled"
        return
    confirm(client, (tools.CANCEL, dict(job_id=jid)))
    assert bench.jobs(OWNER, jid)["state"] == "canceled"
    with pytest.raises(UserGrantConflict):
        queue.active(claimed)
