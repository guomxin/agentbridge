"""A model can select a current assigned reference, never supply a binding or a path."""
import json

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_skill_resources as methods
from tests.support.native_tool_scenarios import OWNER, workspace
from tests.test_native_tool_protocol import Host
from tests.test_workspace_skill_management import author, approve, draft, submit, PROPOSAL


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
    step, = checked["result"]["steps"]
    assert {k: step[k] for k in part} == part
    assert step["dependencies"] == dict(available=True, missing=[], needs_source=False, source_count=0)
    assert not client.rows("SELECT 1 FROM task_plans")


def test_discovery_reports_assigned_selection_and_mode_without_private_settings(client):
    query = "周报整理助手" + " 合成周报" * 110
    reply, = client.call((methods.DISCOVER, dict(query=query, limit=1)))
    entry, = reply["result"]["items"]
    assert entry["name"] == "周报整理助手"
    mode, = entry["profiles"]
    current = client.service.skills.available_item(OWNER, entry["skill_id"], mode["profile"])["manifest"]
    assert entry["description"] == current["description"] and entry["selection"] == current["selection"]
    assert mode["required"] == ["SKILL.md"] and mode["conversation_mode"] == "text"
    assert mode["dependencies"]["available"]
    assert not set(entry) & {"settings", "content_hash", "source_id"}
    assert not set(mode["dependencies"]) & {"sources", "read_paths"}
    with pytest.raises(ValueError):
        methods.validate(methods.DISCOVER, dict(query="示" * 2001))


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


def test_paged_selection_and_pinned_version(client):
    first, = client.call((methods.DISCOVER, {"limit": 1}))
    assert first["result"]["nextOffset"] == 1
    page, = client.call((methods.DISCOVER, {"limit": 1, "offset": 1}))
    assert page["result"]["items"][0]["skill_id"] != first["result"]["items"][0]["skill_id"]
    ref, part = _find(client)
    entry, = client.call((methods.DISCOVER, {"skill_id": part["skill_id"]}))
    current, = entry["result"]["items"]
    version = current["version"]
    stale, = client.call((methods.DISCOVER, {"skill_id": part["skill_id"], "version": "not-assigned"}))
    assert not stale["result"]["items"]
    resource, = client.call((methods.RESOURCE, {"resourceRef": ref, "version": version}))
    assert resource["result"]["version"] == version
    result, = client.call((methods.COMPOSITION, {"steps": [dict(part, version=version)]}))
    assert result["result"]["steps"][0]["version"] == version
    with pytest.raises(ValueError):
        methods.preflight(client.service, OWNER, {}, methods.COMPOSITION, {"steps": [dict(part, version="obsolete")]})


def test_composition_checks_mode_and_source_without_launching(tmp_path, monkeypatch):
    from agentbridge.database.independent import IndependentDatabase
    from tests.database_fixtures import configured_source
    from tests.test_native_database_tools import DIRECTORY, QUERY, SID

    with workspace(tmp_path) as lab:
        host = Host(lab, monkeypatch)
        sid, profile = "log-review", "review"
        store, config = host.service.skills, "user:" + OWNER
        store.save(config, {sid: dict(profiles=[profile])}, expected_revision=store.config(config)["revision"],
                   actor=OWNER, reason="合成来源")
        grants = IndependentDatabase(host.service.home).grants
        configured_source(host.service.home, "alpha")
        for source in ("alpha", SID):
            grants.set(OWNER, [DIRECTORY, QUERY], source_id=source)
        host.rule.update(authoring=True, autonomy=True)
        monkeypatch.setenv(catalog.ROUTES, json.dumps([host.rule]))
        host.open("预检日志复核组合，不执行")
        out, = host.call((methods.DISCOVER, dict(skill_id=sid)))
        entry, = out["result"]["items"]
        mode, = entry["profiles"]
        assert mode["dependencies"]["needs_source"] and mode["sources"] == ["alpha", SID]
        step = dict(skill_id=sid, profile=profile, input="输入", output="结论", version=entry["version"])
        missing, = host.call((methods.COMPOSITION, dict(steps=[step])))
        assert not missing["result"]["available"]
        out, = host.call((methods.COMPOSITION, dict(steps=[dict(step, source_id=SID)])))
        plan = out["result"]
        assert plan["available"] and not plan["started"] and plan["steps"][0]["source_id"] == SID
        assert not host.rows("SELECT 1 FROM task_plans")
        with pytest.raises(PermissionError):
            methods.preflight(host.service, OWNER, dict(route=dict(autonomy=True)),
                              methods.COMPOSITION, dict(steps=[dict(step, source_id="unauthorized")]))


def test_custom_method_needs_publication_assignment_and_current_reviewed_mode(author):
    from agentbridge.core import conversation_skills as skills

    service, owner = author.service, "alice"
    proposal = dict(PROPOSAL, profiles={"use": {}, "review": {}, "private": {}},
                    references={"references/check.md": "引用本版"},
                    required_resources={"use": [], "review": ["references/check.md"], "private": []})
    target = draft(author, proposal=proposal)
    sid = author.get(owner, target["draft_id"])["skill_id"]
    with pytest.raises(ValueError):
        skills.shared_catalog(service, owner, sid)
    approve(author, submit(author, target, profiles=("use", "review")))
    item, = skills.shared_catalog(service, owner, sid)["items"]
    assert set(item["profiles"]) == {"use", "review"}
    with pytest.raises(ValueError):
        skills.shared_catalog(service, "bob", sid)
    with pytest.raises(ValueError):
        skills.method_reference(service, owner, "pi", "turn", sid)
    with pytest.raises(ValueError):
        skills.method_reference(service, owner, "pi", "turn", sid, profile="private")
    proof, guide = skills.method_reference(service, owner, "pi", "turn", sid, profile="use")
    assert guide["version"] == item["version"] and "引用本版" not in guide["content"]
    bundle = service.skills.available_item(owner, sid, "use")
    bundle["manifest"]["profiles"]["use"]["execution"]["capabilities"] = ["oa.workflow.pending.list"]
    assert skills.preview(service, bundle, ["use"])["use"]["mode"] == "separate"
    newer = draft(author, proposal=dict(proposal, instructions="用新方法核对周报"), **target)
    approve(author, submit(author, newer, profiles=("use",)))
    with pytest.raises(ValueError):
        skills.method_reference(service, owner, "pi", "turn", sid, profile="use", version=guide["version"])
    with service.skills._connect() as db:
        assert not skills.revalidate(service, owner, proof, db=db)
