"""Three private hosts run queued text evaluations on their original identity.

Only the final model transport is synthetic. Authoring, immutable queue payloads,
host registration, pairing checks and the production Workspace completion path run.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.workspace.host_instances import LEGACY_INSTANCE_ID
from agentbridge.workspace.skill_model_route import request_evaluation_origin
from agentbridge.workspace.telegram_pilot_links import TelegramPilotLinks
from tests.test_pi_workspace import pi, private_json  # noqa: F401 -- shared fixture
from tests.test_workspace_skill_trial import PROPOSAL


OWNER = "user-a"
HOSTS = {
    "openclaw": (LEGACY_INSTANCE_ID, "openclaw-gateway", "0.4.139"),
    "nanobot": ("nano-office", "nano-office", "0.3.3"),
    "pi": ("pi-office", "pi-office", "0.1.7"),
}


@pytest.fixture(params=tuple(HOSTS))
def route(request, pi, tmp_path, monkeypatch):
    app, service = pi.app, pi.service
    account = pi.accounts["a"]
    identities = McpIdentityTokenStore(service.db_path)
    pi.spec["requiredLevel"] = "L3"
    private_json(pi.route_file, pi.manifest)

    # Every scenario can select either of the other two hosts as its Web default.
    app.hosts.save_instance(
        "nano-office", host_type="nanobot", display_name="NanoBot test instance",
        route_ref="nano-route", adapter_version="0.3.3", state="enabled",
        subjects=[OWNER], expected_revision=0, actor="test", reason="route matrix",
    )
    nano_identity = identities.issue(
        user_subject=OWNER, expected_principal_ref=OWNER,
        label="workspace-nanobot:nano-office:nano-a", ttl_seconds=600,
    )
    nano_web, _ = service.tasks.ensure_endpoint(
        user_subject=OWNER, token_id=nano_identity["token_id"], agent_host="nanobot",
        endpoint_key="workspace:nano-office:test-a", client_type="web",
        external_subject=account["account_id"], account_id=account["account_id"],
        conversation_ref="workspace-nano-conversation-a",
    )
    app.hosts.bind(account["account_id"], "nano-office", endpoint_id=nano_web["endpoint_id"],
                   credential_ref="nano-a")
    nano_routes = tmp_path / "evaluation-nano-routes.json"
    private_json(nano_routes, {"routes": {"nano-route": {
        "instanceId": "nano-office", "adapterVersion": "0.3.3",
        "subjects": {OWNER: "nano-a"},
        "telegram": {"botId": "8001", "username": "synthetic_nano_bot"},
    }}})
    monkeypatch.setenv("AGENTBRIDGE_NANOBOT_ROUTES_FILE", str(nano_routes))

    host = request.param
    instance, registration_instance, version = HOSTS[host]
    profile = json.loads((Path(__file__).parents[1] / "schemas/agent-host/v1/test-vectors.json")
                         .read_text())["profiles"][0]["value"]
    identity = nano_identity if host == "nanobot" else identities.issue(
        user_subject=OWNER, expected_principal_ref=OWNER, ttl_seconds=600,
        label="workspace-pi:pi-office:pi-a" if host == "pi" else "evaluation-openclaw-private",
    )
    context = {"agentHost": host, "hostInstanceId": registration_instance, "hostVersion": version}

    def register(current_identity):
        with service.workspace._connect() as db:
            db.execute("INSERT OR REPLACE INTO agent_host_compatibility VALUES (?,?,?,?,?,?)",
                       (host, version, "L3", "fixture", "fixture", "now"))
        assert service.negotiate_host(user_subject=OWNER, token_id=current_identity["token_id"], profile={
            **profile, "hostInstanceId": registration_instance,
            "implementation": {"name": host, "version": version},
        })["acceptedLevel"] == "L3"

    register(identity)
    links = TelegramPilotLinks(service)
    state = {"identity": identity}

    def pair():
        if host == "openclaw":
            endpoint, _ = service.tasks.ensure_endpoint(
                user_subject=OWNER, token_id=state["identity"]["token_id"], agent_host=host,
                endpoint_key="telegram:default:503", client_type="telegram", external_subject="503",
                conversation_ref="agent:main:telegram:direct:503", account_id="default",
                route={"channel": "telegram", "to": "503", "accountId": "default"},
            )
            state["endpoint_id"] = endpoint["endpoint_id"]
            source = {"endpointKey": endpoint["endpoint_key"], "conversationRef": endpoint["conversation_ref"]}
        else:
            bot, sender = ("8001", "502") if host == "nanobot" else ("8801", "501")
            challenge = links.begin(account["account_id"], instance, bot)
            proof = links.present(OWNER, instance, bot, sender, challenge["code"])
            links.confirm(account["account_id"], instance, bot, challenge["challenge_id"], proof)
            value = links.ensure_endpoint(OWNER, state["identity"]["token_id"], instance, bot, sender)
            state["endpoint_id"] = value["endpointId"]
            source = {key: value[key] for key in ("endpointId", "endpointKey", "conversationRef", "pairingRef")}
        state["source"] = source
        return request_evaluation_origin(service,
            identity={"user_subject": OWNER, "token_id": state["identity"]["token_id"]},
            host_context=context,
            metadata={"io.agentbridge/skill-evaluation-origin": {"channel": "telegram", **source}})

    def revoke():
        if host == "openclaw":
            identities.revoke(state["identity"]["token_id"])
        else:
            links.revoke(account["account_id"], instance, "8001" if host == "nanobot" else "8801")

    def rebind():
        if host == "openclaw":
            state["identity"] = identities.issue(user_subject=OWNER, expected_principal_ref=OWNER,
                ttl_seconds=600, label="evaluation-openclaw-private-replacement")
            register(state["identity"])
        return pair()

    origin = pair()
    draft = service.skill_authoring.save(OWNER, proposal=PROPOSAL, request_key="route-draft")
    data = {"draft_id": draft["draft_id"], "expected_revision": 1,
            "request_key": host + ":draft:" + "0" * 64,
            "cases": [{"profile": "preview", "kind": "output", "prompt": "合成样例",
                       "contains": ["完成"]}], "repeats": 2}
    calls = []
    after_call = [None]

    def response(actual_host, binding, system, prompt):
        calls.append({"host": actual_host, "binding": binding, "prompt": prompt})
        assert system and prompt == "合成样例"
        if after_call[0]:
            after_call[0]()
        return {"text": "完成", "model": "synthetic/" + actual_host,
                "execution": "tool_free_completion"}

    class Gateway:
        def call(self, method, payload, *, timeout_seconds):
            assert method == "agentbridge.skills.complete" and set(payload) == {"system", "prompt"}
            assert timeout_seconds == 100
            return response("openclaw", None, payload["system"], payload["prompt"])

    class PrivateModel:
        def __init__(self, actual_host):
            self.host = actual_host

        def skill_completion(self, binding, system, prompt):
            assert binding["host_type"] == self.host and binding["user_subject"] == OWNER
            assert "telegram_origin" not in binding
            return response(self.host, binding, system, prompt)

    app.gateway = Gateway()
    app.host_routes.update({"nano-route": PrivateModel("nanobot"), "pi-route": PrivateModel("pi")})

    def select(selected):
        current = app.hosts.choices(account["account_id"])
        return app.hosts.set_default(account["account_id"], HOSTS[selected][0], expected_revision=current["revision"])

    def enqueue(payload=None, selected_origin=None):
        return service.skill_authoring.dispatch(OWNER, "evaluate", payload or data,
            telegram_origin=origin if selected_origin is None else selected_origin)

    def run():
        for _ in range(8):
            if not service.skill_authoring.workbench.run_once(None, bound_completion=app._bound_skill_completion):
                break
        else:
            pytest.fail("isolated evaluation did not drain")

    return SimpleNamespace(host=host, instance=instance, app=app, service=service, origin=origin,
        data=data, state=state, context=context, calls=calls, after_call=after_call,
        enqueue=enqueue, run=run, select=select, revoke=revoke, rebind=rebind)


def test_private_evaluation_ignores_reverse_default_and_later_switch(route):
    others = [host for host in HOSTS if host != route.host]
    route.select(others[0])
    job = route.enqueue()
    route.select(others[1])
    assert route.enqueue()["job_id"] == job["job_id"]
    with route.app.store._connect() as db:
        payload = json.loads(db.execute("SELECT payload_json FROM skill_jobs WHERE job_id=?",
                                       (job["job_id"],)).fetchone()[0])
    assert payload["model_route"]["instance_id"] == route.instance
    route.run()
    result = route.service.skill_authoring.workbench.jobs(OWNER, job["job_id"])
    assert result["state"] == "succeeded" and len(route.calls) == 4
    assert {call["host"] for call in route.calls} == {route.host}
    assert {row["model"] for row in result["result"]["rows"]} == {"synthetic/" + route.host}
    assert result["model_origin"] == {"channel": "telegram", "host": route.host, "instance": route.instance}
    assert result["result"]["model_origin"] == result["model_origin"]
    assert all(row["model_origin"] == result["model_origin"] for row in result["result"]["rows"])
    public = json.dumps(result, ensure_ascii=False)
    for private in (route.state["identity"]["token_id"], *route.state["source"].values()):
        assert private not in public


def test_revocation_during_model_call_discards_its_output(route):
    job = route.enqueue()
    route.after_call[0] = route.revoke
    route.run()
    result = route.service.skill_authoring.workbench.jobs(OWNER, job["job_id"])
    assert len(route.calls) == 1
    assert result["state"] == "failed" and result["progress"] == 0 and result["result"] is None


def test_same_sender_rebinding_rejects_old_job_but_accepts_new_origin(route):
    old = route.enqueue()
    route.revoke()
    replacement = route.rebind()
    assert replacement != route.origin
    route.run()
    assert not route.calls
    assert route.service.skill_authoring.workbench.jobs(OWNER, old["job_id"])["state"] == "failed"
    with pytest.raises(PermissionError):
        route.enqueue()
    new = route.enqueue({**route.data, "request_key": route.host + ":draft:" + "1" * 64}, replacement)
    route.run()
    assert route.service.skill_authoring.workbench.jobs(OWNER, new["job_id"])["state"] == "succeeded"
    assert len(route.calls) == 4


def test_foreign_identity_and_malformed_origin_never_enter_queue(route):
    identity = {"user_subject": OWNER, "token_id": route.state["identity"]["token_id"]}
    with pytest.raises(PermissionError):
        request_evaluation_origin(route.service, identity=identity, host_context=route.context, metadata={})
    foreign_draft = route.service.skill_authoring.save("user-b", proposal=PROPOSAL, request_key="foreign-draft")
    for identity, source in (
        ({"user_subject": "user-b", "token_id": route.state["identity"]["token_id"]}, route.state["source"]),
        ({"user_subject": OWNER, "token_id": "foreign-token"}, route.state["source"]),
        ({"user_subject": OWNER, "token_id": route.state["identity"]["token_id"]},
         {**route.state["source"], "conversationRef": "another-private-conversation"}),
    ):
        with pytest.raises(PermissionError):
            foreign = request_evaluation_origin(route.service, identity=identity, host_context=route.context,
                metadata={"io.agentbridge/skill-evaluation-origin": {"channel": "telegram", **source}})
            data = {**route.data, "draft_id": foreign_draft["draft_id"]} if identity["user_subject"] != OWNER else route.data
            route.service.skill_authoring.dispatch(identity["user_subject"], "evaluate", data, telegram_origin=foreign)
    assert route.service.skill_authoring.workbench.jobs(OWNER)["items"] == [] and not route.calls
    assert route.service.skill_authoring.workbench.jobs("user-b")["items"] == []


def test_explicit_workspace_evaluation_keeps_its_original_web_host(route):
    with route.app.store._connect() as db:
        db.execute("BEGIN")
        account = db.execute("SELECT account_id FROM workspace_accounts WHERE user_subject=?", (OWNER,)).fetchone()[0]
        binding = route.app.hosts.resolve(db, account, existing=True, instance_id=route.instance)
    origin = request_evaluation_origin(route.service,
        {"user_subject": OWNER, "token_id": route.state["identity"]["token_id"]}, route.context,
        {"io.agentbridge/skill-evaluation-origin": {"channel": "workspace",
            "endpointKey": binding["endpoint_key"], "conversationRef": binding["session_key"]}})
    route.select(next(host for host in HOSTS if host != route.host))
    job = route.enqueue(selected_origin=origin)
    route.run()
    result = route.service.skill_authoring.workbench.jobs(OWNER, job["job_id"])
    assert result["state"] == "succeeded"
    assert {call["host"] for call in route.calls} == {route.host}
    assert result["model_origin"] == {"channel": "workspace", "host": route.host, "instance": route.instance}


@pytest.mark.parametrize("route", ["openclaw"], indirect=True)
def test_existing_openclaw_private_author_needs_no_workspace_account(route):
    owner = "headless-author"
    identity = McpIdentityTokenStore(route.service.db_path).issue(user_subject=owner,
        expected_principal_ref=owner, ttl_seconds=600, label="headless-private")
    profile = json.loads((Path(__file__).parents[1] / "schemas/agent-host/v1/test-vectors.json")
                         .read_text())["profiles"][0]["value"]
    route.service.negotiate_host(user_subject=owner, token_id=identity["token_id"], profile={
        **profile, "hostInstanceId": "openclaw-gateway",
        "implementation": {"name": "openclaw", "version": HOSTS["openclaw"][2]}})
    endpoint, _ = route.service.tasks.ensure_endpoint(user_subject=owner, token_id=identity["token_id"],
        agent_host="openclaw", endpoint_key="telegram:default:509", client_type="telegram", external_subject="509",
        conversation_ref="agent:main:telegram:direct:509", account_id="default",
        route={"channel": "telegram", "to": "509", "accountId": "default"})
    origin = request_evaluation_origin(route.service, {"user_subject": owner, "token_id": identity["token_id"]},
        route.context, {"io.agentbridge/skill-evaluation-origin": {"channel": "telegram",
            "endpointKey": endpoint["endpoint_key"], "conversationRef": endpoint["conversation_ref"]}})
    draft = route.service.skill_authoring.save(owner, proposal=PROPOSAL, request_key="headless-draft")
    job = route.service.skill_authoring.dispatch(owner, "evaluate", {**route.data, "draft_id": draft["draft_id"]},
                                                telegram_origin=origin)
    route.run()
    assert route.service.skill_authoring.workbench.jobs(owner, job["job_id"])["state"] == "succeeded"
    assert len(route.calls) == 4


@pytest.mark.parametrize("action", ["generate", "evaluate"])
def test_page_selection_is_checked_once_and_pinned_to_workspace_job(route, action):
    from agentbridge.core import conversation_heads
    from agentbridge.workspace.host_instances import HostInstanceConflict
    from agentbridge.workspace.skill_model_route import dispatch_selected

    app = route.app
    authoring = route.service.skill_authoring
    others = [host for host in HOSTS if host != route.host]
    choice = route.select(others[0])
    with app.store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        conversation_heads.activate(db, OWNER, {"fixture": {"channel": "web"}})
    data = dict(route.data) if action == "evaluate" else {"material": "总结一项可复用的方法"}
    data["request_key"] = "manual-" + action
    selection = {"instanceId": route.instance, "expectedRevision": choice["revision"]}
    body = {"action": action, "data": data, "hostSelection": selection}
    with pytest.raises(HostInstanceConflict):
        dispatch_selected(authoring, OWNER, {**body, "hostSelection": {**selection, "expectedRevision": -1}})
    job = dispatch_selected(authoring, OWNER, body)
    assert job["model_origin"] == {"channel": "workspace", "host": route.host, "instance": route.instance}
    route.select(others[1])
    assert dispatch_selected(authoring, OWNER, body)["job_id"] == job["job_id"]
    if action == "evaluate":
        route.run()
        assert {call["host"] for call in route.calls} == {route.host}
    else:
        seen = []

        def model(owner, binding, system, prompt):
            seen.append((owner, binding["instance_id"]))
            return {"text": json.dumps({"kind": "none", "summary": "合成回执"})}

        assert authoring.workbench.run_once(None, bound_completion=model)
        assert seen == [(OWNER, route.instance)]
    assert authoring.workbench.jobs(OWNER, job["job_id"])["state"] == "succeeded"
