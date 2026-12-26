from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from threading import Thread
from uuid import uuid4

import pytest

from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.core.user_grants import UserGrantConflict
from agentbridge.workspace.application import WorkspaceApplication
from agentbridge.workspace.server import create_workspace_http_server, validate_workspace_server_config
from agentbridge.workspace.skill_issues import action
from tests.test_workspace import PASSWORD, FakeGateway, _service, _create_account, _free_port, _request, _cookies


def publish(a, target=None):
    if target is None:
        target = {}
    proposal = {'name':'周报助手', 'description':'整理输入', 'selection':{
        'use_when':'编写周报', 'not_for':'业务填报', 'output':'清单'}, 'instructions':'区分计划和完成。' + str(uuid4())}
    draft = a.save('alice', proposal=proposal, request_key=str(uuid4()), **target)
    target = {'draft_id':draft['draft_id'], 'expected_revision':draft['revision']}
    sample = a.test_start('alice', **target, profile='use', prompt='合成输入', request_key=str(uuid4()))
    a.test_result('alice', test_id=sample['test_id'], output='合成输出')
    request = a.submit('alice', **target, audience=['alice', 'bob'], request_key=str(uuid4()), reason='共享方法')
    a.decide(actor={'role':'admin', 'username':'reviewer'}, request_id=request['request_id'], decision='approve',
             reason='复核通过', reviewed_tests=True, manual_quality_reason='人工核对合成输入输出')
    return draft['skill_id'], target


@pytest.fixture
def published(tmp_path):
    service = _service(str(tmp_path))
    McpIdentityTokenStore(service.db_path).issue(user_subject='bob', expected_principal_ref='Bob')
    a = service.skill_authoring
    sid, draft = publish(a)
    return a, sid, draft


def feedback(a, sid, rating='incorrect'):
    binding = a.store.bind('bob', sid, 'use')
    row = a.workbench.feedback('bob', skill_id=sid, profile='use', rating=rating, binding_id=binding,
                               comment='私密原文-不可共享')
    return row['feedback_id'], binding


def preview(a, fid, category='facts'):
    return action(a, 'bob', {'action':'preview', 'feedback_id':fid, 'category':category})


def confirm(a, item):
    return action(a, 'bob', {'action':'share', 'preview_id':item['preview_id'], 'confirmed':True})


def inbox(a, target, **args):
    return action(a, 'alice', {'action':'inbox', **target, 'offset':0, **args})


def handle(a, draft, item, state, **args):
    return action(a, 'alice', {'action':'handle', **draft, 'issue_id':item['issue_id'],
                               'expected_issue_revision':item['revision'], 'state':state, **args})


def test_opt_in_redaction_concurrency_and_real_regression_editor(published):
    a, sid, draft = published
    fid, binding = feedback(a, sid)
    assert not inbox(a, draft)['items']
    first = preview(a, fid, 'format')
    second = preview(a, fid)
    assert not inbox(a, draft)['items']
    assert second['summary'] == {'summary':'事实或结论有误','profile':'use','version':'1.0.0'}
    with pytest.raises(UserGrantConflict):
        confirm(a, first)
    with ThreadPoolExecutor(2) as pool:
        result = list(pool.map(lambda _: confirm(a, second), range(2)))
    assert result[0] == result[1] == {**second['summary'], 'state':'new'}
    issue, = inbox(a, draft)['items']
    raw = json.dumps(issue, ensure_ascii=False)
    assert all(secret not in raw for secret in (fid, binding, 'bob', '私密原文', 'feedback_id', 'source', second['preview_id']))
    assert not a.workbench.inspect('alice', draft['draft_id'])['feedback']['items']
    working = handle(a, draft, issue, 'working')
    with pytest.raises(UserGrantConflict):
        handle(a, draft, issue, 'dismissed')
    with pytest.raises(UserGrantConflict):
        handle(a, draft, working, 'fixed', fixed_version='1.0.0')
    job = a.workbench.evaluate('alice', **draft, cases=[working['example']], request_key='regression')
    for _ in range(20):
        if not a.workbench.run_once(lambda *_: {'text':'计划'}):
            break
    fixed = a.workbench.set_regression('alice', **draft, job_id=job['job_id'])
    assert fixed['cases'][0]['prompt'] == working['example']['prompt']
    assert fid not in json.dumps(fixed)
    _, updated = publish(a, draft)
    with pytest.raises(UserGrantConflict):
        handle(a, draft, working, 'fixed', fixed_version='1.0.1')
    with pytest.raises(UserGrantConflict):
        handle(a, updated, working, 'fixed', fixed_version='1.0.2')
    assert handle(a, updated, working, 'fixed', fixed_version='1.0.1')['state'] == 'fixed'
    mine = action(a, 'bob', {'action':'mine', 'offset':0, 'skill_id':sid})
    assert mine['items'][0]['shared'] == {**second['summary'], 'state':'fixed', 'fixed_version':'1.0.1', 'revision':3, 'retest':'unverified'}
    assert 'alice' not in json.dumps(mine) and '私密原文' not in json.dumps(mine, ensure_ascii=False)


