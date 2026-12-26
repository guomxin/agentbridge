import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from agentbridge.core.central_service import CentralCapabilityService
from agentbridge.core.business_skills import skill_catalog, SkillRejected, SkillStore
from agentbridge.core.user_grants import UserGrantConflict


class SkillAuthoringTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.s=CentralCapabilityService(home=self.tmp.name,base_url='http://oa.test')
        self.a=self.s.skill_authoring
        self.proposal={'name':'周报方法','description':'归纳输入事项','selection':{'use_when':'整理周报','not_for':'提交业务表单','output':'完成、风险、下周计划'},'instructions':'仅使用用户输入。没有依据时注明未知。按完成、风险、计划归纳。'}
        self.admin={'username':'reviewer','role':'admin'}

    def draft(self):
        return self.a.save('alice',proposal=self.proposal,request_key=str(uuid4()))

    def sample(self,d):
        t=self.a.test_start('alice',draft_id=d['draft_id'],expected_revision=d['revision'],profile='use',prompt='合成例子：修复一个缺陷',request_key=str(uuid4()))
        self.a.test_result('alice',test_id=t['test_id'],output='完成：修复缺陷。风险与计划：未知。')
        return t

    def submit(self,d):
        self.sample(d)
        return self.a.submit('alice',draft_id=d['draft_id'],expected_revision=d['revision'],request_key=str(uuid4()),reason='个人使用')

    def approve(self,r,**kw):
        return self.a.decide(actor=self.admin,request_id=r['request_id'],decision='approve',reason='已复核',reviewed_tests=True,manual_quality_reason='人工逐句核对合成样例与方法',**kw)

    def test_no_grants_user_private_draft_and_publication(self):
        d=self.draft()
        self.assertIsNone(self.s.user_grants.get('alice'))
        self.assertEqual(self.a.list('bob')['items'],[])
        with self.assertRaises(KeyError):self.a.get('bob',d['draft_id'])
        with self.assertRaises(KeyError):self.a.export('bob',d['draft_id'])
        r=self.submit(d)
        self.assertEqual(skill_catalog(self.s,'alice')['items'],[])
        with self.assertRaises(PermissionError): self.a.decide(actor={'role':'viewer'},request_id=r['request_id'],decision='approve',reason='x')
        with self.assertRaises(ValueError): self.a.dispatch('alice','decide',{})
        self.approve(r)
        self.assertEqual(skill_catalog(self.s,'alice')['items'][0]['version'],'1.0.0')
        self.assertEqual(skill_catalog(self.s,'bob')['items'],[])
        self.assertIsNone(self.s.user_grants.get('alice'))
        self.s.skills.bind('alice',d['skill_id'],'use')

    def test_preview_matches_published_catalog_and_frozen_review_profiles(self):
        from agentbridge.core.conversation_skills import preview, shared_catalog
        d = self.draft()
        modes = self.a.workbench.inspect("alice", d["draft_id"])["conversation_modes"]
        self.assertEqual(modes["use"]["mode"], "text")
        request = self.submit(d)
        self.assertEqual(self.a.review_detail(request["request_id"])["conversation_modes"], modes)
        self.approve(request)
        self.assertEqual([item["id"] for item in shared_catalog(self.s, "alice")["items"]], [d["skill_id"]])
        for sid, profile, expected in (("log-review", "review", "logs"), ("oa-pending", "single", "task")):
            bundle = self.s.skills.registry.get(sid)
            self.assertEqual(preview(self.s, bundle)[profile]["mode"], expected)
            self.assertEqual(preview(self.s, {**bundle, "content_hash": "new"})[profile]["mode"], "separate")
        self.assertIsNone(self.s.user_grants.get("alice"))

    def test_idempotency_and_revision(self):
        args={'proposal':self.proposal,'request_key':'one'}
        d=self.a.save('alice',**args)
        self.assertEqual(d,self.a.save('alice',**args))
        with self.assertRaises(UserGrantConflict):self.a.save('alice',proposal={**self.proposal,'name':'other'},request_key='one')
        with self.assertRaises(UserGrantConflict):self.a.save('alice',draft_id=d['draft_id'],expected_revision=7,proposal=self.proposal,request_key='two')
        with self.assertRaises(ValueError):self.a.test_start('alice',draft_id=d['draft_id'],expected_revision=None,profile='use',prompt='x',request_key='t')

    def test_explicit_empty_profiles_cannot_submit_every_eligible_profile(self):
        draft = self.a.save('alice', proposal={**self.proposal, 'profiles': {'preview': {}, 'fill': {}}}, request_key='save-two')
        target = {'draft_id': draft['draft_id'], 'expected_revision': 1}
        for profile in ('preview', 'fill'):
            sample = self.a.test_start('alice', **target, profile=profile, prompt='合成输入', request_key=profile)
            self.a.test_result('alice', test_id=sample['test_id'], output='合成回答')
        data = {**target, 'reason': '个人使用', 'request_key': 'publish'}
        with self.assertRaisesRegex(ValueError, '申请模式无效'):
            self.a.dispatch('alice', 'submit', {**data, 'profiles': []})
        self.assertEqual(self.a.reviews('alice')['items'], [])
        request = self.a.dispatch('alice', 'submit', data)
        self.assertCountEqual(self.a.review_detail(request['request_id'])['profiles'], ['preview', 'fill'])
        self.assertFalse(request['published'])

    def test_publication_coverage_survives_bounded_history_and_resets_per_revision(self):
        proposal = {**self.proposal, 'profiles': {'preview': {}, 'fill': {}}}
        draft = self.a.save('alice', proposal=proposal, request_key='coverage')
        for index, profile in enumerate(['preview'] + ['fill'] * 30):
            sample = self.a.test_start('alice', draft_id=draft['draft_id'], expected_revision=1,
                                       profile=profile, prompt='合成样例', request_key=f'coverage-{index}')
            self.a.test_result('alice', test_id=sample['test_id'], output='区分完成和计划。')
        detail = self.a.get('alice', draft['draft_id'])
        self.assertEqual(len(detail['tests']), 30)
        self.assertEqual({test['profile'] for test in detail['tests']}, {'fill'})
        self.assertEqual(detail['tested_profiles'], ['fill', 'preview'])
        request = self.a.submit('alice', draft_id=draft['draft_id'], expected_revision=1,
                                request_key='preview-only', reason='仅申请预览', profiles=['preview'])
        self.assertEqual(self.a.review_detail(request['request_id'])['profiles'], ['preview'])
        self.assertEqual(list(self.a.review_detail(request["request_id"])["conversation_modes"]), ["preview"])
        self.a.withdraw('alice', request['request_id'])
        self.a.save('alice', draft_id=draft['draft_id'], expected_revision=1,
                    proposal={**proposal, 'instructions': '新修订需重新试用。'}, request_key='coverage-revision')
        self.a.test_start('alice', draft_id=draft['draft_id'], expected_revision=2,
                          profile='preview', prompt='未返回的样例', request_key='coverage-running')
        self.assertEqual(self.a.get('alice', draft['draft_id'])['tested_profiles'], [])
        with self.assertRaises(KeyError): self.a.get('bob', draft['draft_id'])

    def test_snapshot_and_evidence_are_frozen(self):
        d=self.draft();r=self.submit(d)
        self.sample(d)
        updated=self.a.save('alice',draft_id=d['draft_id'],expected_revision=1,proposal={**self.proposal,'name':'changed'},request_key='edit')
        detail=self.a.review_detail(r['request_id'])
        self.assertEqual(detail['bundle']['manifest']['name'],'周报方法')
        self.assertEqual(len(detail['tests']),1)
        self.approve(r)
        self.assertEqual(self.s.skills.current(d['skill_id'])['manifest']['name'],'周报方法')
        with self.assertRaises(ValueError):self.a.submit('alice',draft_id=d['draft_id'],expected_revision=updated['revision'],request_key='submit2',reason='new')

    def test_atomic_audit_failure_and_human_review_required(self):
        d=self.draft();r=self.submit(d)
        with self.assertRaises(ValueError):self.a.decide(actor=self.admin,request_id=r['request_id'],decision='approve',reason='x')
        def fail(*args):raise RuntimeError('audit failure')
        with self.assertRaises(RuntimeError):self.approve(r,audit_callback=fail)
        self.assertEqual(self.a.review_detail(r['request_id'])['state'],'submitted')
        self.assertEqual(skill_catalog(self.s,'alice')['items'],[])
        self.assertEqual(self.s.skills.config('user:alice')['revision'],0)

    def test_withdraw_and_reject_do_not_publish(self):
        d=self.draft();r=self.submit(d)
        with self.assertRaises(KeyError):self.a.withdraw('bob',r['request_id'])
        self.a.withdraw('alice',r['request_id'])
        with self.assertRaises(UserGrantConflict):self.approve(r)
        r=self.submit(d)
        self.a.decide(actor=self.admin,request_id=r['request_id'],decision='changes_requested',reason='补充示例')
        self.assertEqual(skill_catalog(self.s,'alice')['items'],[])

    def test_update_preserves_old_binding_and_approved_audience(self):
        d=self.draft();self.approve(self.submit(d));binding=self.s.skills.bind('alice',d['skill_id'],'use')
        d2=self.a.save('alice',draft_id=d['draft_id'],expected_revision=1,proposal={**self.proposal,'instructions':'新版方法'},request_key='v2')
        self.approve(self.submit(d2))
        restarted=SkillStore(self.s.db_path)
        self.assertEqual(restarted.binding('alice',binding)['version'],'1.0.0')
        self.assertEqual(restarted.current(d['skill_id'])['manifest']['version'],'1.0.1')
        with self.assertRaises(SkillRejected):restarted.save('user:bob',{d['skill_id']:{'profiles':['use']}},expected_revision=0,actor='admin',reason='bypass')

    def test_concurrent_approval_publishes_once(self):
        d=self.draft();r=self.submit(d)
        with ThreadPoolExecutor(2) as pool:results=list(pool.map(lambda _:self.approve(r),range(2)))
        self.assertEqual([x['published_version'] for x in results],['1.0.0','1.0.0'])
        self.assertEqual(self.s.skills.config('user:alice')['revision'],1)

    def test_open_review_cannot_restore_revoked_recipient_or_erase_new_assignment(self):
        from agentbridge.core.mcp_identities import McpIdentityTokenStore
        McpIdentityTokenStore(self.s.db_path).issue(user_subject='bob', expected_principal_ref='Bob')
        draft = self.draft()
        sid = draft['skill_id']
        self.sample(draft)
        def share(key):
            return self.a.submit('alice', draft_id=draft['draft_id'], expected_revision=1, request_key=key,
                                 reason='共享周报', audience=['alice', 'bob'])
        self.approve(share('first'))
        binding = self.s.skills.bind('bob', sid, 'use')
        request = share('update')
        rid = request['request_id']
        seen = self.a.review_detail(rid)
        self.assertFalse(seen['assignment_check']['blocked'])
        self.assertEqual(seen['quality']['audience_diff']['added'], [])
        removed = self.s.skills.save('user:bob', {}, expected_revision=1, actor='admin', reason='撤销分配')
        with self.assertRaisesRegex(UserGrantConflict, '分配已变化'):
            self.approve(request, audit_callback=lambda *_: self.fail('不能记录成功审批'))
        detail = self.a.review_detail(rid)
        self.assertEqual(detail['state'], 'submitted')
        self.assertEqual(detail['quality'], seen['quality'])
        self.assertEqual(detail['assignment_check']['changes'], [
            {'subject':'bob', 'submitted':{'profiles':['use'], 'source_id':'', 'detail':'standard'}, 'current':None}])
        self.assertEqual(self.s.skills.config('user:bob'), removed)
        self.assertEqual(self.s.skills.config('user:alice')['revision'], 1)
        self.assertEqual(self.s.skills.current(sid)['manifest']['version'], '1.0.0')
        with self.assertRaises(SkillRejected):
            self.s.skills.bind('bob', sid, 'use')
        self.a.withdraw('alice', rid)
        private = self.submit(draft)
        self.s.skills.save('user:bob', {sid:{}}, expected_revision=2, actor='admin', reason='重新分配')
        with self.assertRaisesRegex(UserGrantConflict, '分配已变化'):
            self.approve(private)
        self.assertIn(sid, self.s.skills.config('user:bob')['value'])
        self.a.decide(actor=self.admin, request_id=private['request_id'], decision='changes_requested', reason='核对分配')
        self.assertEqual(self.approve(share('reviewed'))['published_version'], '1.0.1')
        with self.assertRaises(SkillRejected):
            self.s.skills.binding('bob', binding)

    def test_mode_and_default_changes_require_new_review_but_unrelated_edits_do_not(self):
        draft = self.a.save('alice', proposal={**self.proposal, 'profiles': {'preview': {}, 'fill': {}}}, request_key='two')
        sid = draft['skill_id']
        target = {'draft_id': draft['draft_id'], 'expected_revision': 1}
        for profile in ('preview', 'fill'):
            sample = self.a.test_start('alice', **target, profile=profile, prompt='合成输入', request_key=profile)
            self.a.test_result('alice', test_id=sample['test_id'], output='合成回答')
        def submit():
            return self.a.submit('alice', **target, reason='复核', request_key=str(uuid4()))
        self.approve(submit())
        settings = {'profiles':['preview']}
        for rev, update in enumerate(({}, {'detail':'brief'}, {'source_id':'limited'}), 1):
            request = submit()
            settings.update(update)
            saved = self.s.skills.save('user:alice', {sid:settings}, expected_revision=rev, actor='admin', reason='更新设置')
            with self.assertRaisesRegex(UserGrantConflict, '分配已变化'):
                self.approve(request)
            self.assertEqual(self.s.skills.config('user:alice'), saved)
            self.a.withdraw('alice', request['request_id'])
        request = submit()
        detail = self.a.review_detail(request['request_id'])
        self.assertEqual(detail['quality']['audience_diff']['profile_changes'], [
            {'subject':'alice', 'before':['preview'], 'after':['fill', 'preview']}])
        self.s.skills.save('user:alice', {sid:settings, 'log-review':{}}, expected_revision=4, actor='admin', reason='其他助手')
        self.assertEqual(self.approve(request)['published_version'], '1.0.1')
        values = self.s.skills.config('user:alice')['value']
        self.assertIn('log-review', values)
        self.assertEqual(values[sid]['detail'], 'brief')
        self.assertEqual(values[sid]['source_id'], 'limited')
        self.assertIsNone(self.a.review_detail(request['request_id'])['assignment_check'])

    def test_legacy_review_without_assignment_snapshot_requires_resubmission(self):
        draft = self.draft()
        self.approve(self.submit(draft))
        request = self.submit(draft)
        rid = request['request_id']
        with closing(self.s.skills.connect()) as db, db:
            db.execute("UPDATE skill_review_quality SET snapshot_json=json_remove(snapshot_json,'$.assignment_snapshot') WHERE request_id=?", (rid,))
        self.assertTrue(self.a.review_detail(rid)['assignment_check']['blocked'])
        with self.assertRaisesRegex(UserGrantConflict, '缺少提交时的分配记录'):
            self.approve(request)
        self.a.decide(actor=self.admin, request_id=rid, decision='rejected', reason='重新核对')
        self.assertEqual(self.approve(self.submit(draft))['published_version'], '1.0.1')

    def test_automatic_requires_opt_in_and_no_automatic_publication(self):
        with self.assertRaises(PermissionError):self.a.save('alice',proposal=self.proposal,request_key='auto',provenance={'kind':'automatic','scope':'test'})
        self.a.preferences('alice',value={'auto_draft':True},expected_revision=0)
        self.a.workbench.scopes('alice',scope='test',enabled=True)
        d=self.a.save('alice',proposal=self.proposal,request_key='auto',provenance={'kind':'automatic','scope':'test'})
        self.assertFalse(d['published']);self.assertEqual(self.a.reviews('alice')['items'],[])
        with self.assertRaises(UserGrantConflict):self.a.preferences('alice',value={'auto_draft':False},expected_revision=0)

    def test_import_revalidates_and_drops_identity_and_history(self):
        d=self.draft();export=self.a.export('alice',d['draft_id'])
        original = self.a.get('alice', d['draft_id'])
        self.assertEqual(export['source'], {'skill_id': original['skill_id'], 'revision': original['revision'],
            'content_hash': original['bundle']['content_hash'], 'manifest': original['bundle']['manifest']})
        imported=self.a.save('bob',proposal=export['proposal'],request_key='import',provenance={'kind':'import'})
        self.assertNotEqual(d['skill_id'],imported['skill_id'])
        self.assertEqual(self.a.get('bob',imported['draft_id'])['tests'],[])
        for bad in [{'references':{'../../escape.md':'x'}},{'instructions':'Bearer abcdefghijklmnopqrstuvwxyz'},{'profiles':{'bad':{'all':['made.up']}}}]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):self.a.save('alice',proposal={**self.proposal,**bad},request_key=str(uuid4()))

    def test_archive_pending_is_rejected(self):
        d=self.draft();r=self.submit(d)
        with self.assertRaises(UserGrantConflict):self.a.archive('alice',draft_id=d['draft_id'],expected_revision=1)
        self.a.withdraw('alice',r['request_id']);self.a.archive('alice',draft_id=d['draft_id'],expected_revision=1)
        with self.assertRaises(ValueError):self.a.save('alice',draft_id=d['draft_id'],expected_revision=1,proposal=self.proposal,request_key='archive-edit')

    def test_restore_requires_new_review_and_retains_publication(self):
        d=self.draft();self.approve(self.submit(d))
        self.a.archive('alice',draft_id=d['draft_id'],expected_revision=1)
        restored=self.a.restore('alice',draft_id=d['draft_id'],expected_revision=1,target_revision=1,request_key='restore')
        self.assertEqual(restored['revision'],2)
        self.assertEqual(self.s.skills.current(d['skill_id'])['manifest']['version'],'1.0.0')
        self.assertEqual(self.a.restore('alice',draft_id=d['draft_id'],expected_revision=1,target_revision=1,request_key='restore'),restored)
        with self.assertRaises(ValueError):self.a.submit('alice',draft_id=d['draft_id'],expected_revision=2,request_key='new',reason='restore')

    def test_auto_dedup_budget_and_disable(self):
        self.a.preferences('alice',value={'auto_draft':True},expected_revision=0)
        self.a.workbench.scopes('alice',scope='test',enabled=True)
        args={'proposal':self.proposal,'provenance':{'kind':'automatic','scope':'test'}}
        d=self.a.save('alice',request_key='auto1',**args)
        self.assertEqual(self.a.save('alice',request_key='auto2',**args),d)
        for i in range(2):self.a.save('alice',proposal={**self.proposal,'name':str(i)},provenance={'kind':'automatic','scope':'test'},request_key=str(i))
        with self.assertRaises(ValueError):self.a.save('alice',proposal={**self.proposal,'name':'fourth'},provenance={'kind':'automatic','scope':'test'},request_key='fourth')
        self.a.preferences('alice',value={'auto_draft':False},expected_revision=1)
        with self.assertRaises(PermissionError):self.a.save('alice',request_key='auto3',**args)

    def test_private_published_metadata_is_not_visible_to_other_users(self):
        d=self.draft();self.approve(self.submit(d))
        with self.assertRaises(SkillRejected):self.s.skills.available_item('bob',d['skill_id'],'use')
        self.s.skills.record_load('bob',d['skill_id'],'use','SKILL.md',{'status':'rejected'})
        self.assertEqual(self.s.skills.load_history('bob')[0]['name'],'未知业务助手')

    def test_shared_publication_to_identity_without_grants_and_audience_reduction(self):
        from agentbridge.core.mcp_identities import McpIdentityTokenStore
        McpIdentityTokenStore(self.s.db_path).issue(user_subject='bob',expected_principal_ref='Bob')
        d=self.draft();self.sample(d)
        r=self.a.submit('alice',draft_id=d['draft_id'],expected_revision=1,request_key='share',reason='共享方法',audience=['alice','bob'])
        self.approve(r)
        binding=self.s.skills.bind('bob',d['skill_id'],'use')
        self.assertIsNone(self.s.user_grants.get('bob'))
        self.assertEqual(skill_catalog(self.s,'bob')['items'][0]['id'],d['skill_id'])
        d2=self.a.save('alice',draft_id=d['draft_id'],expected_revision=1,proposal={**self.proposal,'instructions':'更新的方法'},request_key='revised')
        self.approve(self.submit(d2))
        self.assertEqual(skill_catalog(self.s,'bob')['items'],[])
        with self.assertRaises(SkillRejected):self.s.skills.binding('bob',binding)
        self.assertIsNone(self.s.user_grants.get('bob'))
