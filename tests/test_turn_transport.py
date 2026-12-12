"""Read recovery requires the same original endpoint, task and conversation."""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"))
from nanobot_agentbridge.task_context import TaskContext
from nanobot_agentbridge.turn_transport import TracedSession, WorkerFailure, category


@pytest.mark.parametrize("host", ["nanobot", "pi"])
@pytest.mark.parametrize("change", [
    None, "wrong_task", "subject", "origin", "other_channel", "conversation", "host", "waiting",
    "not_finished", "operation", "interaction", "plan", "batch", "lost_snapshot", "denied", "cancel",
])
def test_lost_finish_ack_never_replays_and_only_recovers_original_read(tmp_path, host, change, caplog):
    request = dict(userDir=str(tmp_path), runId="run", endpoint="original", endpointKey="local",
                   conversation="conv", subject="owner")
    task = dict(taskId="t", userSubject="owner", originEndpointId="original", activeConversationRef="conv",
                agentHost=host, finishedAt="2026-01-01", status="succeeded", currentInteractionId=None,
                currentOperationId=None)
    state = dict(schemaVersion="agentbridge.host-task-snapshot.v1", status="succeeded", task=task,
                 endpoint={"endpointId":"original"}, interaction=None, plan=None)
    key = dict(wrong_task="taskId", subject="userSubject", origin="originEndpointId", host="agentHost",
               waiting="status", conversation="activeConversationRef", operation="currentOperationId",
               interaction="currentInteractionId").get(change)
    if key:
        task[key] = "different"
    if change == "other_channel":
        state["endpoint"]["endpointId"] = "another"
    if change == "not_finished":
        task["finishedAt"] = None
    if change in ("plan", "batch"):
        state["plan" if change == "plan" else "batchVerification"] = {"state":"pending"}
    calls = []

    async def invoke(name, args, meta):
        calls.append(name)
        assert args["task_id"] == "t"
        if name == "agentbridge_host_task_finish":
            if change == "cancel":
                raise asyncio.CancelledError
            if change == "denied":
                raise PermissionError("private-error")
            raise httpx.ReadTimeout("private-error")
        assert name == "agentbridge_host_task_snapshot" and args["endpoint_key"] == "local"
        assert meta == {"host":"original"}
        if change == "lost_snapshot":
            raise ConnectionError("private-error")
        return SimpleNamespace(structuredContent=state, isError=False)

    session = TracedSession(SimpleNamespace(call_tool=invoke),host)
    context = TaskContext(session, request, {"host":"original"}, host_type=host)
    context.meta = {"io.agentbridge/task":{"taskId":"t","endpointId":"original",
                    "hostRunId":"run","conversationRef":"conv"}}
    context.read_outcome = "succeeded"
    if change is None:
        asyncio.run(context.finish_confirmed_read())
    else:
        error = {"cancel":asyncio.CancelledError,"denied":PermissionError}.get(change,httpx.ReadTimeout)
        with pytest.raises(error):
            asyncio.run(context.finish_confirmed_read())
    assert calls == ["agentbridge_host_task_finish"] + (
        [] if change in {"denied","cancel"} else ["agentbridge_host_task_snapshot"])
    assert "private-error" not in caplog.text and "stage=finish" in caplog.text


def test_interrupt_diagnostics_are_fixed_categories():
    assert category(ExceptionGroup("sensitive", [ConnectionError("secret")])) == "transport"
    assert category(asyncio.CancelledError()) == "cancelled"
    assert WorkerFailure("secret").category == "other"
    assert WorkerFailure("timeout", "secret").stage == "worker"
    assert WorkerFailure("timeout", "lease").stage == "lease"
    assert "secret" not in str(WorkerFailure("secret"))
