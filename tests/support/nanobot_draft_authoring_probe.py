"""Run the Telegram SDK entry point, central authoring and a loopback no-tools model."""

import asyncio
import json
import os
import sys
import tempfile
import threading
import tomllib
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "integrations/nanobot-agentbridge"), str(ROOT / "scripts")]
from mcp.types import Tool as Definition
from nanobot.config.loader import set_config_path
from nanobot.config.schema import Config
from nanobot_agentbridge.draft_tools import AUTHORING, DraftTool
from nanobot_agentbridge.runtime import Conversation, run_readonly
from nanobot_agentbridge.skill_model import provider_completion
from nanobot_agentbridge.skills import SkillRun
from agentbridge.core.business_skills import skill_catalog
from agentbridge.core.central_service import CentralCapabilityService
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.workspace.application import WorkspaceApplication
from agentbridge.workspace.host_instances import LEGACY_INSTANCE_ID
from agentbridge.workspace.skill_model_route import request_evaluation_origin
from agentbridge.workspace.telegram_pilot_links import TelegramPilotLinks
from tests.support.nanobot_sdk_probe import MODEL, model_server
from tests.test_workspace import _create_account
from validation_plan import test_environment

VERSION = tomllib.loads((ROOT / "integrations/nanobot-agentbridge/pyproject.toml").read_text())["project"]["version"]


PROPOSAL = {"name": "合成周报", "description": "从提供的文字生成周报",
            "selection": {"use_when": "整理周报", "not_for": "审批业务", "output": "完成事项和待办"},
            "instructions": "只按输入归纳，缺少依据则标记未知。"}
SAMPLE = "合成样本：测试功能已完成。"


class Model:
    def __init__(self):
        self.failures = []
        self.samples = 0
        self.evaluations = 0
        self.refuse = False

    def reply(self, body):
        if not body.get("tools"):
            assert [m["role"] for m in body["messages"]] == ["system", "user"]
            assert body["messages"][1]["content"] == SAMPLE
            system = body["messages"][0]["content"]
            if "草稿模式 use" in system:
                assert "SKILL.md" in system
                self.samples += 1
            else:
                assert "仅处理合成文字" in system
                self.evaluations += 1
            if self.refuse:
                return None, {"id": "refused", "type": "function",
                              "function": {"name": "oa_submit", "arguments": "{}"}}
            return "合成完成事项。", None
        names = [t["function"]["name"] for t in body["tools"]]
        tool_messages = [item for item in body["messages"] if item["role"] == "tool"]
        if tool_messages:
            assert "draft_saved" in str(body["messages"])
            if len(tool_messages) == 1:
                return None, {"id": "stale", "type": "function",
                              "function": {"name": "mcp_ab_oa_session_status", "arguments": "{}"}}
            assert "not found" in str(tool_messages[-1])
            return "个人草稿已保存。", None
        assert set(names) == {DraftTool.name, "mcp_ab_oa_session_status"}
        return None, {"id": "save", "type": "function", "function": {"name": DraftTool.name,
            "arguments": json.dumps({"action": "save", "data": {"proposal": PROPOSAL}}, ensure_ascii=False)}}


class Session:
    def __init__(self, service, subject, identity, links, context):
        self.service = service
        self.subject = subject
        self.identity = identity
        self.links = links
        self.context = context
        self.paired = True
        self.actions = []

    async def list_tools(self, cursor=None):
        return SimpleNamespace(tools=[Definition(name=name, inputSchema={"type": "object"}) for name in (AUTHORING, "oa_session_status")], nextCursor=None)

    async def call_tool(self, name, arguments, *, meta):
        if name == "agentbridge_host_identity_profile":
            sender = "501" if self.subject == "alice" else "502"
            expected = {"botId": "8001", "senderId": sender}
            assert meta["io.agentbridge/telegram-identity"] == expected
            value = {"host": {"hostInstanceId": "office"}, "identity": {"userSubject": self.subject},
                     "telegramIdentityVerified": self.paired and self.links.verified(
                         self.subject, "office", "8001", sender,
                         token_id=self.identity["token_id"], protocol=2)}
        else:
            assert name == AUTHORING
            self.actions.append(arguments["action"])
            origin = request_evaluation_origin(self.service,
                {"user_subject": self.subject, "token_id": self.identity["token_id"]},
                self.context, meta) if arguments["action"] == "evaluate" else None
            value = self.service.skill_authoring.dispatch(self.subject, arguments["action"],
                arguments["data"], telegram_origin=origin)
        return SimpleNamespace(isError=False, structuredContent=value)


async def noop(*args):
    pass


