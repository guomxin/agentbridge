"""A model can select a current assigned reference, never supply a binding or a path."""
import json

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_skill_resources as methods
from tests.support.native_tool_scenarios import OWNER, workspace
from tests.test_native_tool_protocol import Host


@pytest.fixture
def client(tmp_path, monkeypatch):
    with workspace(tmp_path) as lab:
        host = Host(lab, monkeypatch)
        host.rule.update(authoring=True)
        monkeypatch.setenv(catalog.ROUTES, json.dumps([host.rule]))
        host.open("检索助手目录并核对周报助手参考资料，预检助手组合")
        yield host


def _find(c):
    reply, = c.call((methods.DISCOVER, dict(query="周报整理助手")))
    first = reply["result"]["items"][0]
    assert first["name"] == "周报整理助手"
    mode, = first["profiles"]
    resource, = mode["resources"]
    assert resource["path"] == "references/weekly-check.md" and "binding" not in str(reply)
    return resource["resourceRef"], dict(skill_id=first["skill_id"], profile=mode["profile"],
                                         input="合成周报资料", output="周报提纲")


def test_reference_uses_exact_current_load_and_combination_is_read_only(client):
    ref, part = _find(client)
    reply, = client.call((methods.RESOURCE, {"resourceRef": ref}))
    value = reply["result"]
    assert value["path"] == "references/weekly-check.md" and value["required"] == ["SKILL.md"]
    assert value["content"] and "binding_id" not in value
    checked, = client.call((methods.COMPOSITION, {"steps": [part]}))
    assert checked["result"]["available"] and not checked["result"]["started"]
    assert not client.rows("SELECT 1 FROM task_plans")


@pytest.mark.parametrize("change", ["path", "binding", "hidden", "new_turn", "forged", "revoked"])
def test_reference_or_composition_cannot_escape_current_assignment(client, change):
    ref, part = _find(client)
    key, args = methods.RESOURCE, dict(resourceRef=ref)
    if change == "revoked":
        store = client.service.skills
        owner = "user:" + OWNER
        store.save(owner, {}, expected_revision=store.config(owner)["revision"], actor="fixture", reason="撤销合成助手")
        assert not client.op("check", **dict(client.proof(), attempt=client.attempt+1)).get("allowed")
        return
    if change == "new_turn":
        client.finish("已查看目录。")
        client.open("查看助手参考资料")
    elif change == "path":
        args["path"] = "../SKILL.md"
    elif change == "binding":
        args["binding_id"] = "foreign"
    elif change == "forged":
        args["resourceRef"] = "a" * 64
    else:
        key, args = methods.COMPOSITION, dict(steps=[dict(part, profile="not-assigned")])
    client.check()
    assert not client.op("toolStep", **client.batch((key, args))).get("allowed")
    assert not client.rows("SELECT 1 FROM task_plans")
