from contextlib import closing
import json
from uuid import uuid4

import pytest

from agentbridge.core.central_service import CentralCapabilityService
from agentbridge.core.user_grants import UserGrantConflict
from agentbridge.workspace.skill_management import dispatch


PROPOSAL = {'name': '周报助手', 'description': '归纳输入', 'selection': {
    'use_when': '整理周报', 'not_for': '业务填报', 'output': '清单'}, 'instructions': '依据输入区分计划和完成。'}


@pytest.fixture
def author(tmp_path):
    service = CentralCapabilityService(home=str(tmp_path), base_url='http://oa.test')
    author = service.skill_authoring
    with closing(author.store.connect()) as db, db:
        db.executemany("""INSERT INTO workspace_accounts
            (account_id,username,password_hash,user_subject,endpoint_key,openclaw_session_key,state,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,'','')""",
            [(s, '会员' + s, '', s, s, s, 'active' if s != 'disabled' else 'disabled')
             for s in ['alice', 'bob', 'disabled'] + [f'user{i:03}' for i in range(110)]])
    return author


def draft(a, owner='alice', proposal=PROPOSAL, **target):
    saved = a.save(owner, proposal=proposal, request_key=str(uuid4()), **target)
    return {'draft_id': saved['draft_id'], 'expected_revision': saved['revision']}


def submit(a, target, owner='alice', profiles=('use',), audience=None, preview=None):
    for profile in profiles:
        sample = a.test_start(owner, **target, profile=profile, prompt='合成输入', request_key=str(uuid4()))
        a.test_result(owner, test_id=sample['test_id'], output='合成输出')
    data = dict(**target, profiles=list(profiles), audience=audience or [owner], request_key=str(uuid4()), reason='合成测试')
    if preview:
        return dispatch(a, owner, 'submit', {**data, 'expected_preview':preview['preview_id']})
    return a.submit(owner, **data)


def approve(a, request):
    return a.decide(actor={'role':'admin', 'username':'reviewer'}, request_id=request['request_id'], decision='approve',
                    reason='复核通过', reviewed_tests=True, manual_quality_reason='人工核对合成输入输出')


def test_preview_real_selection_and_privacy_before_submit_and_approval(author, monkeypatch):
    a = author
    from agentbridge.database.independent import IndependentDatabase
    def forbidden(*args, **kwargs):
        pytest.fail('选择预览不得调用业务、读取无关数据库目录或创建实际绑定')
    a.store.save('user:bob', {'log-review':{}}, expected_revision=0, actor='admin', reason='其他助手')
    monkeypatch.setattr(IndependentDatabase, 'catalog', forbidden)
    monkeypatch.setattr(a.store, 'bind', forbidden)
    monkeypatch.setattr(a.service, 'invoke', forbidden)
    target = draft(a)
    params = dict(**target, profiles=['use'], audience=['alice','bob'])
    first = dispatch(a, 'alice', 'release_preview', params)
    assert first['impact']['weekly_selected'] == 2
    assert first['impact']['model_prediction'] == 'not_run'
    other = draft(a, 'bob')
    published = approve(a, submit(a, other, 'bob'))
    assert published['state'] == 'published'
    second = dispatch(a, 'alice', 'release_preview', params)
    impact = second['impact']
    assert impact['name_conflicts'] == impact['weekly_conflicts'] == impact['weekly_lost'] == 1
    assert impact['weekly_selected'] == 1
    assert a.get('bob', other['draft_id'])['skill_id'] not in json.dumps(second)
    assert a.get('alice', target['draft_id'])['skill_id'] + '@1.0.0，模式：use' in impact['commands']['use']
    with pytest.raises(UserGrantConflict, match='重新预览'):
        submit(a, target, audience=params['audience'], preview=first)
    assert not a.reviews('alice')['items']
    request = submit(a, target, audience=params['audience'], preview=second)
    assert a.review_detail(request['request_id'])['quality']['recipient_impact'] == impact
    replacement = draft(a, 'bob', {**PROPOSAL, 'name':'私人方法敏感名称'}, **other)
    approve(a, submit(a, replacement, 'bob'))
    assert '私人方法敏感名称' not in json.dumps(dispatch(a, 'alice', 'release_preview', params), ensure_ascii=False)
    with pytest.raises(UserGrantConflict, match='接收人实际选择结果已变化'):
        approve(a, request)


def test_release_preview_modes_recipients_concurrent_assignment_and_empty_scope(author):
    a = author
    target = draft(a, proposal={**PROPOSAL,'profiles':{'use':{},'review':{}}})
    initial = dispatch(a, 'alice', 'release_preview', dict(**target, profiles=['use','review'], audience=['alice','bob']))
    assert initial['impact']['mode_required'] == 2
    assert sorted(initial['impact']['commands']) == ['review','use']
    approve(a, submit(a, target, profiles=('use','review'), audience=['bob','alice']))
    updated = draft(a, **target)
    recipients = dispatch(a, 'alice', 'recipients', updated)
    assert [s['subject'] for s in recipients['selected']] == ['alice','bob']
    data = dict(**updated, profiles=['use'], audience=['alice'])
    p = dispatch(a, 'alice', 'release_preview', data)
    assert p['version'] == '1.0.1' and p['removed'] == ['bob'] and p['added'] == []
    assert p['before']['alice'] == ['review','use']
    assert 'source_id' not in str(p)
    for audience in ([], ['disabled'], ['unknown']):
        with pytest.raises(ValueError):
            dispatch(a, 'alice', 'release_preview', {**data, 'audience': audience})
    with pytest.raises(ValueError):
        a.submit('alice', **updated, audience=[], reason='x', request_key='invalid')
    with pytest.raises(ValueError):
        dispatch(a, 'alice', 'submit', {**data, 'request_key':'invalid', 'reason':'x'})
    with closing(a.store.connect()) as db, db:
        db.execute("UPDATE skill_config SET value_json='{}' WHERE owner='user:bob'")
    with pytest.raises(UserGrantConflict, match='重新预览'):
        submit(a, updated, preview=p)
    new = dispatch(a, 'alice', 'release_preview', data)
    assert approve(a, submit(a, updated, preview=new))['published_version'] == '1.0.1'


