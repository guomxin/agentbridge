"""A user selects exact public turns before a draft is generated on their original host."""
import json
from unittest.mock import patch
from uuid import uuid4

import pytest

from agentbridge.workspace.host_instances import LEGACY_INSTANCE_ID
from agentbridge.workspace.skill_conversation import generate, list_turns
from tests.support.skill_practical_acceptance import PROPOSAL
from tests.test_pi_workspace import pi  # noqa: F401
from tests.test_workspace_host_dispatch_routing import workspace  # noqa: F401


def complete_turn(app, account, question, answer):
    key = str(uuid4())
    with patch.object(app, "_ensure_dispatch_worker"):
        app.send_chat_stream(account, message=question, idempotency_key=key)
    turn = app.store.claim_next_host_dispatch(account_id=account["account_id"], claim_owner="test")
    assert turn["idempotency_key"] == key
    turn = app.store.mark_host_dispatch_accepted(turn["dispatch_id"], claim_token=turn["claim_token"], run_id=key)
    app._finish_accepted_dispatch(turn, account, {"state": "final", "text": answer, "runId": key})
    return turn["dispatch_id"]


@pytest.mark.parametrize("host", ["openclaw", "nanobot", "pi"])
def test_exact_turns_generate_one_private_revision_on_original_host(request, host):
    if host == 'pi':
        fixture = request.getfixturevalue('pi')
        app, account, instance = fixture.app, fixture.accounts['a'], 'pi-office'
    else:
        app, account = request.getfixturevalue('workspace')
        instance = 'office' if host == 'nanobot' else LEGACY_INSTANCE_ID
    owner, aid = account['user_subject'], account['account_id']
    def change(target):
        current = app.hosts.choices(aid)
        if current['default_instance_id'] != target:
            app.hosts.set_default(aid, target, expected_revision=current['revision'])

    change(instance)
    first = complete_turn(app, account, '先记录已确认的事实', '事实要保留出处。')
    omitted = complete_turn(app, account, '这是另外一个话题', '未选择的独立回答。')
    last = complete_turn(app, account, '再整理下一步', '分列待核实事项。')
    choices = list_turns(app.store, account)
    assert [row['dispatch_id'] for row in choices['items']] == [last, omitted, first]
    assert list_turns(app.store, account, before=1)['items'] == []
    a = app.service.skill_authoring
    data = {'dispatch_ids': [last, first], 'instance_id': instance, 'request_key': str(uuid4())}
    job = generate(a, account, data)
    other = LEGACY_INSTANCE_ID if host != 'openclaw' else 'office'
    change(other)
    assert generate(a, account, data)['job_id'] == job['job_id']
    with pytest.raises(ValueError):
        generate(a, account, {**data, 'instance_id': other})

    calls = []
    def model(user, route, system, prompt):
        assert user == owner and route['instance_id'] == instance
        material = json.loads(prompt)['material']
        assert material.index('事实要保留出处') < material.index('分列待核实事项')
        assert '另外一个话题' not in material and '未选择的独立回答' not in material
        calls.append(1)
        return {'model': 'synthetic', 'text': json.dumps({'kind': 'method', 'summary': '选定步骤', 'proposal': PROPOSAL})}
    assert a.workbench._job_executor().run_once(None, bound_completion=model)
    report = a.workbench.jobs(owner, job['job_id'])
    assert report['state'] == 'succeeded' and calls == [1]
    draft = a.get(owner, report['result']['draft_id'])
    assert draft['revision'] == 1 and draft['state'] == 'editing'
    provenance = draft['provenance']['conversation']
    assert provenance['instance_id'] == instance
    assert [t['dispatch_id'] for t in provenance['turns']] == [first, last]
    assert '事实要保留出处' not in json.dumps(provenance, ensure_ascii=False)
    a.save(owner, proposal={**PROPOSAL, 'name': '更新后的方法'}, draft_id=draft['draft_id'],
           expected_revision=1, request_key=str(uuid4()))
    revised = a.get(owner, draft['draft_id'])
    assert revised['revision'] == 2 and revised['provenance']['conversation'] == provenance
    if host == 'pi':
        with pytest.raises((ValueError, PermissionError)):
            generate(a, fixture.accounts['b'], data)


def test_pagination_and_limits_preserve_whole_turns(workspace):
    app, account = workspace
    ids = [complete_turn(app, account, f'对话第 {i} 轮', '简短回答') for i in range(13)]
    recent = list_turns(app.store, account)
    assert [r['dispatch_id'] for r in recent['items']] == ids[:0:-1]
    earlier = list_turns(app.store, account, recent['before'])
    assert [r['dispatch_id'] for r in earlier['items']] == ids[:1] and earlier['before'] is None
    with pytest.raises(ValueError):
        list_turns(app.store, account, before=2**63)
    oversized = complete_turn(app, account, '超长对话', '内' * 16000)
    data = {'dispatch_ids': [oversized], 'instance_id': recent['instance_id'], 'request_key': str(uuid4())}
    authoring = app.service.skill_authoring
    with pytest.raises(ValueError):
        generate(authoring, account, data)
    with pytest.raises(ValueError):
        generate(authoring, account, {**data, 'dispatch_ids': [ids[0], ids[0]]})
    assert authoring.workbench.jobs(account['user_subject'])['items'] == []
