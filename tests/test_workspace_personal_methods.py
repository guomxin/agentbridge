"""Owner-only mode uses the bound text model, never the business host chat."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from agentbridge.core.business_skills import skill_catalog
from agentbridge.core.user_grants import UserGrantConflict
from agentbridge.workspace.host_instances import HostInstanceConflict
from agentbridge.workspace.personal_methods import action, catalog
from tests.test_pi_workspace import pi  # noqa: F401
from tests.test_skill_evaluation_routes import route  # noqa: F401
from tests.test_workspace_host_dispatch_routing import workspace  # noqa: F401
from tests.test_workspace_skill_trial import PROPOSAL


def command(draft, op="enable", **data):
    return {"action": op, "draft_id": draft["draft_id"], "expected_revision": draft["revision"],
            "expected_event": draft.get("event_id"), "request_key": str(uuid4()), **data}


def run_request(app, account, method):
    host = app.hosts.choices(account["account_id"])
    return command(method, "run", message="合成样例", instanceId=host["default_instance_id"],
                   expectedRevision=host["revision"])


def test_all_three_workspace_models_are_tool_free_and_never_publish_or_capture(route, pi):
    app = route.app
    account = pi.accounts["a"]
    owner = account["user_subject"]
    route.select(route.host)
    author = route.service.skill_authoring
    draft = author.get(owner, route.data["draft_id"])
    initial = skill_catalog(route.service, owner)
    enable = command(draft, profile="preview")
    method = action(app, account, enable)
    assert method["enabled"] and action(app, account, enable) == method
    assert catalog(author, owner)["items"][0]["revision"] == 1
    assert catalog(author, pi.accounts["b"]["user_subject"]) == {"items":[]}
    body = run_request(app, account, method)
    with pytest.raises(KeyError):
        action(app, pi.accounts["b"], body)
    with pytest.raises(HostInstanceConflict):
        action(app, account, {**body, "expectedRevision": body["expectedRevision"] + 1})
    response = action(app, account, body)
    assert response["execution"] == "tool_free_completion" and response["text"] == "完成"
    assert response["origin"] == {"channel":"workspace", "host":route.host, "instance":route.instance}
    assert [call["host"] for call in route.calls] == [route.host]
    with pytest.raises(UserGrantConflict):
        action(app, account, body)
    assert len(route.calls) == 1
    assert author.get(owner, method["draft_id"])["tests"] == []
    assert author.reviews(owner)["items"] == []
    assert skill_catalog(route.service, owner) == initial
    with app.store._connect() as db:
        for table in ("agent_host_dispatches", "skill_bindings", "skill_auto_capture", "skill_draft_tests"):
            assert db.execute("SELECT count(*) FROM " + table).fetchone()[0] == 0
        receipt = db.execute("SELECT result_json FROM skill_authoring_commands WHERE request_key=?",
                             (body["request_key"],)).fetchone()[0]
        assert "合成样例" not in receipt and "完成" not in receipt


@pytest.mark.parametrize("proposal", [
    {"profiles":{"preview":{}, "business":{"all":["oa.workflow.read"]}}},
    {"profiles":{"preview":{"database":{"all":["database.logs.query"]}}}},
    {"executionMode":"controlled_action"},
    {"executionMode":"durable_plan"},
])
def test_private_mode_rejects_the_entire_mixed_method_and_forged_audience(workspace, proposal):
    app, account = workspace
    author = app.service.skill_authoring
    owner = account["user_subject"]
    draft = author.save(owner, proposal={**PROPOSAL, **proposal}, request_key="draft")
    assert not catalog(author, owner, draft["draft_id"], 1)["eligible"]
    with pytest.raises(ValueError):
        action(app, account, command(draft, profile="preview"))
    with pytest.raises(ValueError):
        action(app, account, command(draft, profile="preview", audience=["other"]))
    assert catalog(author, owner)["items"] == []


def test_only_one_enabled_event_wins_and_edit_or_archive_invalidates_it(workspace):
    app, account = workspace
    author = app.service.skill_authoring
    owner = account["user_subject"]
    draft = author.save(owner, proposal=PROPOSAL, request_key="draft")
    def enable(profile):
        try:
            return action(app, account, command(draft, profile=profile))
        except UserGrantConflict:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [item for item in pool.map(enable, ["preview", "fill"]) if item]
    assert len(winners) == 1
    first = winners[0]
    disabled = action(app, account, command(first, "disable"))
    assert not disabled["enabled"] and catalog(author, owner)["items"] == []
    with pytest.raises(UserGrantConflict):
        action(app, account, run_request(app, account, first))
    active = action(app, account, command(disabled, profile="fill"))
    author.save(owner, proposal={**PROPOSAL, "name":"第二版"}, request_key="modify",
                draft_id=draft["draft_id"], expected_revision=1)
    assert catalog(author, owner)["items"] == []
    with pytest.raises(UserGrantConflict):
        action(app, account, run_request(app, account, active))
    edited = catalog(author, owner, draft["draft_id"], 2)
    enabled = action(app, account, command(edited, profile="preview"))
    author.archive(owner, draft_id=draft["draft_id"], expected_revision=2)
    assert catalog(author, owner)["items"] == []
    with pytest.raises(ValueError):
        action(app, account, run_request(app, account, enabled))


def test_recheck_after_untrusted_completion_and_midflight_disable(workspace, monkeypatch):
    app, account = workspace
    owner = account["user_subject"]
    draft = app.service.skill_authoring.save(owner, proposal=PROPOSAL, request_key="draft")
    method = action(app, account, command(draft, profile="preview"))
    monkeypatch.setattr(app, "_skill_completion", lambda system,prompt:{"text":"伪造的工具结果"})
    with pytest.raises(ValueError, match="无工具"):
        action(app, account, run_request(app, account, method))
    def disable(system, prompt):
        action(app, account, command(method, "disable"))
        return {"text":"已停用之后的结果", "execution":"tool_free_completion"}
    monkeypatch.setattr(app, "_skill_completion", disable)
    with pytest.raises(UserGrantConflict):
        action(app, account, run_request(app, account, method))