def test_member_and_history_paging_private_unchanged_revisions(author):
    a = author
    target = draft(a)
    saved = approve(a, submit(a, target))
    assert a.get('alice', target['draft_id'])['revisions'][0]['published'] == [saved['published_version']]
    for i in range(102):
        target = draft(a, proposal={**PROPOSAL, 'instructions':f'输入 {i}'}, **target)
    page = dispatch(a, 'alice', 'recipients', dict(**target, query='会员user', limit=100))
    assert len(page['items']) == 100
    tail = dispatch(a, 'alice', 'recipients', dict(**target, query='会员user', cursor=page['next_cursor']))
    assert len(tail['items']) == 10 and not tail['has_more']
    assert dispatch(a, 'alice', 'recipients', dict(**target, query='USER109'))['items'][0]['subject'] == 'user109'
    with pytest.raises(ValueError):
        dispatch(a, 'alice', 'recipients', dict(**target, query='other', cursor=page['next_cursor']))
    for action in ('recipients', 'revision_page','revision_preview','release_preview'):
        with pytest.raises(KeyError):
            dispatch(a, 'bob', action, target)
    revisions = dispatch(a, 'alice', 'revision_page', target)
    assert len(revisions['items']) == 100 and revisions['has_more']
    assert dispatch(a, 'alice', 'revision_page', dict(**target,before=4))['items'][-1]['revision'] == 1
    first, = dispatch(a, 'alice', 'revision_page', dict(**target,target_revision=1))['items']
    assert first['published'] == ['1.0.0'] and not revisions['items'][0]['published']
    restore = dict(**target, target_revision=1)
    assert dispatch(a,'alice','revision_preview',restore)['bundle']['resources']['SKILL.md'] == PROPOSAL['instructions']
    assert a.get('alice', target['draft_id'])['revision'] == 103
    args = dict(**restore,request_key='restore')
    assert dispatch(a,'alice','restore',args)['revision'] == 104
    assert dispatch(a,'alice','restore',args)['revision'] == 104
    assert a.store.current(a.get('alice', target['draft_id'])['skill_id'])['manifest']['version'] == '1.0.0'
    with pytest.raises(UserGrantConflict):
        dispatch(a,'alice','restore',{**args,'request_key':'other'})


def test_jobs_stable_search_pending_and_atomic_adoption(author):
    a = author
    stamp = '2026-01-01T10:00:00+00:00'
    with closing(a.store.connect()) as db, db:
        for i in range(64):
            jid = str(uuid4())
            db.execute("""INSERT INTO skill_jobs VALUES (?,?,'generation','succeeded',?,'','{}',?,'[]',0,NULL,NULL,NULL,?,?)""",
                       (jid,'alice' if i < 63 else 'bob',jid, json.dumps({'candidate':PROPOSAL} if i else {}),stamp,stamp))
    first = dispatch(a, 'alice','jobs', {})
    second = dispatch(a, 'alice','jobs', {'cursor':first['next_cursor']})
    ids = [j['job_id'] for j in first['items']+second['items']]
    assert len(set(ids)) == 63 and ids == sorted(ids,reverse=True)
    with pytest.raises(ValueError):
        dispatch(a,'bob','jobs',{'cursor':first['next_cursor']})
    with pytest.raises(ValueError):
        dispatch(a,'alice','jobs',{'cursor':first['next_cursor'],'pending':True})
    filters = dict(query='周报',pending=True,limit=100)
    items = dispatch(a,'alice','jobs',filters)['items']
    assert len(items) == 62
    saved = dispatch(a,'alice','adopt',dict(job_id=items[0]['job_id'],request_key='adopt'))
    partial = dict(candidate_job_id=items[1]['job_id'], request_key='partial',draft_id=saved['draft_id'],
                   expected_revision=2, proposal={**PROPOSAL,'instructions':'补充合成条件'})
    with pytest.raises(UserGrantConflict):
        dispatch(a,'alice','save',partial)
    assert len(dispatch(a,'alice','jobs',filters)['items']) == 61
    with pytest.raises(ValueError):
        dispatch(a,'bob','save',partial)
    partial['expected_revision'] = 1
    assert dispatch(a,'alice','save',partial)['revision'] == 2
    assert dispatch(a,'alice','save',partial)['revision'] == 2
    assert len(dispatch(a,'alice','jobs',filters)['items']) == 60
    assert len(dispatch(a,'alice','jobs',{**filters,'pending':False})['items']) == 62
