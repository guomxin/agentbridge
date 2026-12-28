"""Two disposable Workspace accounts on the candidate OpenClaw plugin and reviewed model."""
from __future__ import annotations

from argparse import Namespace
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agentbridge.workspace.application import WorkspaceApplication
from agentbridge.workspace.gateway import _history_evidence_for_run, _history_message_has_tool_activity, _history_message_text
from tests.authorization_fixtures import grant_permissions
from tests.support.interaction_acceptance import write_metadata
from tests.support.skill_host_acceptance import ALICE, BOB, ROOT, SkillHostAcceptance


class _EchoHost(SkillHostAcceptance):
    def _seed(self):
        # The parent grants Alice a synthetic read for its skill tests. Neither
        # release account needs business access or any published skill.
        self.service.text_only = True
        grant_permissions(self.service.user_grants, ALICE, [])
        return {}


def _reviewed_agent(spec):
    config = json.loads(Path(spec["configPath"]).read_text(encoding="utf-8-sig"))
    agents = config.get("agents", {})
    main = next((item for item in agents.get("list", []) if item["id"] == "main"), {})
    model = main.get("model", agents.get("defaults", {}).get("model"))
    if isinstance(model, dict):
        model = model.get("primary")
    if not isinstance(model, str) or not re.fullmatch(r"openai/[A-Za-z0-9_.-]+", model):
        raise ValueError("OpenClaw release observation requires the configured OpenAI model")
    return model, main.get("agentDir")


def _reviewed_openai_models(spec, model):
    config = json.loads(Path(spec["configPath"]).read_text(encoding="utf-8-sig"))
    provider = (config.get("models") or {}).get("providers", {}).get("openai")
    if not isinstance(provider, dict):
        return None
    model_id = model.split("/", 1)[1]
    selected = [
        item for item in (provider.get("models") or [])
        if isinstance(item, dict) and item.get("id") == model_id
    ]
    if (
        provider.get("baseUrl") != "https://chatgpt.com/backend-api/codex"
        or provider.get("api") != "openai-chatgpt-responses"
        or provider.get("auth") != "oauth"
        or provider.get("headers")
        or len(selected) != 1
    ):
        raise ValueError("Reviewed OpenClaw openai provider definition does not match ChatGPT OAuth Responses")
    return {
        "mode": "merge",
        "providers": {
            "openai": {
                "baseUrl": provider["baseUrl"],
                "auth": "oauth",
                "api": provider["api"],
                "models": selected,
            }
        },
    }


def configured_model(spec: dict) -> str:
    """Read the selected model without resolving credentials or starting a host."""
    return _reviewed_agent(spec)[0]


def runtime_inputs(spec):
    state = Path(spec["stateDir"])
    model, configured_dir = _reviewed_agent(spec)
    agent = configured_dir or state / "agents/main/agent"
    agent = Path(agent).expanduser().resolve(strict=True)
    config = json.loads(Path(spec["configPath"]).read_text(encoding="utf-8-sig"))
    paths = config.get("plugins", {}).get("load", {}).get("paths", [])
    configured = {Path(p).expanduser().resolve(strict=True) for p in paths
                  if Path(p).parts[-2:] == ("@openclaw", "codex")}
    provider = spec.get("workspaceProviderPlugin")
    if configured:
        if len(configured) != 1 or (provider and Path(provider).expanduser().resolve() not in configured):
            raise ValueError("OpenClaw Codex provider differs from the configured load path")
        provider = configured.pop()
    if not provider:
        found = list(state.glob("npm/projects/openclaw-codex-*/node_modules/@openclaw/codex"))
        if len(found) != 1:
            raise ValueError("Select the installed OpenClaw Codex provider in the reviewed Mac profile")
        provider = found[0]
    provider = Path(provider).expanduser().resolve(strict=True)
    if not agent.is_dir() or json.loads((provider / "package.json").read_text()).get("name") != "@openclaw/codex":
        raise ValueError("Expected an OpenClaw agent and the official Codex provider")
    return model, provider, agent


