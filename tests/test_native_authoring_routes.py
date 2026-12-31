"""Six verified authoring origins. Only the isolated model transport is synthetic."""
import json
import time
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_authoring as drafts, conversation_tool_catalog as catalog
from agentbridge.core import conversation_tool_plans as plans
from agentbridge.core import conversation_heads as heads, conversation_turns as turns, conversations as conv
from agentbridge.core.store_transactions import store_transaction
from tests.authorization_fixtures import grant_permissions
from tests.support.adapter_versions import PI_ADAPTER_VERSION
from tests.support.web_items import present, post
from tests.test_native_cross_endpoint import _checked
from tests.test_native_six_endpoints import ROUTE
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from tests.test_skill_evaluation_routes import HOSTS, OWNER, pi, route  # noqa: F401


@pytest.fixture(autouse=True)
def current_pi(pi, monkeypatch):
    # The downstream-only fixture uses Pi 0.1.7, before unified entry support.
    from tests.test_pi_workspace import private_json
    monkeypatch.setitem(HOSTS, "pi", (*HOSTS["pi"][:2], PI_ADAPTER_VERSION))
    pi.spec["adapterVersion"] = PI_ADAPTER_VERSION
    private_json(pi.route_file, pi.manifest)
    pi.provision.save(pi.admin, "", dict(pi.config, expected_revision=1))


def _origin(route, channel):
    service = route.service
    store = McpIdentityTokenStore(service.db_path)
    service.set_task_plan_authority_resolver(lambda token, scopes: store.resolve_client(token, required_scopes=scopes))
    service.skill_authoring.workbench._bound_completion = route.app._bound_skill_completion
    endpoint = route.state["endpoint_id"]
    if channel == "web":
        with service.workspace._connect() as db:
            db.execute("BEGIN")
            account, = db.execute("SELECT account_id FROM workspace_accounts WHERE user_subject=?", (OWNER,)).fetchone()
            endpoint = service.workspace.hosts.resolve(db, account, existing=True, instance_id=route.instance)["endpoint_id"]
    return dict(subject=OWNER, id=uuid4().hex, channel=channel, endpoint=endpoint)


def _start(route, channel, monkeypatch, text, *, sequence=None, **options):
    service = route.service
    host, token = route.context, route.state["identity"]["token_id"]
    web, tg = _origin(route, "web")["endpoint"], route.state["endpoint_id"]
    with store_transaction(service.workspace) as db:
        routes = {eid: dict(id=eid, channel=ch, instanceId=route.instance, hostType=route.host,
            credential=token, key=db.execute("SELECT endpoint_key FROM client_endpoints WHERE endpoint_id=?",
                                             (eid,)).fetchone()[0], label=ch, generation="registered")
            for eid, ch in ((web,"web"),(tg,"telegram"))}
        if route.host == "openclaw":
            routes[tg]["routeRef"] = "registered"
        monkeypatch.setattr(conv, "endpoints", lambda db, owner: routes if owner == OWNER else {})
        if not heads.enabled(db, OWNER):
            cid = conv.create(db, OWNER, "合成助手确认", routes, list(routes))
            conv.point(db, OWNER, "web", cid)
            heads.activate(db, OWNER, routes)
        cid = conv.cursor(db, OWNER)["active"]
        endpoint = routes[web if channel == "web" else tg]
        request = turns.web_key(uuid4().hex)
        if channel == "web":
            turns._enqueue(db, OWNER, cid, routes, web, request, turns._hash(text), text)
        else:
            request = f"tg:{endpoint['key'][9:]}:{sequence or 100+2*len(route.calls)}"
    rule = dict(host=route.host, instance=host["hostInstanceId"], version=host["hostVersion"],
                channel=channel, **options, **ROUTE)
    monkeypatch.setenv(catalog.ROUTES, json.dumps(dict(version=2, subjects=[OWNER], routes=[rule])))

    def op(action, **kw):
        data = dict(endpointKey=endpoint["key"], requestKey=request, **kw)
        if action != "receive":
            data["runId"] = request
        if "routeRef" in endpoint:
            data["routeRef"] = endpoint["routeRef"]
        return turns.host_call(service.workspace, OWNER, token, host, action, data, service=service)

    if channel == "telegram":
        assert op("receive", kind="text", headProtocol=1, inputHash=turns._hash(text),
                  receivedAt=int(time.time())+2)["mode"] == "shared"
    opened = op("open", message=text, hasExtras=False, skillProtocol=1, contextProtocol=1,
                proposalProtocol=1, toolProtocol=1, toolRoute=ROUTE)
    return op, opened


