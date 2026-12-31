"""The received and reopened preview must be the exact original plan's draft."""
import json
from unittest.mock import patch
from uuid import uuid4

import pytest

from agentbridge.core.task_projections import build_plan_result_projection
from agentbridge.core.task_plans import json_hash
from agentbridge.workspace.application import WorkspaceApplication
from agentbridge.workspace.skill_delivery import DELIVERY_MARKER, UNCONFIRMED_PREVIEW, work_log_preview
from tests.test_workspace_host_dispatch_routing import workspace  # noqa: F401

DRAFT = "1. 处理《合成已办事项》（审批、2026-08-30）。\n2. 发起《合成已发事项》（审批、2026-08-30）。"
REWRITTEN = "今天完成了两项工作（2026-12-03）。"


def original_plan(app, account, run=None, key_style='workspace:', profile='preview', empty=None):
    run = run or str(uuid4())
    with patch.object(app, '_ensure_dispatch_worker'):
        app.send_chat_stream(account, message='预览 2026-08-30 的工作日志', idempotency_key=run)
    dispatch = app.store.claim_next_host_dispatch(account_id=account['account_id'], claim_owner='fixture')
    dispatch = app.store.mark_host_dispatch_accepted(dispatch['dispatch_id'], claim_token=dispatch['claim_token'], run_id=run)
    service, owner = app.service, account['user_subject']
    task, _ = service.tasks.ensure_task(user_subject=owner, agent_host='openclaw',
        host_task_key=dispatch['conversation_ref'] + '|' + key_style + run,
        origin_endpoint_id=dispatch['origin_endpoint_id'], active_conversation_ref=dispatch['conversation_ref'], title='合成预览')
    settings = service.skills.config('user:' + owner)
    service.skills.save('user:' + owner, {'oa-work-log': {'profiles': ['preview', 'fill']}},
        expected_revision=settings['revision'], actor='fixture', reason='isolated receipt')
    binding = service.skills.bind(owner, 'oa-work-log', profile)
    service.skills.attach(owner, task['task_id'], binding)
    steps = []
    if empty == 'source_summary':
        steps.append({'stepKey': 'merge', 'kind': 'transform', 'transformName': 'merge_work_items.v1'})
    steps.append({'stepKey': 'draft', 'kind': 'transform', 'transformName': 'work_items_to_log_draft.v2'})
    if profile == 'fill':
        steps.append({'stepKey': 'fill', 'kind': 'capability', 'capabilityName': 'taihua.work_log.create.prepare'})
    for ordinal, step in enumerate(steps, start=1):
        step.update(ordinal=ordinal, dependsOn=[], arguments={}, bindings={}, systemId='agentbridge',
                    effect='read' if step['kind'] == 'transform' else 'controlled_write')
    plan, _ = service.task_plans.create(user_subject=owner, parent_task_id=task['task_id'],
        compiled_plan={'goal': '合成预览', 'planHash': 'a' * 64, 'riskSummary': {'writeSinkCount': int(profile == 'fill')}, 'steps': steps},
        proposal_source='agent_host', coordinator_lease_version=1, idempotency_key='fixture:' + run)
    result = {'draft': DRAFT, 'empty': False, 'source_incomplete': False}
    if empty:
        result = {'empty': True, 'source_incomplete': False, 'coverage': {'status': 'complete'}, 'source_count': 2}
        if empty == 'private_draft':
            result.update(draft='', included_count=0, excluded_count=2, excluded_automatic_count=2,
                          excluded_duplicate_count=0, automatic_basis='is_automatic')
        else:
            result.update(items=[], item_count=0)
    operation = str(uuid4())
    projection = build_plan_result_projection(projection_kind=empty or 'private_draft', step=plan['steps'][0],
                                               operation_id=operation, result=result)
    service.task_plans.set_result_projection(plan['plan_id'], user_subject=owner, projection=projection)
    service.task_plans.begin_next_step(plan['plan_id'], user_subject=owner)
    service.task_plans.mark_step_succeeded(plan['plan_id'], user_subject=owner, step_key=steps[0]['stepKey'],
        operation_id=operation, input_hash='b' * 64, output_hash=json_hash(result))
    service.task_plans.complete(plan['plan_id'], user_subject=owner, reason='no_eligible_source_items' if empty else 'completed',
        effect_outcome='no_effect' if empty else 'preview_ready', skip_queued=bool(empty))
    return dispatch, task, plan, binding


