"""Authenticated fixed-draft successors retain the exact-once commit boundary."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'integrations/reference-host'))
from reference_host.bound_coordinator import BoundDriver, IMPLEMENTATION, PI_IMPLEMENTATION
from reference_host.task_driver import ReferenceTaskDriver
from reference_host.mcp_client import McpCallResult
from agentbridge.core import pi_resume_observation, resume_observation

NONCE = 'b' * 32


def harness(host):
    driver = object.__new__(BoundDriver)
    driver.implementation = PI_IMPLEMENTATION if host == 'pi' else IMPLEMENTATION
    driver.req = dict(runId='run', commandKind='oa_pending_prepare', task={'taskId': 'task'},
                      subject='person', endpoint='endpoint', endpointKey='workspace:test', conversation='conversation')
    driver.journal = sqlite3.connect(':memory:')
    driver.journal.executescript("""CREATE TABLE coordinated(run TEXT PRIMARY KEY,interaction TEXT,kind TEXT,phase TEXT);
        INSERT INTO coordinated VALUES('run','source','business_input','resuming');
        CREATE TABLE resumes(interaction TEXT PRIMARY KEY); INSERT INTO resumes VALUES('source');
        CREATE TABLE batch_scope(run TEXT PRIMARY KEY,batch TEXT);""")
    task = dict(identity_label='owner', task_id='task', endpoint_id='endpoint', conversation_ref='conversation',
                active_interaction_id='source')
    driver.state = SimpleNamespace(get_task=lambda _: task, update_task=lambda _, **fields: task.update(fields), append_event=Mock())
    driver.identities = SimpleNamespace(get=lambda _: SimpleNamespace(expected_subject='person'))
    driver._pi_task_versions = {'local': 7}
    driver._plans = {}
    driver.check_telegram = AsyncMock()
    driver.call_for_task = AsyncMock()
    driver.present_interaction = AsyncMock(return_value={'interactionId': 'successor'})
    driver.interactions = Mock()
    # Central interaction envelopes bind task identity through the observation;
    # they do not carry a taskId on the card itself.
    card = dict(type='execution_authorization', interactionId='successor', state='completed',
                expiresAt=(datetime.now(timezone.utc)+timedelta(minutes=5)).isoformat(),
                resume={'ready': True, 'allowed': True, 'completed': False})
    payload = dict(taskId='task', operationId='prepare', resumedFromInteractionId='source', status='requires_user_action',
                   interaction=card, nextAction={'type': 'resume_interaction', 'interaction': card})
    observed = dict(task={'taskId': 'task', 'userSubject': 'person', 'agentHost': host, 'originEndpointId': 'endpoint',
                         'activeConversationRef': 'conversation', 'version': 8, 'status': 'waiting_user',
                         'currentOperationId': 'prepare', 'currentInteractionId': 'successor'},
                    linked={'operationIds': ['prepare'], 'interactionIds': ['successor']})
    proof = pi_resume_observation if host == 'pi' else resume_observation
    meta = {proof.META_KEY: proof.receipt_for(observed, NONCE, 'source'), 'io.agentbridge/interaction': card}
    return driver, payload, meta, proof


@pytest.mark.parametrize('host', ['pi', 'nanobot'])
def test_authenticated_ready_successor_skips_observe_presentation_poll_but_claims_before_resume(monkeypatch, host):
    driver, payload, meta, _ = harness(host)
    async def submit(local, interaction, *, with_observation):
        assert (local, interaction, with_observation) == ('local', 'successor', True)
        assert driver.journal.execute('SELECT interaction FROM resumes ORDER BY interaction').fetchall() == [('source',), ('successor',)]
        driver.check_telegram.assert_awaited_once()
        assert driver.journal.execute('SELECT phase FROM coordinated').fetchone() == ('resuming',)
    resume = AsyncMock(side_effect=submit)
    monkeypatch.setattr(ReferenceTaskDriver, 'resume_interaction', resume)
    monkeypatch.setattr('reference_host.bound_coordinator.check_skill', AsyncMock())
    try:
        asyncio.run(ReferenceTaskDriver.process_tool_result(driver, 'local', McpCallResult([], payload, meta, False),
                                                          resumed_from='source', resume_nonce=NONCE))
        resume.assert_awaited_once()
        driver.call_for_task.assert_not_awaited()
        driver.present_interaction.assert_not_awaited()
        driver.interactions.start.assert_not_called()
    finally:
        driver.journal.close()


@pytest.mark.parametrize('change', ['proof-nonce','proof-subject','proof-endpoint','proof-host','proof-source',
    'no-proof','not-ready','already-completed','expired','wrong-task','wrong-local-task',
    'source-not-claimed','wrong-source-kind','plan','batch'])
def test_unproven_or_ineligible_successor_retains_controlled_observation(monkeypatch, change):
    driver, payload, meta, proof = harness('nanobot')
    card = meta['io.agentbridge/interaction']
    receipt = meta[proof.META_KEY]
    if change == 'proof-nonce': receipt['nonce'] = 'c'*32
    if change == 'proof-subject': receipt['task']['userSubject'] = 'other'
    if change == 'proof-endpoint': receipt['task']['originEndpointId'] = 'other'
    if change == 'proof-host': receipt['task']['agentHost'] = 'pi'
    if change == 'proof-source': receipt['resumedFrom'] = 'other'
    if change == 'no-proof': meta.pop(proof.META_KEY)
    if change == 'not-ready': card['resume']['ready'] = False
    if change == 'already-completed': card['resume']['completed'] = True
    if change == 'expired': card['expiresAt'] = '2026-01-01T00:00:00+00:00'
    if change == 'wrong-task': card['taskId'] = 'other'
    if change == 'wrong-local-task': driver.req['task']['taskId'] = 'other'
    if change == 'source-not-claimed': driver.journal.execute('DELETE FROM resumes')
    if change == 'wrong-source-kind': driver.journal.execute("UPDATE coordinated SET kind='credential'")
    if change == 'plan': driver.req['boundPlanId'] = 'plan'
    if change == 'batch': driver.journal.execute("INSERT INTO batch_scope VALUES('run','batch')")
    resume = AsyncMock()
    monkeypatch.setattr(ReferenceTaskDriver, 'resume_interaction', resume)
    try:
        asyncio.run(ReferenceTaskDriver.process_tool_result(driver, 'local', McpCallResult([], payload, meta, False),
                                                          resumed_from='source', resume_nonce=NONCE))
        resume.assert_not_awaited()
        driver.present_interaction.assert_awaited_once()
        driver.interactions.start.assert_called_once()
    finally:
        driver.journal.close()


@pytest.mark.parametrize('lost', [False, True])
def test_competing_successor_and_lost_resume_reply_cannot_dispatch_a_second_commit(monkeypatch, lost):
    driver, payload, _meta, _proof = harness('pi')
    async def submitted(*_args, **_kwargs):
        await asyncio.sleep(0)
        if lost: raise OSError('synthetic reply lost after dispatch')
    resume = AsyncMock(side_effect=submitted)
    monkeypatch.setattr(ReferenceTaskDriver, 'resume_interaction', resume)
    monkeypatch.setattr('reference_host.bound_coordinator.check_skill', AsyncMock())
    async def compete():
        results = await asyncio.gather(*(driver.resume_completed_successor('local', payload['interaction'], 'source')
                                       for _ in range(2)), return_exceptions=True)
        await driver.resume_interaction('local', 'successor')
        return results
    try:
        results = asyncio.run(compete())
        assert any(isinstance(x, OSError) for x in results) == lost
        resume.assert_awaited_once()
        assert driver.journal.execute("SELECT COUNT(*) FROM resumes WHERE interaction='successor'").fetchone() == (1,)
    finally:
        driver.journal.close()


def test_revoked_pairing_stops_shortcut_before_successor_dispatch(monkeypatch):
    driver, payload, _meta, _proof = harness('pi')
    driver.check_telegram.side_effect = PermissionError('pairing revoked')
    resume = AsyncMock()
    monkeypatch.setattr(ReferenceTaskDriver, 'resume_interaction', resume)
    try:
        with pytest.raises(PermissionError):
            asyncio.run(driver.resume_completed_successor('local', payload['interaction'], 'source'))
        resume.assert_not_awaited()
        assert not driver.journal.execute("SELECT 1 FROM resumes WHERE interaction='successor'").fetchone()
    finally:
        driver.journal.close()


@pytest.mark.parametrize('host', ['nanobot', 'openclaw'])
@pytest.mark.parametrize('changed', ['none', 'lease', 'subject', 'host', 'endpoint', 'conversation', 'command', 'source'])
def test_central_generic_observation_requires_current_original_authority(monkeypatch, host, changed):
    from agentbridge.mcp import central
    driver, payload, _meta, proof = harness('nanobot')
    driver.journal.close()
    task_id = 'task-for-original-governed-preparation'
    payload['taskId'] = task_id
    runtime = dict(taskId=task_id, endpointId='endpoint', conversationRef='conversation', coordinatorLeaseVersion='2')
    ctx = SimpleNamespace(request_context=SimpleNamespace(meta={central.TASK_CONTEXT_META_KEY: runtime, proof.META_KEY: NONCE}))
    task = dict(agent_host=host, origin_endpoint_id='endpoint', active_conversation_ref='conversation',
                summary={'command': {'kind': 'oa_pending_prepare'}})
    if changed in {'host', 'endpoint', 'conversation'}:
        task[{'host':'agent_host','endpoint':'origin_endpoint_id','conversation':'active_conversation_ref'}[changed]] = 'other'
    if changed == 'command': task['summary']['command']['kind'] = 'other'
    if changed == 'source': payload['resumedFromInteractionId'] = 'other'
    observation = dict(task=dict(taskId=task_id, userSubject='person', agentHost=host, originEndpointId='endpoint',
        activeConversationRef='conversation',version=8,status='waiting_user',currentOperationId='prepare',currentInteractionId='successor'),
        linked={'operationIds':['prepare'],'interactionIds':['successor']})
    service = SimpleNamespace(tasks=SimpleNamespace(get_task=Mock(return_value=task)),
                              observe_host_task=Mock(return_value=observation))
    monkeypatch.setattr(central, '_request_identity', lambda _: {'user_subject':'other' if changed == 'subject' else 'person'})
    authority = AsyncMock(side_effect=PermissionError('lease changed') if changed == 'lease' else None)
    monkeypatch.setattr(central, '_require_registered_host_call', authority)
    call = central._fixed_resume_receipt(ctx, service, object(), 'person', task_id, 'source', payload, agent_host=host, proof=proof)
    if changed == 'lease':
        with pytest.raises(PermissionError): asyncio.run(call)
    else:
        receipt = asyncio.run(call)
        if changed == 'none':
            assert proof.matches(receipt, payload, private_interaction=payload['interaction'], nonce=NONCE,
                resumed_from='source', task_id=task_id, subject='person', endpoint='endpoint', conversation='conversation',
                minimum_version=7, agent_host=host)
            assert authority.await_args.kwargs['require_coordinator_lease'] is True
            assert authority.await_args.kwargs['agent_host'] == host
        else:
            assert receipt is None
    assert service.observe_host_task.call_count == int(changed == 'none')
