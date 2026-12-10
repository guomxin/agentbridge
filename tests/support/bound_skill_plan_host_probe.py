"""Actual host paths, isolated central, identical synthetic OA sources; stop at input card.

No production credentials, model API, authorization decision or business commit is used.
The model deterministically follows the published skill and catalog contracts, so this
checks host transport and delivery rather than natural-language model selection quality.
"""
import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import socket
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from tests.support.business_draft_acceptance import OWNER
from tests.support.pi_governed_probe import MatrixCentral, ORIGIN, exercise
from tests.support.pi_sdk_probe import ROOT, private
from tests.test_plan_write_boundaries import PlanWriteBoundaryTests

DAY = "2026-08-30"
TITLES = ("棉杉送检单", "水杉验收单")


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def proposal(mode):
    steps = [
        {"stepKey": "done", "kind": "capability", "capabilityName": "oa.workflow.done.list", "arguments": {"limit": 100}},
        {"stepKey": "sent", "kind": "capability", "capabilityName": "oa.workflow.sent.list", "arguments": {"limit": 100}},
        {"stepKey": "merge", "kind": "transform", "transformName": "merge_work_items.v1", "dependsOn": ["done", "sent"],
         "bindings": {"sources": {"mode": "many", "items": [{"step": "done", "pointer": ""}, {"step": "sent", "pointer": ""}]}}},
        {"stepKey": "draft", "kind": "transform", "transformName": "work_items_to_log_draft.v2", "dependsOn": ["merge"],
         "bindings": {"bundle": {"mode": "single", "step": "merge", "pointer": ""}}},
    ]
    if mode == "fill":
        steps.append({"stepKey": "write", "kind": "capability", "capabilityName": "taihua.work_log.create.prepare",
                      "dependsOn": ["draft"], "arguments": {"log_date": DAY, "hours": 1},
                      "bindings": {"content": {"mode": "single", "step": "draft", "pointer": "/draft"}}})
    return {"schema_version": "agentbridge.task-plan.proposal.v2", "goal": "按合成 OA 已办和已发整理本人工作日志" + mode,
            "constraints": {"temporal": {"kind": "absolute_range", "start": DAY, "end": DAY}}, "steps": steps}


def sequence(mode, version, *, reject_first=False):
    items = [("agentbridge_skill_catalog", {}),
             ("agentbridge_skill_get", {"skill_id": "oa-work-log", "profile": mode, "expected_version": version}),
             ("agentbridge_skill_catalog", {}),
             ("agentbridge_task_plan_catalog", {})]
    for step in proposal(mode)["steps"]:
        name = step.get("capabilityName") or step["transformName"]
        for section in ("input", "output", "planning"):
            items.append(("agentbridge_task_plan_catalog", {"view": "detail", "kind": step["kind"], "name": name, "section": section}))
    if reject_first:
        invalid = proposal(mode)
        invalid["steps"][2]["arguments"] = {"not_a_contract_argument": True}
        items.append(("agentbridge_task_plan_prepare", invalid))
    return items + [("agentbridge_task_plan_prepare", proposal(mode))]


class Model:
    def __init__(self, central, mode, prefix="", *, reject_first=False):
        self.mode, self.prefix = mode, prefix
        self.actions = sequence(mode, central.service.skills.current("oa-work-log")["manifest"]["version"], reject_first=reject_first)
        self.reject_first, self.rejections = reject_first, 0
        self.failures, self.calls, self.receipts = [], [], []

    def reply(self, data):
        serialized = json.dumps(data, ensure_ascii=False)
        assert ORIGIN not in serialized and "/flow/" not in serialized and "Bearer " not in serialized
        names = {tool["function"]["name"] for tool in data.get("tools", [])}
        assert not any(name.endswith(("_commit", "_save_draft", "_resume")) for name in names)
        history = [m for m in data["messages"] if m["role"] == "tool"]
        if history:
            self.receipts.append(str(history[-1]["content"]))
            try:
                last = json.loads(history[-1]["content"])
            except ValueError as error:
                raise AssertionError((self.actions[len(history) - 1], str(history[-1]["content"])[:400])) from error
            if last.get("status") == "rejected":
                assert self.reject_first and not self.rejections and last.get("planAccepted") is False and last.get("retryAllowed") is True, last
                self.rejections += 1
            else:
                assert last.get("status") not in {"failed", "unknown"} and not last.get("error"), last
        if len(history) >= len(self.actions):
            assert self.mode == "preview", "fill must stop at the private input card"
            public = json.loads(history[-1]["content"])
            draft = public["result"]["draft"]
            assert public["计划状态"] == "succeeded" and all(title in draft for title in TITLES)
            return draft, None
        name, params = self.actions[len(history)]
        assert self.prefix + name in names, name
        if len(history) >= 2:
            assert (self.prefix + "taihua_work_log_create_prepare" in names) == (self.mode == "fill")
        self.calls.append(name)
        return None, {"id": "plan-host-" + str(len(history)), "type": "function", "function": {
            "name": self.prefix + name, "arguments": json.dumps(params, ensure_ascii=False)}}


