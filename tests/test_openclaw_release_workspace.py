"""Offline checks for the OpenClaw release fixture. No provider or Gateway subprocesses."""
from argparse import Namespace
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from agentbridge.workspace.host_instances import LEGACY_INSTANCE_ID
from tests.support import openclaw_release_workspace as release


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    state = tmp_path / "state"
    (state / "agents/main/agent").mkdir(parents=True)
    provider = state / "npm/projects/openclaw-codex-test/node_modules/@openclaw/codex"
    provider.mkdir(parents=True)
    (provider / "package.json").write_text(json.dumps({"name": "@openclaw/codex"}))
    config = state / "config.json"
    config.write_text(json.dumps({
        "agents": {"defaults": {"model": {"primary": "openai/test", "fallbacks": ["other/model"]}}},
        "channels": {"telegram": {"enabled": True}},
    }))
    spec = dict(stateDir=str(state), configPath=str(config), caCertificate=str(state / "test.crt"),
                node=str(state / "node"), openclaw=str(state / "openclaw.mjs"))
    monkeypatch.setenv("AGENTBRIDGE_PI_ROUTES_FILE", "unused")
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", "previous")
    for name in ("validate_host", "prepare_provider", "prepare_auth", "start_gateway"):
        monkeypatch.setattr(release._EchoHost, name, Mock())
    return tmp_path / "empty", spec, Namespace()


def _turn(char="a"):
    marker = "AB-" + char * 32
    return {"messages": [{"role": "user", "runId": "run-" + char, "content": "Echo " + marker},
                         {"role": "assistant", "content": [{"type": "text", "text": marker}],
                          "provider": "openai", "model": "test", "stopReason": "stop"}]}


def test_isolated_workspace_uses_only_candidate_and_reviewed_model(runtime, monkeypatch):
    home, spec, options = runtime
    host = release._EchoHost
    gateway = host.start_gateway.return_value
    monkeypatch.setattr(release, "_completed_echo", Mock(side_effect=[("run-"+c, "AB-"+c*32) for c in "ab"]))
    gateway.call.side_effect = [_turn("a"), _turn("b")]
    with release.workspace(home, spec, options) as (app, accounts, model):
        assert model == "openai/test"
        assert {a["user_subject"] for a in accounts} == {release.ALICE, release.BOB}
        assert len({a["username"] for a in accounts}) == 2
        assert "AGENTBRIDGE_PI_ROUTES_FILE" not in os.environ
        for account in accounts:
            assert app.hosts.choices(account["account_id"])["default_instance_id"] == LEGACY_INSTANCE_ID
            assert app.service.user_grants.get(account["user_subject"])["permissions"] == []
        assert app.service.text_only
        base = Path(os.environ["AGENTBRIDGE_SESSION_KEY_FILE"]).parent
        cfg = json.loads((base / "openclaw.json").read_text())
        assert "channels" not in cfg and cfg["tools"]["deny"] == ["*"]
        assert cfg["agents"]["defaults"]["model"] == {"primary": model, "fallbacks": []}
        assert cfg["plugins"]["load"]["paths"][-1] == str(release.ROOT / "integrations/openclaw-agentbridge")
        plugin = cfg["plugins"]["entries"]["agentbridge-interactions"]["config"]
        assert plugin["mcpUrl"].startswith("http://127.0.0.1:") and not plugin["autoPoll"]
        assert host.prepare_provider.call_args.kwargs["provider_plugin"].name == "codex"
        assert host.prepare_auth.call_args.kwargs["source_agent_dir"] == Path(spec["stateDir"]) / "agents/main/agent"
    assert [call.args[1]["sessionKey"] for call in gateway.call.call_args_list] == [
        a["openclaw_session_key"] for a in accounts
    ]
    assert not list(home.iterdir())
    assert os.environ["AGENTBRIDGE_SESSION_KEY_FILE"] == "previous"
    assert os.environ["AGENTBRIDGE_PI_ROUTES_FILE"] == "unused"
    assert app._dispatch_stop.is_set()


@pytest.mark.parametrize("change", [
    {"model": "fallback"}, {"provider": "other"}, {"stopReason": "error"},
    {"content": [{"type": "toolCall"}]}, {"content": ""}, {"content": "AB-" + "b" * 32},
    {"model": "delivery-mirror"},
])
def test_rejects_unverified_gateway_reply(change):
    gateway = Mock()
    history = _turn()
    history["messages"][1].update(change)
    gateway.call.return_value = history
    with pytest.raises(ValueError):
        release._check_history(gateway, {"openclaw_session_key": "test"}, "openai/test", "run-a", "AB-"+"a"*32)


