"""Exercise the same per-subject lock, subprocess frames and durable run receipts as Workspace."""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from tests.test_nanobot_credential_timeout_and_task_meta import nanobot_modules as nanobot_modules

ROOT = Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"
sys.path.insert(0, str(ROOT))
from nanobot_agentbridge import worker_library
from nanobot_agentbridge.runs import RunCoordinator
from nanobot_agentbridge.turn_transport import WorkerFailure


@pytest.fixture
def host(tmp_path, monkeypatch, nanobot_modules):
    # The parent need not import the SDK to test the subprocess boundary.
    monkeypatch.setitem(sys.modules, "nanobot_agentbridge.worker", SimpleNamespace(channel_for=lambda _: "workspace"))
    from importlib.util import module_from_spec, spec_from_file_location
    spec = spec_from_file_location("nanobot_agentbridge._parent_test", ROOT / "nanobot_agentbridge/server.py")
    parent = module_from_spec(spec)
    spec.loader.exec_module(parent)
    monkeypatch.setattr(worker_library, "release_library", lambda _: tmp_path)
    monkeypatch.setattr(worker_library, "BOOTSTRAP", """
import json, sys, time
p = json.load(sys.stdin)
for stage in ('mcp_init', 'central_check', 'model_request', 'model_sent'):
    print(json.dumps(dict(kind='trace', stage=stage)), flush=True)
if p['message'] == 'stall':
    time.sleep(10)
print(json.dumps(dict(kind='trace', stage='model_first_packet')), flush=True)
print(json.dumps(dict(kind='final', text=p['message'])), flush=True)
""")
    obj = object.__new__(parent.Host)
    obj.runs = RunCoordinator(tmp_path / "runs")
    obj.subject_locks = {s: asyncio.Lock() for s in ("a", "b")}
    obj.worker_payload = lambda record, run_id: dict(userDir=str(tmp_path))
    obj.worker_environment = lambda _: {}
    obj.coordinator = None
    obj.input_monitors = {}
    try:
        yield obj, parent
    finally:
        asyncio.run(obj.runs.close())


async def _execute(obj, subject, message, key):
    return await obj._execute_worker(dict(user_subject=subject), key, message, lambda _: None,
                                     trial=None, request_key=key, media=[])


def test_lock_wait_cannot_start_a_fresh_worker_after_deadline(host, monkeypatch):
    obj, parent = host
    monkeypatch.setattr(parent, "RUN_BUDGET_SECONDS", .05, raising=False)

    async def exercise():
        async with obj.subject_locks["a"]:
            with pytest.raises(WorkerFailure) as failure:
                await asyncio.wait_for(_execute(obj, "a", "queued", "run-a"), .5)
        assert (failure.value.stage, failure.value.category) == ("subject_lock", "timeout")

    asyncio.run(exercise())


def test_stall_before_first_packet_is_unknown_not_completed(host, monkeypatch, caplog):
    obj, parent = host
    monkeypatch.setattr(parent, "RUN_BUDGET_SECONDS", .45, raising=False)

    async def exercise():
        binding = dict(subject="a", endpoint="web-a", conversation="origin")
        run = obj.runs.accept(**binding, request_key="one", payload_digest="x",
                              execute=lambda key, emit: _execute(obj, "a", "stall", key))
        key = run["run_id"]
        await asyncio.wait_for(obj.runs._tasks[key], 2)
        diag = obj.runs.diagnostic(key, **binding)
        assert diag["failureStage"] == "model_sent" and diag["failureCategory"] == "timeout"
        assert diag["terminalState"] == "unknown" and diag["recoveryAllowed"] == "reconcile_only"
        assert [e["kind"] for e in obj.runs.events(key, **binding)] == ["accepted", "unknown"]

    asyncio.run(exercise())
    assert "stall" not in caplog.text and "model_sent" in caplog.text and "elapsed_ms" in caplog.text


def test_three_serial_and_concurrent_pairs_have_independent_receipts(host):
    obj, _ = host

    async def exercise():
        async def first(subject, nonce):
            binding = dict(subject=subject, endpoint="web-" + subject, conversation="chat-" + subject)
            receipt = obj.runs.accept(**binding, request_key=nonce, payload_digest=nonce,
                                      execute=lambda key, emit: _execute(obj, subject, nonce, key))
            key = receipt["run_id"]
            assert receipt["state"] == "accepted"
            await obj.runs._tasks[key]
            assert obj.runs.snapshot(key, **binding)["answer"] == nonce
            assert [e["kind"] for e in obj.runs.events(key, **binding)] == ["accepted", "completed"]
            stages = [s["stage"] for s in obj.runs.diagnostic(key, **binding)["steps"]]
            assert stages.index("model_sent") < stages.index("model_first_packet") < stages.index("worker_exit")
            return key

        keys = []
        for i in range(3):
            for owner in "ab":
                keys.append(await first(owner, f"single-{i}-{owner}"))
            keys.extend(await asyncio.gather(*(first(s, f"pair-{i}-{s}") for s in "ab")))
        assert len(set(keys)) == 12

    asyncio.run(exercise())
