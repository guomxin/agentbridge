"""An original, pending, private work-log form can release both Python host waits."""

import asyncio
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
for host in ("nanobot", "pi"):
    sys.path.insert(0, str(ROOT / "integrations" / (host + "-agentbridge")))
from nanobot_agentbridge import pending_input
from pi_agentbridge.coordinator import Coordinator

PIN = dict(skill_id="oa-work-log", profile="fill", binding_id="binding", prepare="taihua.work_log.create.prepare")
INTERACTION = "synthetic-input-001"


@pytest.fixture
def original(tmp_path):
    with sqlite3.connect(tmp_path / "coordinated-private.sqlite3") as db:
        db.executescript("""
            CREATE TABLE coordinated(run,endpoint,central_task,kind,interaction,phase);
            CREATE TABLE card_versions(run,interaction,revision);
            CREATE TABLE write_plan_scope(run,plan);
            CREATE TABLE coordinated_skill_scope(run,skill_json);
            INSERT INTO write_plan_scope VALUES ('run','plan');
            INSERT INTO coordinated VALUES ('run','endpoint','task','business_input','synthetic-input-001','waiting');
            INSERT INTO card_versions VALUES ('run','synthetic-input-001',2);
        """)
        db.execute("INSERT INTO coordinated_skill_scope VALUES ('run',?)", (json.dumps(PIN),))
    return dict(userDir=str(tmp_path), endpoint="endpoint", endpointKey="workspace:host:owner",
                subject="owner", conversation="conversation", runId="run", task={"taskId":"task"},
                skillPin=PIN, trustedCardOrigins=["https://example.invalid"])


def snapshot(host="nanobot"):
    return dict(
        endpoint={"endpointId":"endpoint"},
        task=dict(taskId="task", userSubject="owner", agentHost=host, originEndpointId="endpoint",
                  activeConversationRef="conversation", status="waiting_user", currentInteractionId=INTERACTION),
        plan=dict(planId="plan", taskId="task", state="waiting_user", currentStepKey="sink", steps=[
            dict(stepKey="sink", capabilityName=PIN["prepare"], state="waiting_user", interactionId=INTERACTION)]),
        interaction=dict(schemaVersion="agentbridge.interaction.v1", interactionId=INTERACTION, taskId="task",
                         type="business_input", state="pending", expiresAt="2099-08-30T10:00:00Z",
                         presentation=dict(owner="agentbridge", modelMustNotCollectValues=True, url="https://example.invalid/input")),
    )


@pytest.mark.parametrize("section,field,other", [
    ("task","userSubject","other"), ("task","agentHost","other"), ("task","originEndpointId","other"),
    ("task","activeConversationRef","other"), ("task","currentInteractionId","other"),
    ("task","status","succeeded"), ("endpoint","endpointId","other"), ("plan","planId","other"),
    ("plan","taskId","other"), ("plan","state","succeeded"), ("plan","currentStepKey","other"),
    ("interaction","type","credential"), ("interaction","state","processing"), ("interaction","taskId","other"),
    ("interaction","expiresAt","2020-08-30T10:00:00Z"), ("interaction","presentation",{}),
])
def test_no_handoff_from_other_or_nonpending_source(original, section, field, other):
    async def call(name, args, meta):
        assert name == "agentbridge_host_task_snapshot"
        data = snapshot()
        data[section][field] = other
        return SimpleNamespace(isError=False, structuredContent=data)

    assert asyncio.run(pending_input.verified_input(original, SimpleNamespace(call_tool=call), {})) is None


def test_private_presentation_must_still_be_the_original_after_the_read(original):
    async def call(name, args, meta):
        with sqlite3.connect(Path(original["userDir"]) / "coordinated-private.sqlite3") as db:
            db.execute("UPDATE coordinated SET phase='resuming'")
        return SimpleNamespace(isError=False, structuredContent=snapshot())
    assert asyncio.run(pending_input.verified_input(original, SimpleNamespace(call_tool=call), {})) is None


def test_telegram_waits_for_native_presentation_of_the_same_interaction(original,tmp_path):
    original["endpointKey"]="telegram:100:200"
    assert not pending_input.original_input(original)
    with sqlite3.connect(tmp_path / "native-card-sources.sqlite3") as db:
        db.execute("CREATE TABLE native_card_sources(run,task,interaction,kind)")
        db.execute("INSERT INTO native_card_sources VALUES('run','task','other','business_input')")
    assert not pending_input.original_input(original)
    with sqlite3.connect(tmp_path / "native-card-sources.sqlite3") as db:
        db.execute("UPDATE native_card_sources SET interaction=?", (INTERACTION,))
    item = pending_input.original_input(original)
    assert item == ("task", INTERACTION, 2, "plan")
    assert pending_input.input_proof(original, item) != pending_input.input_proof({**original, "runId":"next"}, item)


@pytest.mark.parametrize("end", ["verified", "unknown", "shutdown"])
def test_pi_dispatch_keeps_one_original_coordinator_without_a_card_click(original, tmp_path, end):
    async def exercise():
        program=tmp_path / "coordinator"
        program.touch(mode=0o700)
        record={"endpoint_key":original["endpointKey"], "endpoint_id":original["endpoint"]}
        host=SimpleNamespace(spec={"coordinatorProgram":str(program), "trustedCardOrigins":original["trustedCardOrigins"]},
                             worker_payload=lambda record, run:{**original, "hostType":"pi"})
        coordinator=Coordinator(host)
        release=asyncio.Event()
        starts=[]
        async def invoke(request):
            starts.append(request["runId"])
            await release.wait()
            return end
        async def get():
            return {"io.agentbridge/task":original["task"]}
        async def call(name, args, meta):
            assert name=="agentbridge_host_task_snapshot"
            return SimpleNamespace(isError=False, structuredContent=snapshot("pi"))
        coordinator.invoke=invoke
        central=SimpleNamespace(level="L3", governed={"prepare"}, governed_result=None, task_context=SimpleNamespace(get=get),
                                session=SimpleNamespace(call_tool=call), meta={})
        async def submit(arguments):
            return await coordinator.dispatch(central, record, "run", "prepare", arguments, plan=True, skill_pin=PIN)
        assert await asyncio.wait_for(submit({}),1)=="waiting"
        worker=coordinator.monitors["run"]
        assert not worker.done() and starts==["run"]
        assert await submit({})=="waiting"
        assert await submit({"changed":True})=="conflict"
        if end=="shutdown":
            await coordinator.close()
            assert worker.cancelled()
        else:
            release.set()
            assert await worker==end
            await asyncio.sleep(0)
        assert not coordinator.monitors and starts==["run"]
    asyncio.run(exercise())