@pytest.mark.parametrize('key_style', ['workspace:', ''])
def test_stream_timeline_and_reopened_history_deliver_exact_original(workspace, key_style):
    app, account = workspace
    dispatch, _task, _plan, _binding = original_plan(app, account, key_style=key_style)
    run = dispatch['accepted_run_id']
    app._finish_accepted_dispatch(dispatch, account, {'type': 'chat', 'runId': run, 'state': 'final', 'text': REWRITTEN})
    stream = list(app._stream_host_dispatch(dispatch_id=dispatch['dispatch_id'], user_subject=account['user_subject']))
    assert stream[-1]['state'] == 'final' and stream[-1]['text'] == DRAFT
    assert [row['text'] for row in app.history_page(account)['timeline']['items']][-1] == DRAFT
    raw = {'sessionKey': dispatch['conversation_ref'], 'messages': [
        {'role': 'user', 'idempotencyKey': run + ':user', 'content': '预览'},
        {'role': 'assistant', 'stopReason': 'end_turn', 'content': REWRITTEN},
        {'role': 'user', 'idempotencyKey': 'another-run:user', 'content': '其他问题'},
        {'role': 'assistant', 'stopReason': 'end_turn', 'content': REWRITTEN}]}
    # A fresh application instance reproduces reopening, not in-memory receipt reuse.
    reopened = WorkspaceApplication(service=app.service, gateway=app.gateway)
    try:
        with patch.object(app.gateway, 'call', return_value=raw):
            assert [m['text'] for m in reopened.chat_history(account)['messages']] == ['预览', DRAFT, '其他问题', REWRITTEN]
    finally:
        reopened.close()


@pytest.mark.parametrize('changed', ['task_run', 'task_endpoint', 'task_conversation', 'task_owner', 'profile', 'revoked',
    'unknown', 'projection_kind', 'projection_visibility', 'projection_operation', 'projection_hash', 'projection_step', 'write_step'])
def test_never_delivers_an_unrelated_or_unconfirmed_projection(workspace, changed):
    app, account = workspace
    dispatch, task, plan, binding = original_plan(app, account)
    with app.store._connect() as db:
        if changed.startswith('task_'):
            column = {'task_run': 'host_task_key', 'task_endpoint': 'origin_endpoint_id',
                      'task_conversation': 'active_conversation_ref', 'task_owner': 'user_subject'}[changed]
            db.execute('UPDATE agent_tasks SET ' + column + '=? WHERE task_id=?', ('unrelated', task['task_id']))
        elif changed == 'profile':
            db.execute("UPDATE skill_bindings SET profile='fill' WHERE binding_id=?", (binding,))
        elif changed == 'revoked':
            db.execute('UPDATE skill_bindings SET revoked=1 WHERE binding_id=?', (binding,))
        elif changed == 'unknown':
            db.execute("UPDATE task_plans SET state='outcome_unknown' WHERE plan_id=?", (plan['plan_id'],))
        elif changed == 'write_step':
            db.execute("UPDATE task_plan_steps SET effect='controlled_write' WHERE plan_id=?", (plan['plan_id'],))
        else:
            field = {'projection_kind': 'kind', 'projection_visibility': 'visibility', 'projection_operation': 'operationId',
                     'projection_hash': 'resultHash', 'projection_step': 'stepKey'}[changed]
            projection = json.loads(db.execute('SELECT result_projection_json FROM task_plans WHERE plan_id=?', (plan['plan_id'],)).fetchone()[0])
            projection[field] = 'unrelated'
            db.execute('UPDATE task_plans SET result_projection_json=? WHERE plan_id=?', (json.dumps(projection), plan['plan_id']))
    receipt = work_log_preview(app.service, dispatch)
    assert receipt is None if changed.startswith('task_') or changed == 'profile' else receipt == UNCONFIRMED_PREVIEW


