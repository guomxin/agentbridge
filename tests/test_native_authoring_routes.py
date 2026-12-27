"""Six verified authoring origins. Only the isolated model transport is synthetic."""
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_authoring as drafts, conversation_tool_catalog as catalog
from agentbridge.core import conversation_tool_plans as plans
from tests.authorization_fixtures import grant_permissions
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from tests.test_skill_evaluation_routes import HOSTS, OWNER, pi, route  # noqa: F401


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


def _run(route, channel, key):
    service = route.service
    origin = _origin(route, channel)
    data = {k: v for k, v in route.data.items() if k != "request_key"}
    action = "评测"
    if key == drafts.SAMPLE:
        action = "试用"
        data = dict(draft_id=data["draft_id"], expected_revision=1, profile="preview", prompt="合成样例")
    state = dict(binding=route.context, route=dict(authoring=True, authoringManage=True, host=route.host, channel=channel),
                 view=dict(prompt=f"请{action}助手草稿 {data['draft_id']}"), private={})
    return drafts.execute(service, route.context, route.state["identity"]["token_id"], origin, state, key, data,
                          uuid4().hex, check_current=lambda: None)


@pytest.mark.parametrize("channel", ("web", "telegram"))
def test_bound_draft_sample_and_evaluation(route, channel):
    route.select(next(host for host in HOSTS if host != route.host))
    trial = _run(route, channel, drafts.SAMPLE)
    assert trial["result"]["output"] == "完成"
    queued = _run(route, channel, drafts.EVALUATE)
    route.run()
    job = route.service.skill_authoring.workbench.jobs(OWNER, queued["result"]["job_id"])
    assert job["state"] == "succeeded"
    assert job["model_origin"]["channel"] == ("workspace" if channel == "web" else "telegram")
    assert len(route.calls) == 5 and {c["host"] for c in route.calls} == {route.host}


def test_revocation_during_bound_trial_discards_output(route):
    route.after_call[0] = route.revoke
    with pytest.raises(PermissionError):
        _run(route, "telegram", drafts.SAMPLE)
    draft = route.service.skill_authoring.get(OWNER, route.data["draft_id"])
    assert len(route.calls) == 1 and draft["tests"][0]["output"] is None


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
            assert {entry["name"] for entry in output["result"]["entries"]} == {*plans._SOURCES, *plans._TRANSFORMS}
    assert not route.calls
