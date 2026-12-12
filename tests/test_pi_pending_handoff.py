"""Pi Telegram can finish talking while the original coordinator still owns the card."""

import asyncio
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integrations/pi-agentbridge"))
from pi_agentbridge.coordinator import Coordinator


@pytest.fixture
def coordinator(tmp_path):
    program = tmp_path / "coordinator"
    program.touch(mode=0o700)
    with sqlite3.connect(tmp_path / "coordinated-private.sqlite3") as db:
        db.executescript("""
            CREATE TABLE coordinated(run,endpoint,central_task,kind,interaction,phase);
            CREATE TABLE card_versions(run,interaction,revision);
            INSERT INTO coordinated VALUES('original','tg','task','business_input','input','waiting');
            INSERT INTO card_versions VALUES('original','input',1);
        """)
    host = SimpleNamespace(spec={"coordinatorProgram":str(program), "trustedCardOrigins":["https://example.invalid"]},
                           user_directory=lambda record: tmp_path)
    return Coordinator(host)


REQUEST = {"runId":"original", "task":{"taskId":"task"}}
CARD = {"taskId":"task", "type":"business_input", "state":"pending", "interactionId":"input"}


@pytest.mark.parametrize("finish", ["verified", "unknown", "exception", "shutdown"])
def test_original_worker_remains_single_owner_after_private_input(coordinator, finish):
    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def invoke(request):
            calls.append(request)
            entered.set()
            await release.wait()
            if finish == "exception":
                raise OSError("lost worker response")
            return finish

        coordinator.invoke = invoke
        chat = asyncio.create_task(coordinator._telegram_plan(REQUEST, {"endpoint_id":"tg"}))
        await entered.wait()
        coordinator.presented("another-run", CARD)
        coordinator.presented("original", {**CARD, "state":"closed"})
        coordinator.presented("original", {**CARD, "type":"credential"})
        assert not coordinator.presentations["original"].done()
        coordinator.presented("original", CARD)
        assert await asyncio.wait_for(chat, 1) == "waiting"
        assert not coordinator.presentations
        worker = coordinator.monitors["original"]
        assert not worker.done()
        if finish == "shutdown":
            await coordinator.close()
            assert worker.cancelled()
        else:
            release.set()
            await asyncio.gather(worker, return_exceptions=True)
        assert calls == [REQUEST] and not coordinator.monitors
    asyncio.run(exercise())


@pytest.mark.parametrize("endpoint,card", [
    ("other", CARD), ("tg", {**CARD, "taskId":"other"}), ("tg", {**CARD, "interactionId":"old"}),
])
def test_mismatched_card_cannot_replace_authoritative_worker_result(coordinator, endpoint, card):
    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()

        async def invoke(request):
            entered.set()
            await release.wait()
            return "unknown"

        coordinator.invoke = invoke
        chat = asyncio.create_task(coordinator._telegram_plan(REQUEST, {"endpoint_id":endpoint}))
        await entered.wait()
        coordinator.presented("original", card)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not chat.done() and not coordinator.monitors
        release.set()
        assert await chat == "unknown"
        assert not coordinator.presentations and not coordinator.monitors
    asyncio.run(exercise())
