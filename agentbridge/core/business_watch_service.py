"""Owned business watches. Background observations never extend user activity."""
from __future__ import annotations

import base64
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import time

from agentbridge.core.business_content_identity import principal_binding
from agentbridge.core import business_watch_authority as approval
from agentbridge.core.capability import CapabilitySpec
from agentbridge.core.business_watches import BusinessWatchError, BusinessWatchStore, WATCH_STATES
from agentbridge.core.oa_digest_settings import telegram_private_label
from agentbridge.core.user_grants import WATCH_PERMISSION as WATCH_PERMISSION, WATCH_PERMISSIONS

STATE_CAPABILITY = 'oa.workflow.state.get'


def watch_state_capability():
    return CapabilitySpec(name=STATE_CAPABILITY, version='0.1.0',
        description='Read the exact owned OA workflow state from a short-lived source reference.',
        input_schema={'type':'object','additionalProperties':False,
            'properties':{'target_ref':{'type':'string','minLength':1,'maxLength':8192}},
            'required':['target_ref']}, output_schema={'type':'object'}, effect='read',
        adapter='seeyon-central', workflow='workflow-state-v1')


def _now():
    return datetime.now(timezone.utc)


def public_watch(value):
    fields = {'watch_id','title','state','version','created_at','updated_at','expires_at',
        'interval_seconds','allow_mark_read','last_checked_at','next_check_at','last_error_code',
        'pause_reason','last_verified_at','last_source_observed_at','last_check_status',
        'observation_seq','change_seq','last_success_at','change_sequence','consecutive_failures'}
    result = {k:deepcopy(v) for k,v in value.items() if k in fields}
    result['snapshot'] = deepcopy(value.get('last_snapshot'))
    result['event_types'] = list(value.get('rules') or [])
    result['endpoint_ids'] = list(value.get('endpoints') or [])
    return result


