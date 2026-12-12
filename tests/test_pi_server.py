"""Pi turn admission and result delivery with synthetic MCP replies."""
import asyncio
from contextlib import asynccontextmanager
from datetime import date
import json
from pathlib import Path
import tomllib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.test_pi_log_count import DAY, receipt
from pi_agentbridge import VERSION, log_count
from pi_agentbridge.central import CentralTools
from pi_agentbridge.ledger import Ledger
from pi_agentbridge.server import Host, binding_key


def test_pi_runtime_matches_release_metadata():
    metadata = Path(log_count.__file__).resolve().parents[1] / "pyproject.toml"
    assert tomllib.loads(metadata.read_text(encoding="utf-8"))["project"]["version"] == VERSION


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"))
    host = object.__new__(Host)
    host.instance = "test"
    host.coordinator = SimpleNamespace(program="fixture")
    host.runtime = SimpleNamespace(ready=True, invoke=AsyncMock(return_value={"text":"model"}))
    host.cards = SimpleNamespace(resume_credential=AsyncMock())
    host.telegram = SimpleNamespace(bot=None, verified=AsyncMock(return_value=True))
    host.spec = {"mcpUrl":"http://127.0.0.1"}
    host.user_directory = lambda record: tmp_path
    owner = dict(user_subject="owner", endpoint_id="web", endpoint_key="workspace:test:user",
                 session_key="fixture", credential_ref="original", tokenFile="fixture")
    host.bindings = {binding_key(owner):owner}
    pair = dict(owner, endpoint_id="telegram", endpoint_key="telegram:1:2", credential_ref="tg-" + "a"*64,
                workspaceEndpointId="web", workspaceEndpointKey=owner["endpoint_key"])
    host.telegram.current = AsyncMock(return_value=pair)
    data = receipt(1)
    calls = []

    async def call(name, arguments, *, meta):
        lease = dict(hostInstanceId="test", version=1)
        if name == "agentbridge_host_identity_profile":
            value = dict(identity=dict(userSubject="owner"), host=lease, telegramIdentityVerified=True)
        elif name == "agentbridge_host_task_ensure":
            value = dict(task=dict(taskId="task"), coordinatorLease=lease,
                         endpoint=dict(endpointId="telegram" if arguments["client_type"] == "telegram" else "web"))
        elif name == "agentbridge_host_coordinator_lease_acquire":
            value = dict(coordinatorLease=lease)
        else:
            assert name == log_count.TOOL and meta["io.agentbridge/task"]["taskId"] == "task"
            calls.append(arguments)
            value = data
        return SimpleNamespace(isError=False, structuredContent=value, meta=None)

    tools = CentralTools(SimpleNamespace(call_tool=call),
                         {"io.agentbridge/host-context":{"agentHost":"pi","hostInstanceId":"test"}},
                         {log_count.TOOL:{}}, "L3", "owner", contextual_reads={log_count.TOOL})

    @asynccontextmanager
    async def bound(record, **kwargs):
        yield tools
    host.bound_session = bound
    return SimpleNamespace(host=host, web=owner, tg=pair, calls=calls, data=data, tools=tools)


def test_queued_workspace_turn_pins_admission_day_and_never_replays(fixture, tmp_path, monkeypatch):
    host = fixture.host
    body = dict(binding=fixture.web, requestKey="original", message="我今天有几条工作日志？")

    async def exercise():
        host.ledger = Ledger(tmp_path, host.instance)
        try:
            monkeypatch.setattr(log_count, "beijing_day", lambda: date.fromisoformat(DAY))
            run = (await host.action("accept", body))["runId"]
            monkeypatch.setattr(log_count, "beijing_day", lambda: date(2026, 12, 13))
            await host.ledger.active[run]
            assert (await host.action("accept", body)) == {"state":"completed", "runId":run}
            assert fixture.calls == [{"start_date":DAY, "end_date":DAY, "limit":500, "offset":0}]
            events = host.ledger.events(run, 0)
            assert [e["text"] for e in events if e["kind"] == "delta"] == [f"{DAY}，1 条，已查全。"]
            assert "private" not in json.dumps(events)
            host.runtime.invoke.assert_not_awaited()
        finally:
            await host.ledger.close()
    asyncio.run(exercise())


@pytest.mark.parametrize("problem", ["none", "stale", "incomplete", "denied", "unpaired"])
def test_telegram_history_cannot_supply_today_or_the_answer(fixture, problem):
    host = fixture.host
    if problem == "stale":
        fixture.data["result"]["startDate"] = "2026-11-27"
    elif problem == "incomplete":
        fixture.data["result"]["coverage"]["complete"] = False
    elif problem == "denied":
        fixture.tools.definitions.clear()
    elif problem == "unpaired":
        host.telegram.current.side_effect = [fixture.tg, None]
    history = [{"prompt":"2026-11-27", "answer":"0 条，已查全。"}]
    events = []
    turn = host.execute(fixture.tg, "run", history, lambda *event: events.append(event),
                        "只读查询泰华本人今天的工作日志，只回复条数和是否查全，不显示正文，不写入。Pi 通知验收",
                        [], today=date.fromisoformat(DAY))
    if problem == "unpaired":
        with pytest.raises(PermissionError):
            asyncio.run(turn)
        assert not any(e[0] == "delta" for e in events)
    else:
        answer = asyncio.run(turn)
        assert [e[1] for e in events if e[0] == "delta"] == [answer]
        assert DAY in answer and "private" not in answer
        assert ("已查全" in answer) == (problem == "none")
    assert len(fixture.calls) == int(problem != "denied")
    assert all(c["start_date"] == c["end_date"] == DAY for c in fixture.calls)
    host.runtime.invoke.assert_not_awaited()


def test_other_turns_get_calendar_without_changing_the_original_message(fixture):
    host = fixture.host
    host.ledger = SimpleNamespace(record_usage=lambda *args: None)
    message = "对比我的 2026-11-27 和今天的工作日志"
    history = [{"prompt":"上次", "answer":"11月27日"}]
    result = asyncio.run(host.execute(fixture.web, "run", history, lambda *args: None,
                                      message, [], today=date.fromisoformat(DAY)))
    args = host.runtime.invoke.await_args.kwargs
    assert result == "model" and not fixture.calls
    assert args["message"] == message and args["history"] == history
    assert "今天是2026-12-12" in args["system"]