@pytest.mark.parametrize("run,letter", [("run-b", "a"), ("run-a", "b")])
def test_unrelated_history_cannot_qualify(run, letter):
    gateway = Mock()
    gateway.call.return_value = _turn()
    with pytest.raises(ValueError, match="completed reply"):
        release._check_history(gateway, {"openclaw_session_key": "test"}, "openai/test", run, "AB-"+letter*32)


def test_configured_load_path_selects_one_installed_generation(runtime):
    _, spec, _ = runtime
    _, provider, _ = release.runtime_inputs(spec)
    other = Path(str(provider).replace("codex-test/", "codex-test__openclaw-generation__g-old/"))
    other.mkdir(parents=True)
    (other / "package.json").write_bytes((provider / "package.json").read_bytes())
    with pytest.raises(ValueError, match="Select the installed"):
        release.runtime_inputs(spec)
    config = Path(spec["configPath"])
    value = json.loads(config.read_text())
    value["plugins"] = {"load": {"paths": [str(provider)]}}
    config.write_text(json.dumps(value))
    assert release.runtime_inputs(spec)[1] == provider
    with pytest.raises(ValueError, match="configured load path"):
        release.runtime_inputs({**spec, "workspaceProviderPlugin": str(other)})


def test_failure_cleans_up_before_yield(runtime):
    home, spec, options = runtime
    release._EchoHost.prepare_auth.side_effect = RuntimeError("failed preparation")
    with pytest.raises(RuntimeError, match="failed preparation"), release.workspace(home, spec, options):
        pytest.fail("No Workspace may start before model authorization")
    release._EchoHost.start_gateway.assert_not_called()
    assert not list(home.iterdir())


def test_forwards_reviewed_openai_oauth_model_definition(runtime, monkeypatch):
    home, spec, options = runtime
    cfg_path = Path(spec["configPath"])
    data = json.loads(cfg_path.read_text())
    data["models"] = {
        "mode": "merge",
        "providers": {
            "openai": {
                "baseUrl": "https://chatgpt.com/backend-api/codex",
                "auth": "oauth",
                "api": "openai-chatgpt-responses",
                "models": [{"id": "test", "name": "Test", "api": "openai-chatgpt-responses", "input": ["text", "image"]}],
            }
        },
    }
    cfg_path.write_text(json.dumps(data))
    host = release._EchoHost
    gateway = host.start_gateway.return_value
    monkeypatch.setattr(release, "_completed_echo", Mock(side_effect=[("run-" + c, "AB-" + c * 32) for c in "ab"]))
    gateway.call.side_effect = [_turn("a"), _turn("b")]
    with release.workspace(home, spec, options):
        base = Path(os.environ["AGENTBRIDGE_SESSION_KEY_FILE"]).parent
        cfg = json.loads((base / "openclaw.json").read_text())
        assert cfg["models"]["providers"]["openai"]["models"][0]["id"] == "test"
    assert os.environ["AGENTBRIDGE_SESSION_KEY_FILE"] == "previous"


def test_reviewed_main_model_is_read_without_credentials_or_gateway(tmp_path):
    config = tmp_path / "reviewed.json"
    config.write_text(json.dumps({"agents": {
        "defaults": {"model": "openai/default"},
        "list": [{"id": "main", "model": "openai/selected"}],
    }}))
    assert release.configured_model({"configPath": config}) == "openai/selected"


def test_second_gateway_reply_must_also_be_tool_free(runtime, monkeypatch):
    monkeypatch.setattr(release, "_completed_echo", Mock(side_effect=[("run-"+c, "AB-"+c*32) for c in "ab"]))
    gateway = release._EchoHost.start_gateway.return_value
    second = _turn("b")
    second["messages"].insert(1, {"role": "toolResult"})
    gateway.call.side_effect = [_turn(), second]
    with pytest.raises(ValueError, match="tool use"), release.workspace(*runtime):
        pass
    assert not list(runtime[0].iterdir())


def test_refuses_existing_home_and_missing_model(runtime):
    home, spec, options = runtime
    with pytest.raises(ValueError, match="empty external"), release.workspace(home.parent, spec, options):
        pytest.fail("must not adopt an existing home")
    Path(spec["configPath"]).write_text('{"agents": {}}')
    with pytest.raises(ValueError, match="configured OpenAI"), release.workspace(home, spec, options):
        pytest.fail("must not guess a model")
    release._EchoHost.prepare_auth.assert_not_called()