def _run(route, channel, key, monkeypatch):
    service = route.service
    op, opened = _start(route, channel, monkeypatch, "核对助手试用或评测", authoring=True, authoringManage=True)
    args = {k: v for k, v in route.data.items() if k != "request_key"}
    if key == drafts.SAMPLE:
        args = dict(draft_id=args["draft_id"], expected_revision=1, profile="preview", prompt="合成样例")
    call = dict(key=key, args=args, nativeId=uuid4().hex, callId=uuid4().hex)
    before = len(route.calls)
    reply = op("toolStep", **_checked(op, opened), batchId=uuid4().hex, calls=[call])
    content = reply["toolSession"]["groups"][-1]["results"][0]["content"]
    assert json.loads(content)["status"] == "confirmation_required"
    answer = "请在工作台核对。"
    assert op("finish", **_checked(op, reply), answer=answer)["allowed"]
    if channel == "telegram":
        proof = dict(answerHash=turns._hash(answer), presentationVersion=3)
        delivery = op("deliver", **proof)
        assert delivery["allowed"] and "工作台" in delivery["tails"][0]
        assert op("present", **proof, partCount=1, complete=True, messageIds=[101+2*before],
                  displayHash=delivery["displayHash"])["allowed"]
    (_, body), = present(service, OWNER)
    assert len(route.calls) == before
    return post(service, OWNER, body, decision="confirm")


@pytest.mark.parametrize("channel", ("web", "telegram"))
def test_bound_draft_sample_and_evaluation(route, channel, monkeypatch):
    route.select(next(host for host in HOSTS if host != route.host))
    trial = _run(route, channel, drafts.SAMPLE, monkeypatch)["result"]
    assert trial["result"]["output"] == "完成"
    queued = _run(route, channel, drafts.EVALUATE, monkeypatch)["result"]
    route.run()
    job = route.service.skill_authoring.workbench.jobs(OWNER, queued["result"]["job_id"])
    assert job["state"] == "succeeded"
    assert job["model_origin"]["channel"] == ("workspace" if channel == "web" else "telegram")
    assert len(route.calls) == 5 and {c["host"] for c in route.calls} == {route.host}


def test_revocation_during_bound_trial_discards_output(route, monkeypatch):
    route.after_call[0] = route.revoke
    rejected = _run(route, "telegram", drafts.SAMPLE, monkeypatch)
    assert rejected["state"] == "unknown" and not rejected["result"]
    draft = route.service.skill_authoring.get(OWNER, route.data["draft_id"])
    assert len(route.calls) == 1 and draft["tests"][0]["output"] is None


def _personal_action(route, monkeypatch, sequence, prompt, action, args, *, reads=(), confirm=False,
                     channel="telegram"):
    op, view = _start(route, channel, monkeypatch, prompt, sequence=sequence,
                      authoring=True, authoringManage=True, autonomy=True)
    for key, params in [*reads, (action, args)]:
        call = dict(key=key, args=params, nativeId=uuid4().hex, callId=uuid4().hex)
        request = dict(**_checked(op, view), batchId=uuid4().hex, calls=[call])
        view = op("toolStep", **request)
        assert view["mode"] == "continue" and view == op("toolStatus", **request)
        result = json.loads(view["toolSession"]["groups"][-1]["results"][0]["content"])
        if key != action or not confirm:
            assert result["status"] == "succeeded"
    answer = "请核对本次提议。" if confirm else "已核对当前结果。"
    assert op("finish", **_checked(op, view), answer=answer)["allowed"]
    if channel == "telegram":
        proof = dict(answerHash=turns._hash(answer), presentationVersion=3)
        delivery = op("deliver", **proof)
        assert delivery["allowed"]
        assert op("present", **proof, partCount=1, complete=True, messageIds=[sequence + 1],
                  displayHash=delivery["displayHash"])["allowed"]
    if not confirm:
        return result["result"]
    assert result["status"] == "confirmation_required" and not result["executed"]
    (_, body), = present(route.service, OWNER)
    receipt = post(route.service, OWNER, body, decision="confirm")
    assert receipt["state"] == "completed" and receipt["result"]["status"] == "succeeded"
    return receipt["result"]["result"]


