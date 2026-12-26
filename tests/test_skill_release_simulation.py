"""The release gate must not obtain real access, trigger execution or save model outputs."""

from contextlib import closing
import json
from uuid import uuid4

import pytest

from agentbridge.core import conversation_skills
from agentbridge.core.central_service import CentralCapabilityService
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.core.user_grants import UserGrantConflict
from agentbridge.database.independent import IndependentDatabase


@pytest.fixture
def authoring(tmp_path, monkeypatch):
    service = CentralCapabilityService(home=tmp_path, base_url='http://oa.test')
    McpIdentityTokenStore(service.db_path).issue(user_subject='bob', expected_principal_ref='Bob')
    def forbidden(*args, **kwargs):
        pytest.fail('发布模拟不能进入实际加载、模型作业、业务调用或真实数据源')
    monkeypatch.setattr(conversation_skills, 'resolve', forbidden)
    monkeypatch.setattr(IndependentDatabase, 'catalog', forbidden)
    monkeypatch.setattr(IndependentDatabase, 'execute', forbidden)
    monkeypatch.setattr(service, 'invoke', forbidden)
    monkeypatch.setattr(service.skills, 'bind', forbidden)
    monkeypatch.setattr(service.skill_authoring.workbench, 'evaluate', forbidden)
    return service.skill_authoring


def sample(a, profiles=None, name='个人周报助手'):
    draft = a.save('alice', proposal={'name':name, 'description':'整理文字',
        'selection':{'use_when':'整理材料', 'not_for':'提交任务', 'output':'清单'},
        'instructions':'按时间排序。', 'profiles':profiles or {'use':{}}}, request_key='draft')
    target = {'draft_id':draft['draft_id'], 'expected_revision':1}
    for profile in profiles or ['use']:
        test = a.test_start('alice', **target, profile=profile, prompt='合成例子', request_key=profile)
        a.test_result('alice', test_id=test['test_id'], output='合成结果')
    return target


def submit(a, target, audience=None, profiles=None):
    return a.submit('alice', **target, reason='核对选择', audience=audience,
                    profiles=profiles, request_key=str(uuid4()))['request_id']


def decide(a, request_id, decision='approve'):
    return a.decide(actor={'role':'admin','username':'reviewer'}, request_id=request_id, decision=decision,
                    reason='核对选择规则和样例', reviewed_tests=True, manual_quality_reason='人工逐句核对合成样例')


def test_personal_text_lightweight_then_shared_expansion_and_frozen_proof(authoring):
    a = authoring
    draft = sample(a, name='我的周报助手')
    personal = submit(a, draft)
    quality = a.review_detail(personal)['quality']
    assert quality['routing_simulation'] is None
    assert not quality['publication_evidence']['shared']['passed']
    assert not quality['publication_evidence']['shared']['blocked']
    decide(a, personal)
    shared = submit(a, draft, ['alice', 'bob'])
    details = a.review_detail(shared)
    report = details['quality']['routing_simulation']
    assert report['reasons'] == ['shared', 'expanded']
    assert report['version'] == '1.0.1' and report['content_hash'] == details['content_hash']
    assert not details['simulation_error'] and not report['blocked']
    assert {c['key'] for c in report['profiles'][0]['cases'] if c['status'] == 'passed'} == {
        'authorized', 'explicit', 'disabled', 'unrelated', 'ambiguous', 'unassigned', 'outdated', 'expired_turn'}
    assert 'bob' not in json.dumps(report) and '合成例子' not in json.dumps(report, ensure_ascii=False)
    assert 'routing_simulation' not in a.reviews('alice')['items'][0]
    assert a.store.config('user:bob')['value'] == {}
    assert decide(a, shared)['published_version'] == '1.0.1'
    assert a.review_detail(shared)['quality']['routing_simulation'] == report


