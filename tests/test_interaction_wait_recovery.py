"""Status reads recover without replaying a dispatched authorization resume."""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'integrations/reference-host'))
from reference_host.interaction_driver import InteractionDriver, InteractionWaitUnsupported
from reference_host.task_driver import ReferenceTaskDriver
from reference_host.mcp_client import McpCallResult


def fake_driver(read):
    return SimpleNamespace(get_interaction=AsyncMock(side_effect=read), note_interaction_state=AsyncMock(),
                           resume_interaction=AsyncMock(), close_interaction=AsyncMock(),
                           mark_poll_deadline=AsyncMock(), mark_interaction_driver_error=AsyncMock())


@pytest.mark.parametrize('first', [InteractionWaitUnsupported('unsupported wait'), httpx.ReadError('broken read')])
def test_wait_recovery_only_repeats_reads_and_resumes_once(first):
    ready = {'state': 'completed', 'resume': {'ready': True, 'completed': False}}
    driver = fake_driver([first, {'state': 'completed', 'resume': {'ready': False, 'completed': False}}, ready])
    monitor = InteractionDriver(driver, poll_interval_seconds=.05, maximum_wait_seconds=2, long_poll_seconds=1)
    asyncio.run(monitor._monitor('local', 'interaction'))
    assert driver.get_interaction.await_count == 3
    driver.resume_interaction.assert_awaited_once_with('local', 'interaction')
    driver.close_interaction.assert_not_awaited()
    driver.mark_interaction_driver_error.assert_not_awaited()
    if isinstance(first, InteractionWaitUnsupported):
        assert driver.get_interaction.await_args_list[1].kwargs == {}


def test_explicit_read_denial_stops_without_resume_or_short_poll_fallback():
    driver = fake_driver(PermissionError('other principal'))
    monitor = InteractionDriver(driver, poll_interval_seconds=.05, maximum_wait_seconds=1)
    asyncio.run(monitor._monitor('local', 'interaction'))
    driver.get_interaction.assert_awaited_once()
    driver.resume_interaction.assert_not_awaited()
    driver.mark_interaction_driver_error.assert_awaited_once()


def test_resume_reply_loss_is_not_retried_by_status_read_recovery():
    driver = fake_driver([{'state': 'completed', 'resume': {'ready': True}}])
    driver.resume_interaction.side_effect = httpx.ReadError('lost write reply')
    monitor = InteractionDriver(driver, poll_interval_seconds=.05, maximum_wait_seconds=1)
    asyncio.run(monitor._monitor('local', 'interaction'))
    driver.get_interaction.assert_awaited_once()
    driver.resume_interaction.assert_awaited_once()
    driver.mark_interaction_driver_error.assert_awaited_once()


@pytest.mark.parametrize('error,unsupported', [
    ({'code':'INVALID_PARAMS','message':"Unexpected keyword argument 'wait_seconds'"}, True),
    ({'code':'PERMISSION_DENIED','message':'not permitted'}, False),
])
def test_only_explicit_optional_wait_rejection_enables_compatibility(error, unsupported):
    client = SimpleNamespace(call_tool=AsyncMock(return_value=McpCallResult([], {'error':error}, {}, True)))
    driver = SimpleNamespace(state=SimpleNamespace(get_task=lambda _: {'identity_label':'owner'}),
                             client=lambda _: client, host_context=lambda: {})
    with pytest.raises(InteractionWaitUnsupported if unsupported else RuntimeError):
        asyncio.run(ReferenceTaskDriver.get_interaction(driver, 'local', 'interaction', wait_seconds=1))
