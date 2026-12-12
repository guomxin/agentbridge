"""Diagnostics distinguish deliberate omissions and platform receipts without bodies."""
from datetime import datetime, timedelta, timezone
import json
import sqlite3

from agentbridge.core import actionable_results as actions, quick_queries, telegram_media_receipts
from agentbridge.core.workspace_sync_diagnostics import message_latency, snapshot
from tests.support.latency_acceptance import OWNER
from tests.test_telegram_reception_epoch import INSTANCE, mirror, pair_fixture, setup_epoch  # noqa: F401
from tests.test_workspace_query_projection import openclaw  # noqa: F401
from tests.test_workspace_text_delivery import admit, control, text_claim


def report(service):
    return next(row['workspace_sync'] for row in service.tasks.runtime_diagnostics()['users']
                if row['user_subject'] == OWNER)


def states(value, mode='workspace_text_v2'):
    return {row['state']: row for row in value['ledgers'][mode]['states']}


def test_diagnostics_observe_new_ledgers_and_late_receipts_without_claiming_legacy_ack_delivery(openclaw):
    fixture, token, endpoint = openclaw
    service = fixture.service
    admit(fixture)
    first = report(service)
    assert first['admissions'] == [{'host': 'openclaw', 'selection': 'paired', 'count': 1}]
    assert states(first)['pending']['confirmed_receipts'] == 0
    assert first['text_projection']['decisions'] == [
        {'host': 'openclaw', 'kind': 'user', 'decision': 'enqueued', 'count': 1}]
    assert first['text_projection']['paired_questions_without_decision'] == 0
    item, = text_claim(service, endpoint, token)
    assert control(service, endpoint, token, item, 'issue')['available']
    assert control(service, endpoint, token, item, 'begin')['allowed']
    with service.tasks._connect() as db:
        db.execute('UPDATE workspace_text_deliveries SET due=?', ((actions._now()-timedelta(seconds=1)).isoformat(),))
    sending = states(report(service))['sending']
    assert sending['overdue_sending'] == 1 and sending['confirmed_receipts'] == 0
    assert sending['oldest_outstanding_due_at']
    assert control(service, endpoint, token, item, 'ack', outcome='delivery_unknown')['recorded']
    assert states(report(service))['unknown']['confirmed_receipts'] == 0
    assert control(service, endpoint, token, item, 'ack', outcome='sent', receipt=1)['recorded']
    assert states(report(service))['sent']['confirmed_receipts'] == 1

    query = quick_queries.queue_query(service, fixture.account, {'requestKey': 'diagnostic-query-unique'})
    response = actions.execute_preparation(service, OWNER, query['taskId'], query['commandKey'], runtime_context={
        'endpointId': fixture.account['endpoint_id'], 'hostType': 'openclaw', 'hostInstanceId': 'openclaw-gateway'})
    assert response['status'] == 'succeeded'
    final = report(service)
    assert states(final, 'workspace_query_v2')['pending']['count'] == 1
    encoded = json.dumps(final)
    for secret in (token, endpoint['endpoint_key'], endpoint['conversation_ref'], item['pairingRef'],
                   item['deliveryId'], '请列出我的待办记录', 'presentation', 'token_id'):
        assert secret not in encoded
    with service.tasks._connect() as db:
        assert snapshot(db, 'another-user', actions._now().isoformat())['admissions'] == []
        assert not snapshot(db, 'another-user', actions._now().isoformat())['ledgers']['workspace_text_v2']['states']


def test_diagnostics_separate_filtered_text_and_missing_observation_and_do_not_backfill(openclaw):
    fixture, token, endpoint = openclaw
    service = fixture.service
    dispatch = admit(fixture)
    service.tasks.append_workspace_response(user_subject=OWNER, source_endpoint_id=dispatch['origin_endpoint_id'],
        message_key='workspace:assistant:' + dispatch['idempotency_key'], text='公开前缀 /results/private-synthetic-value')
    with service.tasks._connect() as db:
        db.execute("DELETE FROM workspace_text_projection_decisions WHERE kind='user'")
        before = db.execute('SELECT COUNT(*) FROM workspace_text_projection_decisions').fetchone()[0]
    value = report(service)
    assert value['text_projection']['paired_questions_without_decision'] == 1
    assert value['text_projection']['decisions'] == [
        {'host': 'openclaw', 'kind': 'assistant', 'decision': 'not_public', 'count': 1}]
    assert 'private-synthetic-value' not in json.dumps(value)
    assert value == report(service)
    with service.tasks._connect() as db:
        assert db.execute('SELECT COUNT(*) FROM workspace_text_projection_decisions').fetchone()[0] == before