class BusinessWatchService:
    def __init__(self, service):
        self.service = service
        self.store = BusinessWatchStore(service.db_path)
        self.store.authority = approval
        from agentbridge.core.business_watch_controls import BusinessWatchControls
        self.controls=BusinessWatchControls(service.db_path)
        from agentbridge.core.business_watch_notifications import on_watch_change
        self.store.on_change=lambda connection,event,watch:on_watch_change(service,connection,event,watch)

    def _recipient_endpoints(self, subject):
        endpoints = self.service.tasks.list_endpoints(user_subject=subject, active_only=True, limit=500)
        with self.service.tasks._connect() as db:
            db.execute("BEGIN")
            return [dict(e, _proof=proof) for e in endpoints
                    if (proof := approval.endpoint_proof(db, subject, e["endpoint_id"]))]

    def _authority(self, subject):
        with self.service.tasks._connect() as db:
            return approval.authority(db, subject)

    def _allow_observation(self, subject, watch):
        self.require_permission(subject)
        self._session(subject, principal=watch["principal_ref"])
        with self.service.tasks._connect() as db:
            db.execute("BEGIN")
            wid = watch["watch_id"]
            approval.check_authority(db, subject, wid)
            current = self.store._owned(db, wid, subject)
            if (current["version"] != watch["version"] or self.store._state(current, self.store._now()) != "active"
                    or not current["allow_mark_read"] or self.controls.is_paused(subject, connection=db)):
                raise BusinessWatchError("WATCH_VERSION_CHANGED", "关注已变化，本轮不再读取。", status=409)

    def options(self,subject):
        try: self.require_permission(subject)
        except PermissionError:
            return {'enabled':False,'endpoints':[],'message':'尚未开通流程持续跟踪，请联系管理员。'}
        labels={'telegram':'Telegram','openclaw-weixin':'微信','wechat':'微信','weixin':'微信'}
        owned=[e for e in self._recipient_endpoints(subject)
            if e['client_type'] in labels]
        channel_counts,display_counts={},{}
        for endpoint in owned:
            channel=labels[endpoint['client_type']]
            channel_counts[channel]=channel_counts.get(channel,0)+1
            name=endpoint.get('label')
            name=name.strip()[:120] if isinstance(name,str) else ''
            if name==channel: name=''
            if (endpoint['agent_host'] == 'pi' and endpoint['client_type'] == 'telegram'
                    and name.casefold() in {'', 'telegram', 'telegram 私聊'}):
                display = telegram_private_label(endpoint['agent_host'])
            else:
                display = f'{channel} · {name}' if name else channel
            endpoint['_watch_display'] = display
            endpoint['_watch_named'] = display != channel
            display_counts[endpoint['_watch_display']]=display_counts.get(endpoint['_watch_display'],0)+1
        endpoints=[]
        for endpoint in owned:
            display=endpoint['_watch_display']
            if display_counts[display]>1 or (not endpoint['_watch_named'] and channel_counts[labels[endpoint['client_type']]]>1):
                length=8
                identity=endpoint['endpoint_id']
                while length<len(identity) and any(other['endpoint_id']!=identity and
                    other['endpoint_id'].startswith(identity[:length]) for other in owned):
                    length+=4
                display+=f' · {identity[:length]}'
            endpoints.append({'endpoint_id':endpoint['endpoint_id'],'client_type':endpoint['client_type'],'label':display})
        return {'enabled':True,'endpoints':endpoints,'backgroundPaused':self.controls.is_paused(subject),
            'recipient_choices':{e['endpoint_id']: approval.choice_id(e['endpoint_id'], e['_proof']) for e in owned},
            'defaults':{'interval_seconds':3600,'expires_in_days':7,'event_types':['nodes','handlers','ended']},
            'readNotice':'检查可能将事项标为已读。'}

    def _public(self,subject,value):
        result=public_watch(value)
        result['background_paused']=self.controls.is_paused(subject)
        if value.get('endpoints'):
            with self.service.tasks._connect() as db:
                db.execute("BEGIN")
                unavailable = approval.unavailable(db, subject, value["watch_id"], value["endpoints"])
                if unavailable:
                    result["unavailable_endpoint_ids"] = unavailable
        if result['background_paused']: result['next_check_at']=None
        return result

    def _allow_check(self,subject):
        if self.controls.is_paused(subject):
            raise BusinessWatchError('WATCH_ADMIN_PAUSED','管理员已暂停关注检查，请稍后再试。',status=409)

    @property
    def system_instance(self):
        return 'sha256:' + hashlib.sha256(self.service.adapter.base_url.encode()).hexdigest()

    def require_permission(self, subject):
        for permission in WATCH_PERMISSIONS:
            self.service.user_grants.require(subject, permission)

    def _session(self, subject, *, principal=None):
        session = self.service.sessions.find(user_subject=subject, system_id='oa')
        binding = principal_binding(session) if session else None
        if not session or session['state'] != 'active' or not binding:
            raise BusinessWatchError('WATCH_SESSION_UNAVAILABLE','OA登录已失效，请重新登录后恢复关注。',status=401)
        if principal is not None and binding != principal:
            raise BusinessWatchError('WATCH_PRINCIPAL_CHANGED','OA账号已变化，原关注已暂停。',status=403)
        return session, binding

    def _pack(self, purpose, subject, value):
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',',':')).encode()
        encrypted = self.service.session_states.protector.protect(raw,
            context=f'business-watch:{purpose}:v1:{subject}'.encode())
        return base64.urlsafe_b64encode(encrypted).decode()

    def _unpack(self, purpose, subject, token):
        try:
            if not isinstance(token,str) or not 1 <= len(token) <= 8192:
                raise ValueError()
            value = self.service.session_states.protector.unprotect(
                base64.b64decode(token.encode(),altchars=b'-_',validate=True),
                context=f'business-watch:{purpose}:v1:{subject}'.encode())
            return json.loads(value)
        except Exception as exc:
            raise BusinessWatchError('WATCH_REFERENCE_INVALID','来源引用已失效，请重新查询。',status=400) from exc

    def target_reference(self, record, row):
        """Called only on rows retained by the authenticated history service."""
        source = row.get('_source') or {}
        fields = ('affair_id','summary_id','process_id','case_id')
        if any(not isinstance(source.get(k),str) or not re.fullmatch(r'-?\d{1,20}',source[k]) for k in fields):
            return None
        return self._pack('target',record['user_subject'],{
            'version':2,'authority':self._authority(record['user_subject']),
            'session_id':record['session_id'],'principal_ref':record['principal_ref'],
            'system_instance':self.system_instance,'expires_at':record['expires_at'],
            'created_at':record['created_at'],
            'source':{**{k:source[k] for k in fields},'title':row['title']},
            'collection':record['query']['collection']})

    def resolve_reference(self, subject, target_ref):
        value = self._unpack('target', subject, target_ref)
        self._reference_session(subject, value)
        return value

    def _reference_session(self, subject, value):
        session, principal = self._session(subject)
        try:
            valid = (value['version']==2 and value['authority'] and value['authority']==self._authority(subject)
                and value['session_id']==session['session_id']
                and value['principal_ref']==principal and value['system_instance']==self.system_instance
                and datetime.fromisoformat(value['expires_at']) > _now())
        except (KeyError,TypeError,ValueError):
            valid = False
        if not valid:
            raise BusinessWatchError('WATCH_REFERENCE_EXPIRED','原查询或账号已变化，请重新查询后关注。',status=409)
        return session

    def _observe(self, subject, source, collection, *, principal, background=False, context=None, guard=None):
        """Only fixed adapter reads; no invoke activity, login card, model or retry."""
        from agentbridge.adapters.seeyon_watch import read_workflow_state
        from agentbridge.adapters.seeyon_central import SeeyonLoginRequired
        from agentbridge.browser.read_budget import read_deadline_scope
        session, _ = self._session(subject, principal=principal)
        trace = None
        if context is None:
            trace,_ = self.service.runtime_governance.ensure_trace(user_subject=subject,
                request_id='watch-check:'+__import__('uuid').uuid4().hex,
                request_kind='read',system_id='oa',capability_name=STATE_CAPABILITY)
        trace_id = context.trace_id if context else trace['trace_id']
        try:
            with read_deadline_scope(time.monotonic()+(15 if background else 30)), self.service._session_lock(
                session['session_id'],wait_seconds=0.05 if background else 1,
                trace_id=trace_id,purpose='business_watch'):
                current,binding = self._session(subject,principal=principal)
                if (current['session_id'] != session['session_id'] or
                    current.get('authority_generation') != session.get('authority_generation')):
                    raise BusinessWatchError('WATCH_SESSION_CHANGED','OA会话已变化，请稍后重新核对。',status=409)
                state = self.service.session_states.load(current['session_id'])
                if state is None:
                    raise BusinessWatchError('WATCH_SESSION_UNAVAILABLE','OA登录材料不可用，请重新登录。',status=401)
                with ExitStack() as stack:
                    factory = self.service._oa_read_factory(current, self.service.worker_factory, state)
                    worker = stack.enter_context(factory(current, self.service.adapter))
                    worker.restore_session_state(state)
                    scope = getattr(self.service.adapter,'capability_scope',None)
                    if callable(scope): stack.enter_context(scope(worker))
                    probe = self.service.adapter.probe_business_draft_session(worker)
                    if (not probe.get('authenticated') or
                        str(probe.get('observed_principal_ref') or '') != current['expected_principal_ref']):
                        raise BusinessWatchError('WATCH_PRINCIPAL_CHANGED','当前OA账号与绑定身份不符，已停止检查。',status=403)
                    if guard:
                        guard()
                    snapshot = read_workflow_state(self.service.adapter,worker,source=source,collection=collection)
                    after,_ = self._session(subject,principal=principal)
                    if (after['session_id'] != current['session_id'] or
                        after.get('authority_generation') != current.get('authority_generation')):
                        raise BusinessWatchError('WATCH_SESSION_CHANGED','OA会话已变化，本次结果未保存。',status=409)
                    self.service.user_grants.require(subject,'oa.workflow.read')
                    if guard:
                        guard()
                    self.service.session_states.save(current['session_id'],worker.capture_session_state())
            if trace:
                self.service.runtime_governance.update_trace(trace_id,status='succeeded',finished=True)
            return snapshot
        except Exception as exc:
            if trace:
                self.service.runtime_governance.update_trace(trace_id,status='failed',finished=True)
            if isinstance(exc,BusinessWatchError): raise
            if isinstance(exc,PermissionError): raise
            if isinstance(exc,SeeyonLoginRequired):
                self.service.sessions.mark_expired(session['session_id'],'OA登录失效。',source='business_watch')
                raise BusinessWatchError('WATCH_SESSION_UNAVAILABLE','OA登录已失效，请重新登录后恢复关注。',status=401) from exc
            if isinstance(exc,TimeoutError):
                raise BusinessWatchError('WATCH_CHECK_TIMEOUT','检查超时，已保留上次可信结果。',status=504) from exc
            if getattr(exc,'code',None)=='SESSION_BUSY':
                raise BusinessWatchError('WATCH_SESSION_BUSY','当前有其他操作，稍后再检查。',status=409) from exc
            raise BusinessWatchError('WATCH_SOURCE_UNAVAILABLE','本次未能核实流程状态，已保留上次可信结果。',status=409) from exc

    def state(self, subject, target_ref, *, context=None):
        try:
            self.service.user_grants.require(subject,'oa.workflow.read')
            value = self.resolve_reference(subject,target_ref)
            result = self._observe(subject,value['source'],value['collection'],
                principal=value['principal_ref'],context=context,guard=lambda: self._reference_session(subject, value))
            return {k:v for k,v in result.items() if k != 'target'}
        except BusinessWatchError as exc:
            if context is not None:
                from agentbridge.core.capability_runtime import CapabilityRejected
                raise CapabilityRejected(exc.code,str(exc)) from exc
            raise

    def create(self, subject, body):
        self.require_permission(subject)
        self._allow_check(subject)
        allowed = {'target_ref','event_types','interval_seconds','expires_in_days','endpoint_ids',
                   'idempotency_key','allow_mark_read','recipient_choices'}
        if not isinstance(body,dict) or set(body)-allowed or not body.get('target_ref'):
            raise BusinessWatchError('WATCH_ARGUMENTS_INVALID','请提供当前查询中的具体事项。')
        reference = self._unpack('target', subject, body['target_ref'])
        session = self._reference_session(subject, reference)
        allow = body.get('allow_mark_read',True)
        if type(allow) is not bool:
            raise BusinessWatchError('WATCH_ARGUMENTS_INVALID','读取设置不合法。')
        key = body.get('idempotency_key')
        if key is not None and (not isinstance(key,str) or not 1<=len(key.strip())<=200 or '\x00' in key):
            raise BusinessWatchError('WATCH_ARGUMENTS_INVALID','请求标识不合法。')
        days = body.get('expires_in_days',7)
        if type(days) is not int or not 1 <= days <= 30:
            raise BusinessWatchError('WATCH_ARGUMENTS_INVALID','关注期限需要为1至30天。')
        # Validate options/endpoints before any OA navigation.
        interval = body.get('interval_seconds',3600)
        if type(interval) is not int or not 900 <= interval <= 86400:
            raise BusinessWatchError('WATCH_ARGUMENTS_INVALID','检查间隔需要为15分钟至24小时。')
        endpoints = body.get('endpoint_ids',[])
        try:
            recipients = self._endpoints(subject,endpoints,body.get('recipient_choices'))
        except BusinessWatchError as exc:
            from .business_watches import WatchRecipientUnavailable
            if exc.code != "WATCH_ENDPOINT_DENIED":
                raise
            raise WatchRecipientUnavailable(exc.code, exc.message, status=exc.status) from exc
        rules = body.get('event_types',['nodes','handlers','ended'])
        if (not isinstance(rules,list) or not rules or any(not isinstance(x,str) for x in rules)
            or len(rules)!=len(set(rules)) or set(rules)-{'nodes','handlers','ended'}):
            raise BusinessWatchError('WATCH_ARGUMENTS_INVALID','请选择需要提醒的变化。')
        if not allow:
            raise BusinessWatchError('WATCH_READ_CONSENT_REQUIRED','检查可能标为已读，已按你的限制停止。',status=409)
        request = dict(user_subject=subject,principal_ref=reference['principal_ref'],
            system_instance=reference['system_instance'],source={**reference['source'],'collection':reference['collection']},
            title=reference['source']['title'],rules=rules,interval_seconds=interval,
            expires_at=(datetime.fromisoformat(reference['created_at'])+timedelta(days=days)).isoformat(),endpoints=endpoints,
            idempotency_key=key,allow_mark_read=allow,include_private=True,
            expected_authority=(reference['authority'], recipients))
        if key is not None:
            # An exact receipt returns the existing watch. A new key, even for
            # the same target, must still go through the live OA observation.
            receipt = self.store.create(**request, receipt_only=True)
            if receipt is not None:
                watch, reused = receipt
                self.require_permission(subject)
                self._allow_check(subject)
                self._endpoints(subject, endpoints)
                after = self._reference_session(subject, reference)
                if (after.get('authority_generation') != session.get('authority_generation')
                        or watch['principal_ref'] != reference['principal_ref']
                        or watch['system_instance'] != reference['system_instance']):
                    raise BusinessWatchError('WATCH_SESSION_CHANGED','OA会话已变化，请稍后重新核对。',status=409)
                return {'watch':self._public(subject,watch),'reused':reused}

        def guard():
            self.require_permission(subject)
            self._allow_check(subject)
            self._reference_session(subject, reference)
            self.store.check_creation(subject, reference['principal_ref'], reference['system_instance'], reference['source'])

        guard()
        snapshot = self._observe(subject,reference['source'],reference['collection'],
            principal=reference['principal_ref'],guard=guard)
        guard()
        if snapshot.get('completeness') != 'complete':
            raise BusinessWatchError('WATCH_STATE_INCOMPLETE','当前流程状态未核实完整，暂未建立关注。',status=409)
        watch,reused = self.store.create(**request, initial_snapshot=snapshot)
        return {'watch':self._public(subject,watch),'reused':reused}

    def _endpoints(self, subject, endpoints, choices=None):
        if not isinstance(endpoints,list) or len(endpoints)>8 or any(not isinstance(e,str) for e in endpoints):
            raise BusinessWatchError('WATCH_ARGUMENTS_INVALID','提醒端点不合法。')
        with self.service.tasks._connect() as db:
            db.execute("BEGIN")
            return approval.recipients(db, subject, endpoints, choices)

    def _owned(self, subject, watch_id):
        self.require_permission(subject)
        value = self.store.get(watch_id,user_subject=subject,include_private=True)
        session = self.service.sessions.find(user_subject=subject,system_id='oa')
        if (not session or principal_binding(session)!=value['principal_ref']
            or value['system_instance']!=self.system_instance):
            raise BusinessWatchError('WATCH_PRINCIPAL_CHANGED','OA账号或系统已变化，原关注不可读取。',status=403)
        return value

    def get(self, subject, watch_id):
        value = self._owned(subject,watch_id)
        events = self.store.history(watch_id,user_subject=subject)
        self._owned(subject,watch_id)
        return {'watch':self._public(subject,value),'events':events}

    def list(self, subject, *, cursor=None, limit=32, state=None):
        self.require_permission(subject)
        session,principal = self._session(subject)
        state = 'all' if state is None else state
        if not isinstance(state,str) or state not in WATCH_STATES | {'all'}:
            raise BusinessWatchError('WATCH_ARGUMENTS_INVALID','关注状态筛选不合法。')
        parameters = {'user_subject':subject,'limit':limit,'state':state,'include_private':True}
        if cursor:
            data = self._unpack('page',subject,cursor)
            if data.get('principal') != principal or data.get('instance') != self.system_instance:
                raise BusinessWatchError('WATCH_REFERENCE_INVALID','账号已变化，请刷新关注列表。')
            if data.get('state','all') != state:
                raise BusinessWatchError('WATCH_REFERENCE_INVALID','关注状态筛选已变化，请重新加载列表。')
            parameters.update(before_created_at=data['before_created_at'],before_watch_id=data['before_watch_id'])
        result = self.store.list(**parameters)
        # Old-account watches never become readable after a rebind.
        items = [self._public(subject,w) for w in result['items'] if w['principal_ref']==principal and w['system_instance']==self.system_instance]
        next_page = result.get('next_cursor')
        token = self._pack('page',subject,{**next_page,'principal':principal,'instance':self.system_instance,'state':state}) if next_page else None
        self.require_permission(subject)
        self._session(subject,principal=principal)
        return {'items':items,'hasMore':bool(result.get('has_more')),'nextCursor':token}

    def update(self, subject, watch_id, body):
        if not isinstance(body,dict) or set(body)-{'expected_version','action','event_types',
            'interval_seconds','expires_in_days','endpoint_ids','allow_mark_read','recipient_choices'}:
            raise BusinessWatchError('WATCH_ARGUMENTS_INVALID','关注设置不合法。')
        action = body.get('action')
        if not isinstance(action,str) or action not in {'pause','resume','stop','configure'}:
            raise BusinessWatchError('WATCH_ARGUMENTS_INVALID','请选择暂停、恢复或停止。')
        if type(body.get('expected_version')) is not int or body['expected_version'] < 1:
            raise BusinessWatchError('WATCH_ARGUMENTS_INVALID','请提供当前关注版本。')
        if action in {'pause','stop'} and set(body) != {'expected_version','action'}:
            raise BusinessWatchError('WATCH_ARGUMENTS_INVALID','暂停或停止只需要当前版本。')
        value = self.store.get(watch_id,user_subject=subject,include_private=True)
        if action not in {'pause','stop'}:
            self._owned(subject,watch_id)
            self._session(subject,principal=value['principal_ref'])
            self._allow_check(subject)
        kwargs = {'user_subject':subject,'expected_version':body.get('expected_version'),'include_private':True}
        if action in {'pause','resume','stop'}:
            kwargs['state']={'pause':'paused','resume':'active','stop':'stopped'}[action]
        for source,target in [('event_types','rules'),('interval_seconds','interval_seconds'),
                              ('endpoint_ids','endpoints'),('allow_mark_read','allow_mark_read')]:
            if source in body:
                if source=='interval_seconds' and (type(body[source]) is not int or not 900<=body[source]<=86400):
                    raise BusinessWatchError('WATCH_ARGUMENTS_INVALID','检查间隔需要为15分钟至24小时。')
                if source=='allow_mark_read' and type(body[source]) is not bool:
                    raise BusinessWatchError('WATCH_ARGUMENTS_INVALID','读取设置不合法。')
                kwargs[target]=body[source]
        if action == 'resume' and not body.get('allow_mark_read', value['allow_mark_read']):
            raise BusinessWatchError('WATCH_READ_CONSENT_REQUIRED','本项已限制标为已读，未恢复检查。',status=409)
        if body.get('allow_mark_read') is False:
            kwargs['state']='paused'
        if action not in {'pause','stop'}:
            kwargs['expected_authority'] = (self._authority(subject),
                self._endpoints(subject, body.get('endpoint_ids', value['endpoints']), body.get('recipient_choices')))
        if 'expires_in_days' in body:
            days=body['expires_in_days']
            if type(days) is not int or not 1<=days<=30:
                raise BusinessWatchError('WATCH_ARGUMENTS_INVALID','关注期限需要为1至30天。')
            kwargs['expires_at']=(_now()+timedelta(days=days)).isoformat()
        updated = self.store.update(watch_id,**kwargs)
        # Stopping remains possible after read permission has been revoked.
        if action in {'pause','stop'}:
            try:
                self._owned(subject,watch_id)
                self._session(subject,principal=value['principal_ref'])
            except (PermissionError,BusinessWatchError):
                return {'watch':{k:updated[k] for k in ('watch_id','state','version')}}
        return {'watch':self._public(subject,updated),'events':self.store.history(watch_id,user_subject=subject)}

    def check(self, subject, watch_id, *, expected_version):
        if type(expected_version) is not int or expected_version < 1:
            raise BusinessWatchError('WATCH_ARGUMENTS_INVALID','请提供当前关注版本。')
        value = self._owned(subject,watch_id)
        self._allow_check(subject)
        if value['version'] != expected_version:
            raise BusinessWatchError('WATCH_VERSION_CONFLICT','关注已更新，请刷新后再试。',status=409)
        if value['state'] != 'active' or datetime.fromisoformat(value['expires_at']) <= _now():
            raise BusinessWatchError('WATCH_NOT_ACTIVE','关注已暂停或结束，请刷新后查看。',status=409)
        if not value.get('allow_mark_read'):
            raise BusinessWatchError('WATCH_READ_CONSENT_REQUIRED','本项已限制标为已读，未执行检查。',status=409)
        source = {**value['source'],'title':value['title']}; collection = source.pop('collection')
        self._allow_observation(subject, value)
        snapshot = self._observe(subject,source,collection,principal=value['principal_ref'],
            guard=lambda: self._allow_observation(subject, value))
        self.require_permission(subject)
        self._owned(subject,watch_id)
        outcome = self.store.apply_observation(watch_id,user_subject=subject,
            expected_version=expected_version,snapshot=snapshot,include_private=True)
        return {'watch':self._public(subject,outcome['watch']),'events':self.store.history(watch_id,user_subject=subject)}

    def run_due_checks(self, *, limit=4, should_stop=None):
        """A bounded internal-only cycle. No model token, login card or activity."""
        if type(limit) is not int or not 1<=limit<=20:
            raise ValueError('watch cycle limit must be 1..20')
        counts = dict(claimed=0,checked=0,changed=0,paused=0,failed=0,discarded=0)
        for _ in range(limit):
            if should_stop is not None and should_stop(): break
            # Each lease starts immediately before its IO, not while waiting
            # behind other targets in a serial per-session browser queue.
            jobs = self.store.claim_due(limit=1,lease_seconds=90)
            if not jobs: break
            job = jobs[0]; value = job['watch']; subject = value['user_subject']
            counts['claimed'] += 1
            trace,_ = self.service.runtime_governance.ensure_trace(user_subject=subject,
                request_id='business-watch:'+job['check_id'],request_kind='read',
                system_id='oa',capability_name=STATE_CAPABILITY)
            context = type('WatchCheckContext',(),{'trace_id':trace['trace_id']})()
            error,pause,snapshot = None,None,None
            try:
                self.require_permission(subject)
                self._allow_check(subject)
                latest = self._owned(subject,value['watch_id'])
                if latest['state']!='active' or latest['version']!=job['claimed_version']:
                    raise BusinessWatchError('WATCH_VERSION_CHANGED','关注已变化，本轮不再读取。',status=409)
                if not latest.get('allow_mark_read'):
                    raise BusinessWatchError('WATCH_READ_CONSENT_REQUIRED','读取同意已撤销。',status=409)
                source = {**latest['source'],'title':latest['title']}; collection=source.pop('collection')
                self._allow_observation(subject, latest)
                snapshot = self._observe(subject,source,collection,
                    principal=latest['principal_ref'],background=True,context=context,
                    guard=lambda: self._allow_observation(subject, latest))
                self.require_permission(subject)
                self._allow_check(subject)
                self._session(subject,principal=latest['principal_ref'])
            except PermissionError:
                error,pause='WATCH_PERMISSION_DENIED','permission_denied'
            except BusinessWatchError as exc:
                error=exc.code
                pause={'WATCH_SESSION_UNAVAILABLE':'session_unavailable','WATCH_PRINCIPAL_CHANGED':'principal_changed',
                    'WATCH_AUTHORITY_CHANGED':'authority_changed','WATCH_READ_CONSENT_REQUIRED':'read_consent_required'}.get(error)
            except Exception:
                # Never store arbitrary exception text, business fields or URLs.
                error='WATCH_CHECK_FAILED'
            try:
                outcome = self.store.finish_check(job['check_id'],job['lease_token'],
                    **({'snapshot':snapshot} if error is None else {'error_code':error,'pause_reason':pause}))
                if outcome['status']=='discarded': counts['discarded']+=1
                elif error:
                    counts['failed']+=1
                    counts['paused']+=int(bool(pause))
                elif (outcome.get('outcome') or {}).get('ignored'):
                    counts['failed']+=1
                else:
                    counts['checked']+=1
                    counts['changed']+=int(bool((outcome.get('outcome') or {}).get('changed')))
                self.service.runtime_governance.update_trace(trace['trace_id'],
                    status='failed' if error or (outcome.get('outcome') or {}).get('ignored') else 'succeeded',finished=True)
            except Exception:
                # Keep the durable lease for bounded recovery; do not immediately
                # reread a target or replay its business state transition.
                self.service.runtime_governance.update_trace(trace['trace_id'],status='failed',finished=True)
                counts['failed']+=1
                break
        return counts