class Evidence:
    def __init__(self, central):
        self.central, self.service, self.reads = central, central.service, []

    def source(self, name, worker, arguments):
        if name not in ("oa.workflow.done.list", "oa.workflow.sent.list"):
            return self.original_read(name, worker, arguments)
        value = PlanWriteBoundaryTests.read(SimpleNamespace(read_calls=0), name, worker, arguments)
        value["items"][0]["title"] = TITLES[0 if ".done." in name else 1]
        self.reads.append({"capability": name, "arguments": arguments, "sourceHash": digest(value)})
        return value

    def setup(self):
        settings = self.service.skills.config("user:" + OWNER)
        self.service.skills.save("user:" + OWNER, {"oa-work-log": {"profiles": ["preview", "fill"]}},
                                expected_revision=settings["revision"], actor="fixture", reason="isolated same-source plan acceptance")
        self.original_read = self.service.adapter.invoke_capability
        return patch.object(self.service.adapter, "invoke_capability", self.source)

    def finish(self, host, mode, *, answer="", card=False, calls=(), rejections=0):
        service = self.service
        with closing(sqlite3.connect(service.db_path)) as db:
            plans = db.execute("SELECT plan_id,state,result_projection_json FROM task_plans WHERE user_subject=?", (OWNER,)).fetchall()
            fields = db.execute("SELECT capability_name,state,submitted_at,consumed_at,schema_json FROM field_submissions WHERE user_subject=?", (OWNER,)).fetchall()
            authorizations = db.execute("SELECT COUNT(*) FROM write_authorizations WHERE user_subject=?", (OWNER,)).fetchone()[0]
            operations = db.execute("SELECT capability_name,status FROM operations WHERE user_subject=?", (OWNER,)).fetchall()
            loads = [json.loads(r[0]) for r in db.execute("SELECT payload_json FROM skill_load_events WHERE user_subject=?", (OWNER,))]
        assert len(plans) == 1
        plan = service.task_plans.get(plans[0][0], user_subject=OWNER)
        assert [s["state"] for s in plan["steps"][:4]] == ["succeeded"] * 4
        assert [(e["skill_id"], e["profile"], e["loaded_resources"]) for e in loads if e["status"] == "succeeded"] == [("oa-work-log", mode, ["SKILL.md"])]
        assert len(self.reads) == 2 and authorizations == 0 and not self.central.matrix.matrix["effects"]
        assert not any(name == "taihua.work_log.create" for name, _ in operations)
        if mode == "preview":
            result = json.loads(plans[0][2])["result"]
            draft = result["draft"]
            assert plans[0][1] == "succeeded" and not fields and not card and answer == draft
        else:
            assert plans[0][1] == "waiting_user" and card and len(fields) == 1
            cap, state, submitted, consumed, raw_schema = fields[0]
            assert cap == "taihua.work_log.create.prepare" and state == "pending" and submitted is None and consumed is None
            schema = json.loads(raw_schema)
            draft = next(field["value"] for field in schema["fields"] if field["name"] == "content")
        assert all(title in draft for title in TITLES)
        actions = sequence(mode, service.skills.current("oa-work-log")["manifest"]["version"], reject_first=bool(rejections))
        assert list(calls) == [name for name, _ in actions]
        return {"host": host, "profile": mode, "passed": True, "planState": plans[0][1],
                "stepStates": [s["state"] for s in plan["steps"]], "sourceReads": self.reads, "draftHash": digest(draft),
                "draftDelivered": mode == "preview", "privateInputCardObserved": card,
                "fieldStates": [r[1] for r in fields], "fieldSubmitted": False,
                "authorizations": authorizations, "businessEffects": len(self.central.matrix.matrix["effects"]),
                "operations": operations, "toolCalls": list(calls), "requiredResources": ["SKILL.md"],
                "catalogContracts": [args for name, args in actions if name == "agentbridge_task_plan_catalog"],
                "skillVersion": service.skills.current("oa-work-log")["manifest"]["version"],
                "explicitRejectionsCorrected": rejections,
                "driver": "formal-plugin-proxy" if host == "openclaw-proxy" else "actual-sdk-scripted-loopback-model",
                "syntheticDownstream": True}