def test_original_private_authoring_actions_use_the_paired_origin(route, monkeypatch):
    """Exercise all eight original private actions, with separate real workspace owner decisions."""
    from tests.test_native_authoring import PROPOSAL

    def action(sequence, prompt, key, **kwargs):
        return _personal_action(route, monkeypatch, sequence, prompt, key, **kwargs)

    saved = action(100, "新建合成草稿", drafts.SAVE, args=dict(proposal=PROPOSAL), confirm=True)
    item = dict(draft_id=saved["draft_id"])
    mine = dict(**item, expected_revision=1)
    listing = action(102, "查我的草稿", drafts.LIST, args={})
    assert saved["draft_id"] in {d["draft_id"] for d in listing["items"]}
    read = action(104, "查看刚才这份", drafts.GET, args=item)
    assert read["revision"] == 1 and read["instructions"] == PROPOSAL["instructions"]
    sample = dict(profile="use", prompt="合成样例")
    trial = action(106, "试用这个修订", drafts.SAMPLE, args=dict(**mine, **sample), confirm=True)
    assert trial["output"] == "完成"
    tests = route.service.skill_authoring.get(OWNER, saved["draft_id"])["tests"]
    assert len(tests) == 1 and tests[0]["status"] == "reported" and tests[0]["output"] == "完成"
    job = action(108, "评测这个修订", drafts.EVALUATE,
                 args=dict(**mine, cases=[dict(**sample, contains=["完成"])]), confirm=True)
    route.run()
    report = action(110, "核对评测进度", drafts.JOBS, args=dict(job_id=job["job_id"]))
    assert report["evaluation"]["passed"] and {c["host"] for c in route.calls} == {route.host}
    checked = action(112, "检查送审条件", drafts.INSPECT, args=item)
    assert checked["expected_report_job_id"] == job["job_id"]
    sent = action(114, "送审，限本人", drafts.SUBMIT, reads=[(drafts.INSPECT, item)],
                  args=dict(**mine, expected_report_job_id=job["job_id"], reason="合成验收"), confirm=True)
    assert sent["status"] == "submitted" and not sent["published"]


def test_private_generation_progress_on_web_cancel_and_discard_late_result(route, monkeypatch):
    from agentbridge.core import conversation_tool_evaluations as jobs
    from tests.test_native_authoring import PROPOSAL
    from tests.test_native_evaluations import MATERIAL

    service = route.service
    bench = service.skill_authoring.workbench
    before = service.skill_authoring.list(OWNER)
    queued = _personal_action(route, monkeypatch, 100, "生成助手草稿", jobs.GENERATE,
                              dict(material=MATERIAL), confirm=True)
    assert queued["state"] == "queued"
    identity = dict(job_id=queued["job_id"])
    calls = []

    def complete(owner, binding, system, prompt):
        assert owner == OWNER and binding["telegram_origin"]["host"] == route.host
        calls.append(1)
        for n in range(2):
            job = _personal_action(route, monkeypatch, 102 + n, "只查原作业", drafts.JOBS, identity, channel="web")
            assert job["state"] == "running"
        canceled = _personal_action(route, monkeypatch, 106, "取消原作业", jobs.CANCEL,
                                    identity, reads=[(drafts.JOBS, identity)], confirm=True)
        assert canceled["state"] == "canceled"
        calls.append(2)
        return dict(text=json.dumps(dict(kind="method", proposal=PROPOSAL)))

    assert bench.run_once(None, bound_completion=complete)
    assert calls == [1, 2]
    assert not bench.run_once(None, bound_completion=complete)
    job = _personal_action(route, monkeypatch, 108, "核对取消结果", drafts.JOBS, identity)
    assert job["state"] == "canceled" and job["attempts"] == 1 and "generated" not in job
    assert service.skill_authoring.list(OWNER) == before


@pytest.mark.parametrize("channel", ("web", "telegram"))
def test_two_read_only_questions_on_confirmed_entry(route, channel):
    row = _origin(route, channel)
    service, token = route.service, route.state["identity"]["token_id"]
    grant_permissions(service.user_grants, OWNER, ["oa.workflow.read"])
    current = dict(host=route.host, channel=channel, authoring=True, plans=True, oa=True)
    tools = {item["name"]: item for item in catalog.definitions(service, OWNER, token, current)}
    assert not tools.keys() & (plans.SINGLE_ONLY | drafts.SINGLE_ONLY)
    for key, text in ((drafts.LIST, "请只查看我的助手草稿列表，告诉我当前有几份"),
                      (plans.CATALOG, "请只查看我有权使用的可编排动作目录，列出只读来源与转换名称")):
        assert catalog.topic(text) == catalog.domain(key)
        state = dict(route=current, binding=route.context, index=tools, view=dict(prompt=text), private={})
        output = catalog.execute(service, route.context, token, row, state, key, {}, uuid4().hex, lambda: None)
        assert output["status"] == "succeeded"
        if key == drafts.LIST:
            item, = output["result"]["items"]
            assert item["draft_id"] == route.data["draft_id"] and "owner_subject" not in item
        else:
            assert {entry["name"] for entry in output["result"]["entries"]} == {
                "oa.workflow.done.list", "oa.workflow.sent.list", "oa.workflow.history.query", "merge_work_items.v1",
                "work_items_to_log_draft.v1", "work_items_to_log_draft.v2", "oa_history_report.v1"}
    assert not route.calls