def _completed_echo(store, account):
    with store._connect() as db:
        rows = db.execute("""
            SELECT d.accepted_run_id, t.text FROM agent_host_dispatches d
            JOIN user_timeline t ON t.dedupe_key='message:workspace:assistant:' || d.accepted_run_id
            WHERE d.account_id=? AND d.agent_host='openclaw' AND d.state='completed'
              AND d.user_subject=t.user_subject AND t.user_subject=? AND t.role='assistant'
        """, (account["account_id"], account["user_subject"])).fetchall()
    if len(rows) != 1:
        raise ValueError("Expected a single completed OpenClaw echo for the account")
    return tuple(rows[0])


def _check_history(gateway, account, model, run, expected):
    key = account["openclaw_session_key"]
    history = gateway.call("chat.history", {"sessionKey": key, "limit": 100, "maxChars": 200000})
    messages = history["messages"]
    if history.get("sessionKey", key) != key or any(
        _history_message_has_tool_activity(m) or m.get("tool_calls") for m in messages
    ):
        raise ValueError("OpenClaw observation found a different session or tool use")
    prompts = [m for m in messages if m.get("role") == "user"]
    replies = [m for m in messages if m.get("role") == "assistant" and m.get("model") != "delivery-mirror"]
    if len(prompts) != 1 or len(replies) != 1:
        raise ValueError("Expected one original OpenClaw turn per Workspace account")
    answer = replies[0]
    marker = _history_message_text(answer.get("content"))
    observed = _history_evidence_for_run(history, run, session_key=key)
    if (observed["observed_run_id"] != run or observed["final_text"] != expected or marker != expected
            or f"{answer.get('provider')}/{answer.get('model')}" != model
            or answer.get("stopReason", answer.get("stop_reason")) not in {"stop", "end_turn"}
            or not re.fullmatch("AB-[0-9a-f]{32}", marker)
            or marker not in _history_message_text(prompts[0].get("content"))):
        raise ValueError("No completed reply from the reviewed OpenClaw model")


@contextmanager
def workspace(home: Path, spec: dict, options: Namespace):
    """Yield the app, accounts and model. Verify both Gateway histories before returning."""
    home = home.resolve()
    if home.is_relative_to(ROOT) or home.is_relative_to(Path(spec["stateDir"]).resolve()) or (
        home.exists() and any(home.iterdir())
    ):
        raise ValueError("Supply an empty external directory outside the OpenClaw runtime")
    model, provider, agent = runtime_inputs(spec)
    node, openclaw = Path(spec["node"]), Path(spec["openclaw"])
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Remove temporary provider credentials even on partial setup or a failed observation.
    # Short socket paths are important for the provider's local IPC on macOS.
    with TemporaryDirectory(dir=home) as runtime, TemporaryDirectory(dir="/tmp") as ipc, patch.dict(os.environ):
        os.environ.pop("AGENTBRIDGE_NANOBOT_ROUTES_FILE", None)
        os.environ.pop("AGENTBRIDGE_PI_ROUTES_FILE", None)
        host = _EchoHost(Path(runtime))
        try:
            host.configure(provider_plugin=provider, model=model, ca=spec["caCertificate"])
            host.env.update(HOME=str(host.home), TMPDIR=ipc, OPENCLAW_DISABLE_BONJOUR="1")
            path = host.home / "openclaw.json"
            config = json.loads(path.read_text())
            reviewed_models = _reviewed_openai_models(spec, model)
            if reviewed_models:
                config["models"] = reviewed_models
            config["tools"] = {"deny": ["*"], "elevated": {"enabled": False}}
            write_metadata(path, config)
            host.validate_host(node=node, openclaw=openclaw)
            host.prepare_provider(node=node, openclaw=openclaw, provider_plugin=provider)
            host.prepare_auth(node=node, sdk=openclaw.parent / "dist/plugin-sdk/agent-runtime.js",
                              source_config=Path(spec["configPath"]), source_agent_dir=agent)
            gateway = host.start_gateway(node=node, openclaw=openclaw)
            host.app = WorkspaceApplication(service=host.service, gateway=gateway)
            accounts = [host.accounts[ALICE], host.accounts[BOB]]
            yield host.app, accounts, model
            for account in accounts:
                _check_history(gateway, account, model, *_completed_echo(host.app.store, account))
            if host.calls or host.service.denied_business_attempts:
                raise ValueError("OpenClaw echo attempted a business operation")
        finally:
            host.close()