@pytest.mark.parametrize('requirements', [
    {'all':['oa.workflow.read']},
    {'any':['oa.workflow.read', 'oa.addressbook.read']},
    {'database':{'all':['database.logs.query']}},
])
def test_business_profiles_isolated_and_not_claimed_executed(authoring, requirements):
    a = authoring
    target = sample(a, {'text':{}, 'restricted':requirements})
    lite = submit(a, target, profiles=['text'])
    assert a.review_detail(lite)['quality']['routing_simulation'] is None
    a.withdraw('alice', lite)
    request = submit(a, target, profiles=['restricted'])
    report = a.review_detail(request)['quality']['routing_simulation']
    assert not report['blocked'] and report['reasons'] == ['business']
    profile, = report['profiles']
    assert profile['profile'] == 'restricted' and profile['mode'] == 'separate'
    outcomes = {c['key']:c['status'] for c in profile['cases']}
    assert outcomes['explicit'] == 'untested'
    assert outcomes['authorized'] == outcomes['no_grant'] == outcomes['separate'] == 'passed'
    assert decide(a, request)['state'] == 'published'
    assert a.service.user_grants.get('alice') is None
    with closing(a.store.connect()) as db:
        for table in ('skill_bindings', 'skill_jobs'):
            assert not db.execute(f'SELECT 1 FROM {table}').fetchone()


def test_mixed_catalog_requires_disambiguation_and_never_falls_back_to_another_profile(authoring):
    a = authoring
    target = sample(a, {'use':{}, 'preview':{}, 'business':{'all':['oa.workflow.read']}})
    request = submit(a, target, ['alice', 'bob'])
    report = a.review_detail(request)['quality']['routing_simulation']
    assert not report['blocked'] and report['reasons'] == ['shared', 'business']
    cases = {row['profile']: {c['key']: c['status'] for c in row['cases']} for row in report['profiles']}
    assert cases['use']['ambiguous_profile'] == cases['preview']['ambiguous_profile'] == 'passed'
    assert cases['business']['separate'] == cases['business']['no_grant'] == 'passed'
    assert decide(a, request)['state'] == 'published'


def test_changed_picker_invalidates_confirmation(authoring, monkeypatch):
    a = authoring
    target = sample(a)
    request = submit(a, target, ['bob'])
    assert a.review_detail(request)['quality']['routing_simulation']['reasons'] == ['shared']
    monkeypatch.setattr(conversation_skills, '_pick', lambda *args: None)
    assert '结果已变化' in a.review_detail(request)['simulation_error']
    with pytest.raises(UserGrantConflict, match='结果已变化'):
        decide(a, request)
    assert a.review_detail(request)['state'] == 'submitted'
    decide(a, request, 'changes_requested')
    failed = submit(a, target, ['bob'])
    assert a.review_detail(failed)['quality']['routing_simulation']['blocked']
    with pytest.raises(UserGrantConflict, match='模拟未通过'):
        decide(a, failed)
    assert decide(a, failed, 'rejected')['state'] == 'rejected'


@pytest.mark.parametrize('change', ['remove', 'tamper'])
def test_missing_or_modified_evidence_cannot_be_approved(authoring, change):
    a = authoring
    request = submit(a, sample(a), ['alice', 'bob'])
    with closing(a.store.connect()) as db, db:
        frozen = json.loads(db.execute('SELECT snapshot_json FROM skill_review_quality WHERE request_id=?', (request,)).fetchone()[0])
        if change == 'remove':
            del frozen['routing_simulation']
        else:
            frozen['routing_simulation']['profiles'][0]['cases'].pop()
        db.execute('UPDATE skill_review_quality SET snapshot_json=? WHERE request_id=?', (json.dumps(frozen), request))
    with pytest.raises(UserGrantConflict, match='模拟记录缺失或结果已变化'):
        decide(a, request)
    assert not a.store.config('user:bob')['value']
    assert a.review_detail(request)['state'] == 'submitted'