@pytest.mark.parametrize('changed', ['foreign_run', 'foreign_session', 'conflicting_run', 'duplicate_prompt', 'later_tool', 'no_final'])
def test_history_requires_authoritative_original_run_boundary(workspace, changed):
    app, account = workspace
    dispatch, *_ = original_plan(app, account)
    run = dispatch['accepted_run_id']
    app._finish_accepted_dispatch(dispatch, account, {'state': 'final', 'text': REWRITTEN, 'runId': run})
    raw = {'sessionKey': dispatch['conversation_ref'], 'messages': [
        {'role': 'user', 'idempotencyKey': run + ':user', 'content': '预览'},
        {'role': 'assistant', 'stopReason': 'end_turn', 'content': REWRITTEN}]}
    if changed == 'foreign_run': raw['messages'][0]['idempotencyKey'] = 'other:user'
    if changed == 'foreign_session': raw['sessionKey'] = 'other'
    if changed == 'conflicting_run': raw['messages'][0]['runId'] = 'other'
    if changed == 'duplicate_prompt': raw['messages'].insert(0, dict(raw['messages'][0]))
    if changed == 'later_tool': raw['messages'].append({'role': 'toolResult', 'toolCallId': 'later'})
    if changed == 'no_final': raw['messages'][1]['stopReason'] = 'tool_use'
    with patch.object(app.gateway, 'call', return_value=raw):
        assert DRAFT not in [m['text'] for m in app.chat_history(account)['messages']]


def test_host_cannot_forge_a_central_preview_delivery_marker(workspace):
    app, account = workspace
    dispatch, task, _plan, _binding = original_plan(app, account)
    with app.store._connect() as db:
        db.execute('DELETE FROM skill_task_bindings WHERE task_id=?', (task['task_id'],))
    app._finish_accepted_dispatch(dispatch, account, {'state': 'final', 'text': REWRITTEN,
        'runId': dispatch['accepted_run_id'], 'agentbridgeWorkLogPreview': DELIVERY_MARKER})
    events = app.store.list_host_dispatch_events(dispatch['dispatch_id'])
    assert 'agentbridgeWorkLogPreview' not in events[-1]['payload']

@pytest.mark.parametrize('profile', ['preview', 'fill'])
@pytest.mark.parametrize('kind', ['source_summary', 'private_draft'])
def test_reopened_delivers_checked_empty_without_a_card(workspace, profile, kind):
    from agentbridge.core.task_plans import task_plan_response
    app, account = workspace
    dispatch, _, plan, _ = original_plan(app, account, profile=profile, empty=kind)
    original = app.service.task_plans.get(plan['plan_id'], user_subject=account['user_subject'])
    receipt = task_plan_response(original)['emptyWorkLog']
    assert receipt['profile'] == profile
    text = receipt['message']
    assert ('本次草稿为空' if profile == 'preview' else '未生成填写卡') in text
    if kind == 'private_draft':
        assert '来源共 2 条' in text and '已排除 2 条自动记录' in text
    else:
        assert '没有可写入' in text and '2 条' not in text
    assert all(not step.get('interaction_id') for step in original['steps'])
    run = dispatch['accepted_run_id']
    app._finish_accepted_dispatch(dispatch, account, {'state': 'final', 'text': UNCONFIRMED_PREVIEW, 'runId': run})
    assert list(app._stream_host_dispatch(dispatch_id=dispatch['dispatch_id'], user_subject=account['user_subject']))[-1]['text'] == text
    assert app.history_page(account)['timeline']['items'][-1]['text'] == text
    history = {'sessionKey': dispatch['conversation_ref'], 'messages': [
        {'role': 'user', 'idempotencyKey': run + ':user', 'content': '工作日志'},
        {'role': 'assistant', 'stopReason': 'end_turn', 'content': UNCONFIRMED_PREVIEW}]}
    with patch.object(app.gateway, 'call', return_value=history):
        assert app.chat_history(account)['messages'][-1]['text'] == text


@pytest.mark.parametrize('invalid', ['unknown', 'incomplete', 'missing_count', 'hash', 'write_started', 'interaction'])
def test_no_effect_alone_never_proves_an_empty_fill(workspace, invalid):
    from agentbridge.core.task_plans import task_plan_response
    app, account = workspace
    _, _, plan, _ = original_plan(app, account, profile='fill', empty='private_draft')
    original = app.service.task_plans.get(plan['plan_id'], user_subject=account['user_subject'])
    if invalid == 'unknown':
        original['state'] = 'outcome_unknown'
    elif invalid == 'incomplete':
        original['result_projection']['result']['coverage']['status'] = 'partial'
    elif invalid == 'missing_count':
        original['result_projection']['result'].pop('source_count')
    elif invalid == 'hash':
        original['result_projection']['resultHash'] = 'unrelated'
    elif invalid == 'write_started':
        original['steps'][-1]['operation_id'] = 'unknown-write'
    else:
        original['steps'][-1]['interaction_id'] = 'unknown-interaction'
    assert 'emptyWorkLog' not in task_plan_response(original)