class PiScenario:
    def __init__(self, mode, *, reject_first=False):
        self.mode, self.reject_first = mode, reject_first

    def model(self, central):
        return Model(central, self.mode, reject_first=self.reject_first)

    def check(self, central, post, model, accounts):
        evidence = Evidence(central)
        with evidence.setup():
            key = {"binding": accounts["a"], "requestKey": "same-source-" + self.mode}
            accepted = post("accept", **key, message="用 OA 已办和已发生成本人工作日志，模式 " + self.mode + "，任何填写卡出现即停。")
            assert accepted.status_code == 200
            run = accepted.json()["runId"]
            deadline = time.monotonic() + 90
            card = False
            while time.monotonic() < deadline:
                row = post("lookup", **key).json()
                if row.get("hasPrivateCard"):
                    private = post("card", **key, runId=run).json()
                    if private.get("available"):
                        assert self.mode == "fill" and private["kind"] == "business_input"
                        assert private["url"].startswith(ORIGIN + "/")
                        assert post("card", binding=accounts["b"], requestKey=key["requestKey"], runId=run).status_code == 403
                        card = True
                        break
                if row["state"] != "accepted":
                    break
                time.sleep(.1)
            assert not model.failures, (model.failures, model.actions[len(model.calls)-1], model.receipts[-1:])
            assert card or row["state"] == "completed", (row["state"], model.calls, model.receipts[-1:])
            assert model.rejections == int(self.reject_first)
            return evidence.finish("pi-sdk", self.mode, answer=row.get("answer", ""), card=card, calls=model.calls, rejections=model.rejections)