def test_other_members_and_forged_actions_cannot_access_any_side(published):
    a, sid, draft = published
    fid, _ = feedback(a, sid)
    item = preview(a, fid)
    for user in ('alice', 'other'):
        with pytest.raises(KeyError):
            action(a, user, {'action':'preview', 'feedback_id':fid, 'category':'facts'})
        with pytest.raises(KeyError):
            action(a, user, {'action':'share', 'preview_id':item['preview_id'], 'confirmed':True})
    with pytest.raises(ValueError):
        preview(a, fid, '私密原文')
    for args in ({'confirmed':False}, {'confirmed':1}, {'confirmed':True,'comment':'私密原文'}):
        with pytest.raises(ValueError):
            action(a, 'bob', {'action':'share', 'preview_id':item['preview_id'], **args})
    assert not inbox(a, draft)['items']
    confirm(a, item)
    issue, = inbox(a, draft)['items']
    for user in ('bob', 'other'):
        with pytest.raises(KeyError):
            action(a, user, {'action':'inbox', **draft, 'offset':0})
        with pytest.raises(KeyError):
            action(a, user, {'action':'handle', **draft, 'issue_id':issue['issue_id'],
                             'expected_issue_revision':1, 'state':'working'})
    with pytest.raises(ValueError):
        a.dispatch('bob', 'share', {'preview_id':item['preview_id']})
    _, other = publish(a)
    with pytest.raises(KeyError):
        handle(a, other, issue, 'working')
    assert handle(a, draft, issue, 'dismissed')['state'] == 'dismissed'


def test_revocation_and_republication_invalidate_previews(published):
    a, sid, draft = published
    fid, _ = feedback(a, sid)
    old = preview(a, fid)
    _, draft = publish(a, draft)
    with pytest.raises(UserGrantConflict):
        confirm(a, old)
    item = preview(a, fid)
    a.store.save('user:bob', {}, expected_revision=2, actor='admin', reason='撤销成员分配')
    with pytest.raises(KeyError):
        confirm(a, item)
    assert not action(a, 'bob', {'action':'mine', 'offset':0})['items']
    assert not inbox(a, draft)['items']


def test_distinct_pages_and_negative_trigger_seed(published):
    a, sid, draft = published
    for _ in range(21):
        row = a.workbench.feedback('bob', skill_id=sid, profile='use', rating='not_applicable')
        confirm(a, preview(a, row['feedback_id'], 'scope'))
    first = inbox(a, draft)
    rest = inbox(a, draft, offset=20)
    assert first['has_more'] and len(first['items']) == 20
    assert not rest['has_more'] and len(rest['items']) == 1
    assert len({i['issue_id'] for i in first['items'] + rest['items']}) == 21
    assert rest['items'][0]['example']['expected_trigger'] is False