def test_diagnostic_handles_database_without_workspace_sync_schema():
    with sqlite3.connect(':memory:') as db:
        db.row_factory = sqlite3.Row
        assert message_latency(db)['rows'] == []
        assert snapshot(db, OWNER, actions._now().isoformat()) == {'available': False}
        db.execute('CREATE TABLE workspace_query_destinations(question_id TEXT, subject TEXT)')
        assert snapshot(db, OWNER, actions._now().isoformat()) == {
            'available': False, 'reason': 'legacy_destination_schema'}


def test_workspace_latency_uses_accepted_run_and_final_confirmed_part_only(openclaw):
    fixture, token, endpoint = openclaw
    service = fixture.service
    dispatch = admit(fixture)
    service.tasks.append_workspace_response(user_subject=OWNER, source_endpoint_id=dispatch['origin_endpoint_id'],
        message_key='workspace:assistant:' + dispatch['idempotency_key'], text='独立回执' * 1700)
    now = actions._now()
    with service.tasks._connect() as db:
        db.execute("UPDATE user_timeline SET created_at=? WHERE role='user'", ((now - timedelta(seconds=14)).isoformat(),))
        db.execute("UPDATE user_timeline SET created_at=? WHERE role='assistant'", ((now - timedelta(seconds=10)).isoformat(),))
        reply, mirror_row = message_latency(db, now)['rows']
        assert reply == {'entry': 'workspace', 'host': 'openclaw', 'stage': 'reply', 'sample_count': 1,
                         'unmeasured_count': 0, 'p50_ms': 4000, 'p95_ms': 4000}
        assert mirror_row['sample_count'] == 0 and mirror_row['p95_ms'] is None
        assert db.execute("SELECT count(*) FROM workspace_text_deliveries WHERE kind='assistant'").fetchone()[0] > 1
        db.execute("""UPDATE workspace_text_deliveries SET state='sent',outcome='sent',receipt=part_index,
                       due=CASE WHEN part_index=part_count THEN ? ELSE ? END WHERE kind='assistant'""",
                   ((now - timedelta(seconds=3)).isoformat(), (now - timedelta(seconds=5)).isoformat()))
        before = db.total_changes
        report = message_latency(db, now)
        assert db.total_changes == before
        assert report['rows'][1] == {**reply, 'stage': 'telegram_receipt', 'p50_ms': 7000, 'p95_ms': 7000}
        for secret in (OWNER, token, endpoint['endpoint_key'], dispatch['dispatch_id'], '独立回执'):
            assert secret not in json.dumps(report, ensure_ascii=False)
        for change in ("state='unknown'", "receipt=0", "due='invalid'", "due='2024-10-15T12:00:00+00:00'"):
            db.execute('SAVEPOINT invalid_part')
            db.execute(f"UPDATE workspace_text_deliveries SET {change} WHERE kind='assistant' AND part_index=1")
            assert message_latency(db, now)['rows'][1] == mirror_row
            db.execute('ROLLBACK TO invalid_part')
        db.execute("UPDATE user_timeline SET source_endpoint_id='other' WHERE role='assistant'")
        assert message_latency(db, now)['rows'] == [{**reply, 'sample_count': 0, 'unmeasured_count': 1,
                                                     'p50_ms': None, 'p95_ms': None}]
        assert message_latency(db, now + timedelta(days=1))['rows'] == []