@contextmanager
def isolated_central(directory, host, version):
    import uvicorn
    from agentbridge.mcp.resource_budget import BoundedMcpProtocol
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(64)
        port = listener.getsockname()[1]
        central = MatrixCentral(directory / "central", f"http://127.0.0.1:{port}", port)
        with sqlite3.connect(central.service.db_path) as db:
            db.execute("INSERT OR REPLACE INTO agent_host_compatibility VALUES(?,?, 'L3','same-source-probe','isolated-fixture',CURRENT_TIMESTAMP)", (host, version))
        issued = central.identities.issue(user_subject=OWNER, expected_principal_ref=OWNER,
            label="workspace-nanobot:nanobot-plan-fixture:synthetic-owner" if host == "nanobot" else "same-source-openclaw-fixture")
        token_file = private(directory / "identity.token", issued["token"])
        daemon = uvicorn.Server(uvicorn.Config(central.app, http=BoundedMcpProtocol, ws="none", access_log=False, log_level="error"))
        thread = threading.Thread(target=daemon.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not daemon.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(.05)
            yield central, token_file, issued
        finally:
            daemon.should_exit = True
            thread.join(5)
            central.close()


def openclaw(args):
    with tempfile.TemporaryDirectory(prefix="bound-plan-openclaw-") as tmp:
        directory = Path(tmp)
        with isolated_central(directory, "openclaw", "0.4.142") as (central, token_file, _):
            evidence = Evidence(central)
            with evidence.setup():
                spec = {"endpoint": central.meta["endpoint"], "tokenFile": token_file, "trustedOrigin": ORIGIN,
                        "mode": args.mode, "rejectFirst": args.reject_first, "actions": sequence(args.mode, central.service.skills.current("oa-work-log")["manifest"]["version"], reject_first=args.reject_first)}
                filename = private(directory / "request.json", spec)
                result = subprocess.run([str(args.node), str(ROOT / "tests/support/bound_skill_plan_openclaw_probe.mjs"), filename],
                                        capture_output=True, text=True, timeout=60)
                assert result.returncode == 0, result.stderr
                delivery = json.loads(result.stdout)
                return evidence.finish("openclaw-proxy", args.mode, **delivery)


def nanobot(args):
    from tests.support.adapter_versions import NANOBOT_ADAPTER_VERSION
from tests.support.nanobot_sdk_probe import model_server
    with tempfile.TemporaryDirectory(prefix="bound-plan-nanobot-") as tmp:
        directory = Path(tmp)
        with isolated_central(directory, "nanobot", NANOBOT_ADAPTER_VERSION) as (central, token_file, issued):
            evidence = Evidence(central)
            with evidence.setup():
                instance = "nanobot-plan-fixture"
                account = central.matrix.account["account_id"]
                endpoint_key = f"workspace:{instance}:{account}"
                ep, _ = central.service.tasks.ensure_endpoint(user_subject=OWNER, token_id=issued["token_id"],
                    agent_host="nanobot", endpoint_key=endpoint_key, client_type="web", account_id=account,
                    external_subject=account, conversation_ref=endpoint_key)
                userdir = directory / "user"
                userdir.mkdir(mode=0o700)
                model = Model(central, args.mode, "mcp_ab_", reject_first=args.reject_first)
                server = model_server(model)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                model_config = private(directory / "model.json", {"agents": {"defaults": {
                    "model": "fixture", "provider": "custom", "maxToolIterations": 30}},
                    "providers": {"custom": {"apiBase": f"http://127.0.0.1:{server.server_port}/v1", "apiKey": "fixture"}}})
                coordinator = directory / "coordinator"
                coordinator.write_text("#!" + sys.executable + " -I\nimport sys\nsys.path[:0]=" +
                    repr([str(ROOT / "integrations/reference-host"), str(ROOT)]) +
                    "\nfrom reference_host.bound_coordinator import main\nmain()\n")
                coordinator.chmod(0o700)
                request = {"subject": OWNER, "endpoint": ep["endpoint_id"], "endpointKey": endpoint_key,
                    "conversation": endpoint_key, "runId": "same-source-" + args.mode, "instance": instance,
                    "mcpUrl": central.meta["endpoint"], "tokenFile": token_file, "userDir": str(userdir),
                    "modelConfigFile": model_config, "trustedCardOrigins": [ORIGIN], "caFile": None,
                    "coordinatorProgram": str(coordinator), "enableSkills": True,
                    "message": "用 OA 已办和已发生成本人工作日志，模式 " + args.mode + "，任何填写卡出现即停。"}
                bootstrap = "import runpy,sys;sys.path[:0]=" + repr([str(ROOT / "integrations/nanobot-agentbridge"), str(ROOT)]) + ";runpy.run_module('nanobot_agentbridge.worker',run_name='__main__')"
                outfile = directory / "worker-output.jsonl"
                with outfile.open("w") as output:
                    worker = subprocess.Popen([str(args.engine_python), "-I", "-B", "-c", bootstrap], stdin=subprocess.PIPE,
                        stdout=output, stderr=subprocess.DEVNULL, cwd=userdir, start_new_session=True)
                    try:
                        worker.stdin.write(json.dumps(request).encode())
                        worker.stdin.close()
                        card = False
                        deadline = time.monotonic() + 90
                        while time.monotonic() < deadline:
                            ledger = userdir / "coordinated-private.sqlite3"
                            if ledger.exists():
                                with closing(sqlite3.connect(ledger)) as db:
                                    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                                    found = db.execute("SELECT kind,interaction FROM coordinated WHERE run=?", (request["runId"],)).fetchone() if "coordinated" in tables else None
                                if found and found[0] == "business_input" and found[1]:
                                    assert args.mode == "fill"
                                    card = True
                                    break
                            if worker.poll() is not None:
                                break
                            time.sleep(.1)
                        assert not model.failures, (model.failures, model.calls[-1:], model.receipts[-1:])
                        events = [json.loads(line) for line in outfile.read_text().splitlines() if line.startswith("{")]
                        answer = next((event["text"] for event in events if event.get("kind") == "final"), "")
                        assert card or (worker.poll() == 0 and answer), (worker.poll(), model.calls[-1:], model.receipts[-1:])
                        assert model.rejections == int(args.reject_first)
                        return evidence.finish("nanobot-sdk-worker", args.mode, answer=answer, card=card, calls=model.calls, rejections=model.rejections)
                    finally:
                        if worker.poll() is None:
                            os.killpg(worker.pid, signal.SIGTERM)
                            worker.wait(timeout=10)
                        server.shutdown()
                        server.server_close()
                        thread.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=["pi", "openclaw", "nanobot"], default="pi")
    parser.add_argument("--mode", choices=["preview", "fill"], required=True)
    parser.add_argument("--node", type=Path, required=True)
    parser.add_argument("--sdk-dir", type=Path)
    parser.add_argument("--engine-python", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--reject-first", action="store_true")
    args = parser.parse_args()
    result = openclaw(args) if args.host == "openclaw" else nanobot(args) if args.host == "nanobot" else exercise(args.node, args.sdk_dir, args.engine_python, "same-source", scenario=PiScenario(args.mode, reject_first=args.reject_first))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
