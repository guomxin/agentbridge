import hashlib

import pytest

from tests.support.latency_acceptance import OWNER
from tests.test_workspace_query_projection import openclaw  # noqa: F401


def test_original_telegram_source_has_durable_content_bound_receipt(openclaw):
    fixture, token, endpoint = openclaw
    service = fixture.service
    append = service.append_host_timeline_message
    body = dict(user_subject=OWNER, token_id=token, agent_host='openclaw', host_instance_id='openclaw-gateway',
                endpoint_key=endpoint['endpoint_key'], client_type='telegram', external_subject='501',
                account_id=None, conversation_ref=endpoint['conversation_ref'],
                route={'channel':'telegram', 'to':'telegram:501', 'threadId':None},
                message_key='tg:fixture-message:assistant', role='assistant', text='中😀'*25500, projection_v2=True)
    receipt = append(**body)['projectionReceipt']
    assert receipt == {'entryId':receipt['entryId'], 'messageKey':body['message_key'], 'role':'assistant',
                       'sourceEndpointId':endpoint['endpoint_id'], 'textSha256':hashlib.sha256(body['text'].encode()).hexdigest()}
    assert append(**body)['projectionReceipt'] == receipt
    for changes in ({'text':'同键不同内容'}, {'role':'user'}, {'text':'/results/synthetic-private'},
                    {'token_id':'foreign'}, {'endpoint_key':'tg:no-such-source'}, {'client_type':'web'},
                    {'route':{'channel':'telegram','to':'501','threadId':'group'}}, {'account_id':'wrong'}):
        with pytest.raises((PermissionError,ValueError)):
            append(**{**body, **changes})
    with service.tasks._connect() as db:
        db.execute('DELETE FROM user_timeline WHERE entry_id=?', (receipt['entryId'],))
    result = append(**body)
    assert result['projectionReceipt'] == receipt
    assert result['entry'] == {'entryId':receipt['entryId'],'role':'assistant','retained':False}
    assert append(**{**body, 'message_key':'tg:second-message:assistant'})['projectionReceipt']['entryId'] != receipt['entryId']
    with service.tasks._connect() as db:
        assert not db.execute('SELECT 1 FROM user_timeline WHERE entry_id=?',(receipt['entryId'],)).fetchone()
        assert db.execute('SELECT count(*) FROM telegram_history_receipts').fetchone()[0] == 2
        assert not db.execute('SELECT 1 FROM operations UNION ALL SELECT 1 FROM agent_host_dispatches').fetchone()


def test_native_pending_only_uses_existing_registered_endpoint_and_never_reactivates_it(openclaw):
    from agentbridge.core.tasks import TaskNotFound
    from agentbridge.core.workspace_sync_diagnostics import message_latency

    fixture, token, endpoint = openclaw
    service = fixture.service
    source = dict(
        user_subject=OWNER, token_id=token, agent_host='openclaw', host_instance_id='openclaw-gateway',
        endpoint_key=endpoint['endpoint_key'], client_type='telegram', external_subject='501',
        conversation_ref=endpoint['conversation_ref'], account_id='default', title='合成查询',
        tool_name='oa_workflow_pending_list', route={'channel': 'telegram', 'to': '501', 'accountId': 'default'},
        host_task_key=endpoint['conversation_ref'] + '|telegram-pending:' + 'a' * 64)
    first = service.ensure_host_task(**source)
    assert first['reused'] == {'task': False, 'endpoint': True}
    assert first['task']['originEndpointId'] == endpoint['endpoint_id']
    assert service.ensure_host_task(**source)['reused']['task']
    with service.tasks._connect() as db:
        row, = message_latency(db)['rows']
        assert row['entry'] == 'telegram' and row['stage'] == 'quick_query'
        assert row['sample_count'] == 0 and row['unmeasured_count'] == 1
    with pytest.raises(PermissionError):
        service.ensure_host_task(**{**source, 'token_id': 'stale'})
    with service.tasks._connect() as db:
        db.execute("UPDATE client_endpoints SET state='disabled' WHERE endpoint_id=?", (endpoint['endpoint_id'],))
    with pytest.raises(TaskNotFound):
        service.ensure_host_task(**source)
    with service.tasks._connect() as db:
        assert db.execute('SELECT state FROM client_endpoints WHERE endpoint_id=?',
                          (endpoint['endpoint_id'],)).fetchone()[0] == 'disabled'
        assert not db.execute('SELECT 1 FROM operations').fetchone()