def prepare_routes(service, home):
    """Real central personal bindings and private pairing; no downstream grants."""
    directory = service.workspace.hosts
    directory.save_instance("office", host_type="nanobot", display_name="Synthetic NanoBot",
        route_ref="office", adapter_version=VERSION, state="enabled", subjects=["alice", "bob"],
        expected_revision=0, actor="probe", reason="isolated private evaluation")
    routes = home / "nano-routes.json"
    routes.write_text(json.dumps({"routes": {"office": {
        "instanceId": "office", "adapterVersion": VERSION,
        "subjects": {subject: subject + "-credential" for subject in ("alice", "bob")},
        "telegram": {"botId": "8001", "username": "synthetic_probe_bot"},
    }}}))
    routes.chmod(0o600)
    os.environ["AGENTBRIDGE_NANOBOT_ROUTES_FILE"] = str(routes)
    store = McpIdentityTokenStore(service.db_path)
    links = TelegramPilotLinks(service)
    profile = json.loads((ROOT / "schemas/agent-host/v1/test-vectors.json").read_text())["profiles"][0]["value"]
    accounts, identities, sources = {}, {}, {}
    with service.workspace._connect() as db:
        db.execute("INSERT OR REPLACE INTO agent_host_compatibility VALUES (?,?,?,?,?,?)",
                   ("nanobot", VERSION, "L3", "fixture", "fixture", "now"))
    for subject, sender in (("alice", "501"), ("bob", "502")):
        accounts[subject] = _create_account(service, user_subject=subject, username=subject,
            endpoint_key="probe:web:" + subject, client_type="web")
        account_id = accounts[subject]["account_id"]
        identities[subject] = store.issue(user_subject=subject, expected_principal_ref=subject,
            ttl_seconds=600, label="workspace-nanobot:office:" + subject + "-credential")
        token_id = identities[subject]["token_id"]
        endpoint, _ = service.tasks.ensure_endpoint(user_subject=subject, token_id=token_id,
            agent_host="nanobot", endpoint_key="workspace:office:" + subject, client_type="web",
            external_subject=account_id, account_id=account_id, conversation_ref="nano-web-" + subject)
        directory.bind(account_id, "office", endpoint_id=endpoint["endpoint_id"],
                       credential_ref=subject + "-credential")
        assert service.negotiate_host(user_subject=subject, token_id=token_id, profile={
            **profile, "hostInstanceId": "office", "implementation": {"name": "nanobot", "version": VERSION},
        })["acceptedLevel"] == "L3"
        challenge = links.begin(account_id, "office", "8001")
        proof = links.present(subject, "office", "8001", sender, challenge["code"])
        links.confirm(account_id, "office", "8001", challenge["challenge_id"], proof)
        sources[subject] = links.ensure_endpoint(subject, token_id, "office", "8001", sender)
        choices = directory.choices(account_id)
        directory.set_default(account_id, LEGACY_INSTANCE_ID, expected_revision=choices["revision"])
        assert directory.choices(account_id)["default_instance_id"] == LEGACY_INSTANCE_ID
    return accounts, identities, sources, links