def test_quick_query_latency_uses_successful_bound_operation_and_bounded_tail(openclaw, monkeypatch):
    fixture, _, _ = openclaw
    service = fixture.service
    now = actions._now()
    for index, elapsed in enumerate((1, 2, 9, None)):
        body = {'requestKey': f'quick-query-measure-{index}'}
        if index % 2:
            body['userMessage'] = '查询我的 OA 待办'
        query = quick_queries.queue_query(service, fixture.account, body)
        if elapsed:
            response = actions.execute_preparation(service, OWNER, query['taskId'], query['commandKey'],
                runtime_context={'endpointId': fixture.account['endpoint_id'], 'hostType': 'openclaw',
                                 'hostInstanceId': 'openclaw-gateway'})
            assert response['status'] == 'succeeded'
        with service.tasks._connect() as db:
            db.execute('UPDATE agent_tasks SET created_at=?, finished_at=? WHERE task_id=?',
                       ((now - timedelta(seconds=elapsed or 1)).isoformat(), now.isoformat(), query['taskId']))
    with service.tasks._connect() as db:
        row, = message_latency(db, now)['rows']
        assert row == {'entry': 'workspace', 'stage': 'quick_query', 'host': 'openclaw', 'sample_count': 3,
                       'unmeasured_count': 1, 'p50_ms': 2000, 'p95_ms': 9000}
        monkeypatch.setattr('agentbridge.core.workspace_sync_diagnostics._TAIL_LIMIT', 2)
        assert message_latency(db, now)['rows'] == [{**row, 'sample_count': 1, 'p50_ms': 9000}]
        db.execute("UPDATE operations SET user_subject='different'")
        assert message_latency(db, now)['rows'] == [
            {**row, 'sample_count': 0, 'unmeasured_count': 2, 'p50_ms': None, 'p95_ms': None}]


def test_telegram_latency_pairs_only_the_original_source_and_generation(mirror, pair_fixture):
    service, _, _, owner, token, endpoint = setup_epoch(mirror, pair_fixture)
    received = datetime.fromtimestamp(endpoint['receptionFloor']+1, timezone.utc).isoformat()
    for message in (101, 102):
        telegram_media_receipts.source(service, subject=owner, host='nanobot', instance=INSTANCE, token=token,
            endpoint_key=endpoint['endpointKey'], source_message_id=message, received_at=received, pairing_protocol=2)
        for role in (('user', 'assistant') if message == 101 else ('user',)):
            service.append_host_timeline_message(user_subject=owner, token_id=token, agent_host='nanobot',
                host_instance_id=INSTANCE, endpoint_key=endpoint['endpointKey'], client_type='telegram',
                external_subject='501', account_id='8001', conversation_ref=endpoint['conversationRef'],
                route={'channel': 'telegram', 'accountId': '8001', 'to': '501'}, message_key=f'{role}-{message}',
                role=role, text='合成消息', projection_v2=True, pairing_protocol=2, source_message_id=message,
                received_at=received, pairing_ref=endpoint['pairingRef'])
    with service.tasks._connect() as db:
        now = actions._now()
        db.execute("UPDATE user_timeline SET created_at=? WHERE role='user'", ((now - timedelta(seconds=2)).isoformat(),))
        db.execute("UPDATE user_timeline SET created_at=? WHERE role='assistant'", (now.isoformat(),))
        row, = message_latency(db, now)['rows']
        assert row == {'entry': 'telegram', 'stage': 'reply', 'host': 'nanobot', 'sample_count': 1,
                       'unmeasured_count': 1, 'p50_ms': 2000, 'p95_ms': 2000}
        for change in ("authority='different'", "scope_json='broken'", "scope_json=NULL"):
            db.execute('SAVEPOINT invalid_source')
            db.execute(f"UPDATE telegram_history_receipts SET {change} WHERE role='assistant'")
            assert message_latency(db, now)['rows'] == [
                {**row, 'sample_count': 0, 'unmeasured_count': 2, 'p50_ms': None, 'p95_ms': None}]
            db.execute('ROLLBACK TO invalid_source')