def test_workspace_http_requires_session_and_csrf_and_preserves_owner(published):
    a, sid, draft = published
    fid, binding = feedback(a, sid)
    for user in ('alice', 'bob'):
        _create_account(a.service, user_subject=user, username=user, endpoint_key=user, client_type='web')
    with closing(WorkspaceApplication(service=a.service, gateway=FakeGateway())) as app:
        port = _free_port()
        origin = f'http://127.0.0.1:{port}'
        server = create_workspace_http_server(config=validate_workspace_server_config(
            host='127.0.0.1', port=port, public_base_url=origin, tls_cert=None, tls_key=None), application=app)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            auth = {}
            for user in ('alice', 'bob'):
                status, headers, _ = _request(port, 'POST', '/api/login', origin=origin,
                                              body={'username':user,'password':PASSWORD})
                assert status == 200
                cookies = _cookies(headers)
                auth[user] = {'cookies':cookies,'csrf':cookies['agentbridge_workspace_csrf']}
            def post(body, **access):
                status, _, result = _request(port, 'POST', '/api/skill-issues', origin=origin, body=body, **access)
                return status, result
            body = {'action':'preview', 'feedback_id':fid, 'category':'facts'}
            assert post(body)[0] == post(body, cookies=auth['bob']['cookies'])[0] == 401
            assert post(body, **auth['alice'])[0] == 404
            status, item = post(body, **auth['bob'])
            assert status == 200
            assert post({'action':'share', 'preview_id':item['preview_id'], 'confirmed':True}, **auth['bob'])[0] == 200
            status, data = post({'action':'inbox', **draft, 'offset':0}, **auth['alice'])
            assert status == 200
            assert all(secret not in json.dumps(data) for secret in (fid, binding, 'bob'))
            issue, = data['items']
            change = {'action':'handle', **draft, 'issue_id':issue['issue_id'], 'expected_issue_revision':1, 'state':'working'}
            assert post(change, **auth['bob'])[0] == 404
            assert post(change, **auth['alice'])[0] == 200
            assert post(change, **auth['alice'])[0] == 409
            assert post({'action':'mine', 'offset':0}, **auth['bob'])[1]['items'][0]['shared']['state'] == 'working'
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def test_retest_must_grade_published_version_after_fix_and_reopen_is_scoped(published):
    a, sid, draft = published
    fid, _ = feedback(a, sid)
    confirm(a, preview(a, fid))
    row = handle(a, draft, inbox(a, draft)['items'][0], 'working')
    _, updated = publish(a, draft)
    marked = handle(a, updated, row, 'fixed', fixed_version='1.0.1')
    assert marked['retest'] == 'unverified'

    def read():
        return action(a, 'bob', {'action':'mine', 'offset':0})['items'][0]['shared']

    def evaluate(case, outputs):
        job = a.workbench.evaluate('alice', **updated, cases=[case], repeats=2, request_key=str(uuid4()))
        answers = iter(outputs)
        for _ in range(20):
            if not a.workbench.run_once(lambda *_: {'text': next(answers)}):
                break
        assert a.workbench.jobs('alice',job['job_id'])['state'] == 'succeeded'
        return job['job_id']

    evaluate({**row['example'], 'excludes': []}, ['计划'] * 6)
    assert read()['retest'] == 'unverified'
    evaluate(row['example'], ['计划'] * 5 + ['已完成'])
    assert read()['retest'] == 'failed'
    job = evaluate(row['example'], ['计划'] * 6)
    assert read()['retest'] == 'passed'
    assert inbox(a, updated)['items'][0]['retest'] == 'passed'
    assert job not in str(read()) and 'prompt' not in str(read())
    with closing(a.store.connect()) as db, db:
        db.execute("UPDATE skill_jobs SET result_json=json_remove(result_json,'$.rows[5]') WHERE job_id=?", (job,))
    assert read()['retest'] == 'unverified'
    reopen = {'action':'reopen', 'feedback_id':fid, 'expected_issue_revision':3}
    with pytest.raises(KeyError):
        action(a, 'alice', reopen)
    assert action(a, 'bob', reopen)['state'] == 'reopened'
    with pytest.raises(UserGrantConflict):
        action(a, 'bob', reopen)
    reopened = inbox(a, updated)['items'][0]
    assert reopened['revision'] == 4 and 'retest' not in reopened
    assert handle(a, updated, reopened, 'working')['revision'] == 5


def test_builtin_category_is_confirmed_aggregated_and_revocable_before_share(published):
    a, _, _ = published
    member = 'bob'
    sid = 'oa-work-log'
    a.service.user_grants.save(member, ['oa.workflow.read'], expected_revision=0, actor='admin', reason='fixture')
    old = a.store.config('user:bob')
    a.store.save('user:bob',{**old['value'],sid:{'profiles':['preview']}},
                 expected_revision=old['revision'],actor='admin',reason='fixture')
    binding = a.store.bind(member, sid, 'preview')
    source = a.workbench.feedback(member, skill_id=sid, profile='preview', rating='incorrect',
                                  binding_id=binding, comment='私人说明')
    fid = source['feedback_id']
    mine = action(a, member, {'action':'mine', 'offset':0, 'skill_id':sid})
    assert mine['items'][0]['builtin'] and mine['items'][0]['shared'] is None
    pending = preview(a, fid)
    assert not a.workbench.metrics()['shared_categories']
    assert confirm(a, pending)['state'] == 'counted'
    assert confirm(a, pending)['state'] == 'counted'
    assert a.workbench.metrics()['shared_categories'] == [
        dict(skill_id=sid, profile='preview', version=source['version'], category='事实或结论有误', count=1)]
    assert not a.workbench.metrics('bob')['shared_categories']
    assert '私人说明' not in str(a.workbench.metrics())
    a.store.save('global', {sid:'disabled'},expected_revision=0,actor='admin',reason='fixture')
    with pytest.raises(KeyError):
        confirm(a, pending)


def test_reopened_issue_preserves_failed_baseline_and_needs_another_change(published):
    a, sid, draft = published
    fid, _ = feedback(a, sid)
    confirm(a, preview(a, fid))
    row = handle(a, draft, inbox(a, draft)['items'][0], 'working')
    _, updated = publish(a, draft)
    handle(a, updated, row, 'fixed', fixed_version='1.0.1')
    a.workbench.evaluate('alice', **updated, cases=[row['example']], request_key='failed')
    for _ in range(20):
        if not a.workbench.run_once(lambda *_: {'text':'已完成'}):
            break
    previous = {'version':'1.0.1', 'retest':'failed'}
    assert action(a, 'bob', {'action':'reopen', 'feedback_id':fid, 'expected_issue_revision':3})['last_fix'] == previous
    working = handle(a, updated, inbox(a, updated)['items'][0], 'working')
    assert working['last_fix'] == previous and not working['fix_candidate']
    with pytest.raises(UserGrantConflict):
        handle(a, updated, working, 'fixed', fixed_version='1.0.1')
    _, changed = publish(a, updated)
    assert handle(a, changed, working, 'fixed', fixed_version='1.0.2')['retest'] == 'unverified'