async def run_private_flow(service, app, config, model, identities, sources, links):
    def user(subject, sender):
        source = sources[subject]
        req = {"subject": subject, "instance": "office", "endpointKey": "telegram:8001:" + sender,
               "endpoint": source["endpointId"], "conversation": source["conversationRef"],
               "pairingRef": source["pairingRef"], "runId": str(uuid4()), "controlledPrepares": {}}
        meta = {"version": "1", "agentHost": "nanobot", "hostInstanceId": "office", "hostVersion": VERSION}
        session = Session(service, subject, identities[subject], links, meta)
        ctx = SimpleNamespace(session=session, host_meta=meta, finish_confirmed_read=noop)
        skill = SkillRun(session, noop)
        return req, ctx, skill, DraftTool(config, req, ctx, skill)
    req, ctx, skill, alice = user("alice", "501")
    _, _, _, bob = user("bob", "502")
    answer = await run_readonly(config, ctx.session, Conversation("alice", req["endpoint"], req["conversation"]),
        "把归纳周报的方法存为个人助手。", noop, channel="telegram", coordinator_tool=(req, ctx),
        skill_run=skill, allowed_tools=[AUTHORING, "oa_session_status"])
    assert "保存" in answer
    async def call(action, data):
        return json.loads(await alice.execute(action=action, data=data))
    draft, = (await call("list", {}))["items"]
    target = {"draft_id": draft["draft_id"], "expected_revision": draft["revision"]}
    assert draft["revision"] == 1
    assert (await call("save", {"proposal": PROPOSAL}))["draft_id"] == draft["draft_id"]
    assert (await bob.execute(action="get", data={"draft_id": draft["draft_id"]})).is_error
    assert (await bob.execute(action="list", data={})) == '{"items": []}'
    assert (await alice.execute(action="test_result", data={"test_id": "invented", "output": "伪造"})).is_error
    base = {**target, "reason": "本人使用", "expected_report_job_id": None}
    assert not alice.validate_params({"action": "submit", "data": base})
    assert (await alice.execute(action="submit", data=base)).is_error
    sample = {**target, "profile": "use", "prompt": SAMPLE}
    original = await call("sample", sample)
    assert original["output"] == "合成完成事项。"
    assert (await call("sample", sample))["test_id"] == original["test_id"] and model.samples == 1
    case = {"profile": "use", "kind": "output", "prompt": SAMPLE, "contains": ["完成"]}
    job = await call("evaluate", {**target, "cases": [case]})
    assert job["state"] == "queued"
    bench = service.skill_authoring.workbench
    while await asyncio.to_thread(bench.run_once, None, bound_completion=app._bound_skill_completion):
        pass
    completed = await call("jobs", {"job_id": job["job_id"]})
    assert completed["state"] == "succeeded", completed.get("error")
    expected_origin = {"channel": "telegram", "host": "nanobot", "instance": "office"}
    assert completed["model_origin"] == completed["result"]["model_origin"] == expected_origin
    assert len(completed["result"]["rows"]) == model.evaluations == 2
    assert all(row["model_origin"] == expected_origin and row["model"] == MODEL
               for row in completed["result"]["rows"])
    inspection = await call("inspect", {"draft_id": draft["draft_id"]})
    assert inspection["publication_evidence"]["report_job_id"] == job["job_id"]
    assert (await alice.execute(action="submit", data=base)).is_error
    assert (await alice.execute(action="submit", data={**base, "audience": ["bob"]})).is_error
    submitted = await call("submit", {**base, "expected_report_job_id": job["job_id"]})
    assert submitted["status"] == "submitted" and submitted["published"] is False
    assert (await call("submit", {**base, "expected_report_job_id": job["job_id"]})) == submitted
    assert service.skill_authoring.review_detail(submitted["request_id"])["audience"] == ["alice"]
    assert not skill_catalog(service, "alice")["items"]
    updated = await call("save", {**target, "proposal": {**PROPOSAL, "name": "修订后的周报"}})
    assert updated["revision"] == 2
    assert (await alice.execute(action="sample", data=sample)).is_error
    model.refuse = True
    assert (await alice.execute(action="sample", data={**sample, "expected_revision": 2})).is_error
    detail = service.skill_authoring.get("alice", draft["draft_id"])
    assert not detail["tested_profiles"]
    count = len(ctx.session.actions)
    ctx.session.paired = False
    assert (await alice.execute(action="list", data={})).is_error
    ctx.session.paired = True
    skill.pending = True
    assert (await alice.execute(action="list", data={})).is_error
    assert len(ctx.session.actions) == count and "decide" not in ctx.session.actions
    assert model.samples == 2


async def run(home, config, model):
    service = CentralCapabilityService(home=home / "central", base_url="http://127.0.0.1:1")
    previous = os.environ.get("AGENTBRIDGE_NANOBOT_ROUTES_FILE")
    app = None
    try:
        accounts, identities, sources, links = prepare_routes(service, home)

        class TextModel:
            def skill_completion(self, binding, system, prompt):
                assert binding["host_type"] == "nanobot" and binding["instance_id"] == "office"
                assert binding["user_subject"] == "alice" and binding["credential_ref"] == "alice-credential"
                assert binding["endpoint_id"] == sources["alice"]["workspaceEndpointId"]
                # Called from the background worker thread, using the real
                # provider against this probe's loopback two-message endpoint.
                return asyncio.run(provider_completion(config.model_copy(deep=True), system, prompt))

        app = WorkspaceApplication(service=service, gateway=None, host_routes={"office": TextModel()})
        assert all(app.hosts.choices(account["account_id"])["default_instance_id"] == LEGACY_INSTANCE_ID
                   for account in accounts.values())
        await run_private_flow(service, app, config, model, identities, sources, links)
    finally:
        if app:
            app.close()
        if previous is None:
            os.environ.pop("AGENTBRIDGE_NANOBOT_ROUTES_FILE", None)
        else:
            os.environ["AGENTBRIDGE_NANOBOT_ROUTES_FILE"] = previous


def main():
    with test_environment() as env, tempfile.TemporaryDirectory() as temp:
        os.environ["AGENTBRIDGE_SESSION_KEY_FILE"] = env["AGENTBRIDGE_SESSION_KEY_FILE"]
        home = Path(temp)
        model = Model()
        http = model_server(model)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        try:
            api = {"preferredApi": "chat_completions", "supportedApis": ["chat_completions"]}
            set_config_path(home / "config.json")
            config = Config.model_validate({"providers": {"custom": {"apiKey": "synthetic", "api": api,
                    "apiBase": f"http://127.0.0.1:{http.server_port}/v1"}},
                "agents": {"defaults": {"model": MODEL, "provider": "custom", "api": api, "workspace": str(home / "sdk")}}})
            config.bind_source_path(home / "config.json")
            asyncio.run(run(home, config, model))
            assert not model.failures
        finally:
            http.shutdown()
            http.server_close()
    print("Telegram SDK draft creation, isolated samples/evaluation, owner isolation, review and replay passed.")


if __name__ == "__main__":
    main()