def test_openclaw_reply_requires_original_inbound_id_and_matching_bot_and_authority(openclaw):
    fixture, token, endpoint = openclaw
    service = fixture.service

    def project(role, receipt, original=None, namespace='a'):
        return service.append_host_timeline_message(
            user_subject=OWNER, token_id=token, agent_host='openclaw', host_instance_id='openclaw-gateway',
            endpoint_key=endpoint['endpoint_key'], client_type='telegram', external_subject='501',
            conversation_ref=endpoint['conversation_ref'], account_id='default', projection_v2=True,
            route={'channel': 'telegram', 'to': '501', 'accountId': 'default', 'threadId': None},
            message_key=f'telegram:v2:{namespace * 64}:{role}:{receipt}', role=role,
            source_message_id=original, text='相同的合成消息')['entry']['entryId']

    for key in (101, 102, 103, 104):
        project('user', key)
    project('assistant', 201, 103)
    project('assistant', 202, 102, 'b')  # another bot
    project('assistant', 203)  # legacy reply, no source proof
    project('assistant', 204, 101)
    project('assistant', 205, 101)  # ambiguous duplicate
    with service.tasks._connect() as db:
        now = actions._now()
        db.execute("UPDATE user_timeline SET created_at=? WHERE role='user'", ((now - timedelta(seconds=8)).isoformat(),))
        db.execute("UPDATE user_timeline SET created_at=? WHERE dedupe_key LIKE '%:user:103'",
                   ((now - timedelta(seconds=2)).isoformat(),))
        db.execute("UPDATE user_timeline SET created_at=? WHERE role='assistant'", (now.isoformat(),))
        metrics = message_latency(db, now)
        assert metrics["openclaw_unlinked_replies"] == 1
        assert message_latency(db, now + timedelta(hours=25))["openclaw_unlinked_replies"] == 0
        row, = metrics['rows']
        assert row == {'host': 'openclaw', 'entry': 'telegram', 'stage': 'reply', 'sample_count': 1,
                       'unmeasured_count': 3, 'p50_ms': 2000, 'p95_ms': 2000}
        for change in ("authority='changed'", "scope_json='bad'", "scope_json=NULL",
                       "scope_json=json_set(scope_json,'$[9]', true)",
                       "scope_json=json_set(scope_json,'$[3]', 'changed')"):
            db.execute('SAVEPOINT changed')
            db.execute(f"UPDATE telegram_history_receipts SET {change} WHERE role='assistant'")
            assert message_latency(db, now)['rows'] == [
                {**row, 'sample_count': 0, 'unmeasured_count': 4, 'p50_ms': None, 'p95_ms': None}]
            db.execute('ROLLBACK TO changed')


def test_openclaw_native_pending_counts_only_the_bound_successful_operation(openclaw):
    fixture, token, endpoint = openclaw
    service = fixture.service
    task = service.ensure_host_task(
        user_subject=OWNER, token_id=token, agent_host='openclaw', host_instance_id='openclaw-gateway',
        endpoint_key=endpoint['endpoint_key'], client_type='telegram', external_subject='501',
        conversation_ref=endpoint['conversation_ref'], account_id='default', title='合成查询',
        tool_name='oa_workflow_pending_list', route={'channel': 'telegram', 'to': '501', 'accountId': 'default'},
        host_task_key=endpoint['conversation_ref'] + '|telegram-pending:' + 'b' * 64)['task']
    operation, _ = service.operations.create(user_subject=OWNER, capability_name='oa.workflow.pending.list',
                                             capability_version='1', input_summary={})
    completed = service.operations.mark_succeeded(operation['operation_id'], {'items': [], 'coverage': {'status': 'complete'}})
    service.tasks.link_operation(task_id=task['taskId'], user_subject=OWNER, operation=completed)
    with service.tasks._connect() as db:
        now = actions._now()
        db.execute('UPDATE agent_tasks SET created_at=?, finished_at=? WHERE task_id=?',
                   ((now - timedelta(seconds=4)).isoformat(), now.isoformat(), task['taskId']))
        row, = message_latency(db, now)['rows']
        assert row == {'host': 'openclaw', 'entry': 'telegram', 'stage': 'quick_query', 'sample_count': 1,
                       'unmeasured_count': 0, 'p50_ms': 4000, 'p95_ms': 4000}
        db.execute("UPDATE operations SET capability_name='oa.workflow.sent.list'")
        assert message_latency(db, now)['rows'][0]['sample_count'] == 0
