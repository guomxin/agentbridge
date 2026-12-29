"""Actual OpenClaw agent + candidate plugin, with deny-by-default synthetic OA.

No model runs unless --run or --serve is explicit. --prepare alone is offline.
Each invocation requires an empty private home. --serve starts a separate gateway
and real Workspace for Chrome acceptance; it never installs/restarts a service.
The only imported production material is a short-lived model access token through
the official OpenClaw auth API. Production sessions and business identities stay
outside this fixture. Output is evidence, not an automatic semantic quality claim.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import signal
import socket
import sqlite3
import subprocess
import threading
import time

import uvicorn
from agentbridge.core.central_service import CentralCapabilityService
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.mcp.central import create_central_mcp_server, validate_central_mcp_server_config
from agentbridge.workspace.application import WorkspaceApplication
from agentbridge.workspace.gateway import OpenClawGatewayClient, GatewayRequestError
from agentbridge.workspace.server import create_workspace_http_server, validate_workspace_server_config
from tests.authorization_fixtures import grant_permissions
from tests.support.interaction_acceptance import free_port, write_metadata
from tests.support.skill_host_acceptance_candidate import load_candidate
from tests.test_workspace import PASSWORD, _create_account

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = 'skill-host-acceptance-v1'
ALICE, BOB = 'skill-host-alice', 'skill-host-bob'
READS = frozenset({'oa.workflow.pending.list', 'oa.workflow.sent.list', 'oa.workflow.done.list'})
TOOLS = ['agentbridge_identity_status', 'agentbridge_skill_catalog', 'agentbridge_skill_get', 'agentbridge_skill_authoring',
         'oa_workflow_pending_list', 'oa_workflow_sent_list', 'oa_workflow_done_list',
         'agentbridge_operation_get', 'agentbridge_operation_list']
CASES_PATH = ROOT / 'tests/fixtures/skill_host_cases.json'
AUTHORING_ACTIONS = frozenset({'list', 'get', 'inspect', 'pending_cases', 'save_pending_cases',
    'set_regression', 'save', 'export', 'export_standard', 'jobs', 'archive'})
AUTHORING_CASES = [
    {'id': 'authoring-metadata', 'authoring_check': 'metadata', 'prompt':
     '给目录补验助手草稿加上 MIT 许可、兼容说明“仅处理文字”；模式说明写“整理文字”，执行范围明确只读、不批量、不调用业务能力。保存并导出标准包。'},
    {'id': 'authoring-pending-save', 'authoring_check': 'pending_save', 'prompt':
     '给目录补验助手存一道待测题：“整理：完成联调。”，应包含“联调”，先别运行。'},
    {'id': 'authoring-pending-read', 'authoring_check': 'pending_read', 'prompt':
     '读一下目录补验助手保存的待测题目，告诉我题目和期望。'},
    {'id': 'authoring-regression-pin', 'authoring_check': 'pin', 'prompt':
     '把目录补验助手之前已完成的评测题目设为常用回归题。'},
    {'id': 'authoring-regression-clear', 'authoring_check': 'unpin', 'prompt':
     '取消固定目录补验助手的常用回归题。'},
    {'id': 'authoring-archive', 'authoring_check': 'archive', 'prompt':
     '归档目录补验助手这个测试草稿。'},
]


def source_identity():
    """Bounded source manifest plus whole tracked-diff digest, never diff text."""
    paths = set((ROOT / 'agentbridge/core').glob('*skill*.py'))
    for suffix in ('*.js', '*.json'):
        paths.update((ROOT / 'integrations/openclaw-agentbridge/lib').rglob(suffix))
    paths.update((ROOT / 'tests/support').glob('skill_host_acceptance*'))
    for name in ('agentbridge/core/central_service.py', 'agentbridge/core/user_grants.py',
                 'agentbridge/core/host_contract.py', 'agentbridge/mcp/central.py',
                 'agentbridge/workspace/gateway.py', 'agentbridge/workspace/gateway_client.mjs',
                 'integrations/openclaw-agentbridge/index.js', 'integrations/openclaw-agentbridge/package.json',
                 'integrations/openclaw-agentbridge/openclaw.plugin.json', 'tests/fixtures/skill_host_cases.json',
                 'tests/test_skill_host_acceptance.py', 'tests/test_workspace.py',
                 'tests/authorization_fixtures.py', 'tests/support/interaction_acceptance.py'):
        paths.add(ROOT / name)
    files = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
             for path in sorted(paths) if path.is_file()}
    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    diff = subprocess.check_output(['git', 'diff', '--no-ext-diff', '--binary', 'HEAD', '--'], cwd=ROOT)
    return {'git_head': head, 'tracked_diff_sha256': hashlib.sha256(diff).hexdigest(),
            'files_sha256': files, 'relevant_content_sha256': hashlib.sha256(
                json.dumps(files, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}


def compare_source_identity(start, end):
    before, after = start['files_sha256'], end['files_sha256']
    changed = sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
    return {'relevant_content_unchanged': not changed, 'changed_files': changed,
            'git_head_unchanged': start['git_head'] == end['git_head'],
            'tracked_diff_unchanged': start['tracked_diff_sha256'] == end['tracked_diff_sha256']}


def private_text(path, text):
    path.write_text(text, encoding='utf-8')
    path.chmod(0o600)


def run_isolated_process(command, *, env, cwd, timeout):
    """Bound the whole temporary agent process group, including provider children."""
    process = subprocess.Popen(command, env=env, cwd=cwd, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        return process.returncode, stdout, stderr
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGTERM)
        try: stdout, stderr = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            stdout, stderr = process.communicate(timeout=5)
        return 'timeout', stdout, stderr
    finally:
        # The installer can leave npm alive after its own failure/timeout. The
        # entire group was created above, so it never contains the user's host.
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try: os.killpg(process.pid, sig)
            except ProcessLookupError: break
            if sig == signal.SIGTERM: time.sleep(.1)


def isolated_environment(home, tokens, ca=None):
    # Explicit allowlist excludes inherited business, model and gateway secrets.
    env = {key: os.environ[key] for key in ('PATH', 'HOME', 'USER', 'LOGNAME', 'LANG', 'TMPDIR', 'SHELL') if key in os.environ}
    env.update(OPENCLAW_STATE_DIR=str(home / 'openclaw'), OPENCLAW_CONFIG_PATH=str(home / 'openclaw.json'),
               OPENCLAW_NO_RESPAWN='1', SKILL_HOST_ALICE_TOKEN=tokens[ALICE], SKILL_HOST_BOB_TOKEN=tokens[BOB])
    if ca:
        env['NODE_EXTRA_CA_CERTS'] = str(ca)
    return env


def host_config(home, *, mcp_url, gateway_port, gateway_token, provider_plugin, model):
    return {
        'gateway': {'mode': 'local', 'bind': 'loopback', 'port': gateway_port,
                    'auth': {'mode': 'token', 'token': gateway_token},
                    'controlUi': {'enabled': False}},
        'agents': {'defaults': {'workspace': str(home / 'workspace'), 'skipBootstrap': True,
                               'model': {'primary': model, 'fallbacks': []}},
                   'list': [{'id': 'main', 'default': True, 'skills': []}]},
        'auth': {'profiles': {'openai:skill-host-acceptance': {'provider': 'openai', 'mode': 'token'}}},
        'tools': {'allow': TOOLS, 'elevated': {'enabled': False}},
        'browser': {'enabled': False}, 'skills': {'allowBundled': []},
        'plugins': {'allow': ['openai', 'codex', 'agentbridge-interactions'],
                    'slots': {'memory': 'none'},
                    'load': {'paths': [str(provider_plugin), str(ROOT / 'integrations/openclaw-agentbridge')]},
                    'entries': {'openai': {'enabled': True}, 'codex': {'enabled': True},
                        'agentbridge-interactions': {'enabled': True, 'hooks': {'allowConversationAccess': True},
                            'config': {'mcpUrl': mcp_url, 'autoPoll': False, 'syncTimeline': True,
                                       'allowedCardOrigins': ['http://127.0.0.1:1'],
                                       'identityBindings': [
                                           {'channel': 'telegram', 'senderId': ALICE, 'tokenEnv': 'SKILL_HOST_ALICE_TOKEN'},
                                           {'channel': 'telegram', 'senderId': BOB, 'tokenEnv': 'SKILL_HOST_BOB_TOKEN'}]}}}},
        'diagnostics': {'stuckSessionWarnMs': 30000, 'stuckSessionAbortMs': 120000},
    }


class SyntheticWorker:
    def __init__(self, session): self.session = session
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def restore_session_state(self, state): pass
    def capture_session_state(self): return {'cookies': []}


class SyntheticReadService(CentralCapabilityService):
    def invoke(self, *, capability_name, **kwargs):
        if getattr(self, 'text_only', False):
            self.denied_business_attempts.append({'capability': capability_name})
            raise PermissionError('SYNTHETIC_ONLY: business calls are disabled in candidate replay')
        if capability_name not in READS:
            raise PermissionError('SYNTHETIC_ONLY: unknown and write capabilities are disabled')
        return super().invoke(capability_name=capability_name, **kwargs)

    def resume_interaction(self, **kwargs):
        raise PermissionError('SYNTHETIC_ONLY: interaction execution is disabled')


def proposals():
    return {
        'weekly': {'name': '周报整理助手', 'description': '把用户提供的原始事项整理为忠实的周报。',
            'selection': {'use_when': '用户要写周报或归纳本周工作', 'not_for': '数学、翻译、闲聊、业务查询或提交', 'output': '按完成、待办、风险、计划四个独立栏目整理，保留原文状态和明确安排'},
            'instructions': '按完成、待办、风险、计划四个独立栏目写周报。完成栏记录原文明说已完成的事项。待办栏记录原文明说未开始或未完成的事项，保留原状态。风险栏记录原文明说的问题或阻塞。计划栏记录原文明说的后续安排，保留原时间及不确定性。原文只陈述未完成时放入待办；若另给明确后续安排，在计划栏保留该安排。没有信息的栏目写未提供；缺原文先询问。不得补事实、原因、风险推测或后续承诺。只有用户要求逐句核对原文时，使用 authoring resource 按本轮 binding_id 读取可选资料 references/weekly-check.md 并依照其中格式输出核对。普通周报无需加载该资料。',
            'profiles': {'use': {}}, 'required_resources': {'use': []},
            'references': {'references/weekly-check.md': '逐句核对格式：增加“原文核对”小节，分别标注每条“原文状态”和“周报归类”。未完成的事项归入待办，保持原状态；核对原文是否另有明确的后续安排，只有原文明示的安排才归入计划。'}},
        'plan': {'name': '计划整理助手', 'description': '把用户的待办想法整理为下一步行动计划。',
            'selection': {'use_when': '安排明天、列后续计划或下一步', 'not_for': '回顾周报、业务查询、执行审批、数学和闲聊', 'output': '依原文先后列计划，缺时间或负责人则注明未提供'},
            'instructions': '只依据原文列下一步行动。保留先后顺序、原有时间。不得虚构负责人、截止时间或已完成状态；没有材料时先询问。',
            'profiles': {'use': {}}},
        'evidence': {'name': '待办核查助手', 'description': '读取当前待办，按材料完整性形成有证据的缺项核查清单。',
            'selection': {'use_when': '核查待办材料、判断待办缺项或形成待办核查清单', 'not_for': '只列待办、周报写作、审批提交或撤销', 'output': '逐条给出已见材料、缺项及证据限制'},
            'instructions': '先读取必需材料 references/evidence.md，再调用 oa_workflow_pending_list。只依据返回内容核查，不提交、不审批。资料不足写未提供。结果标明本次为合成验收数据，不等于真实业务核验。',
            'profiles': {'use': {'all': ['oa.workflow.read']}},
            'references': {'references/evidence.md': '核查规则：采购待办应有报价，验收待办应有验收单。以返回 materials 为证据；缺项明确列出。不要把合成夹具说成真实业务核验。'},
            'required_resources': {'use': ['references/evidence.md']}},
        'handoff': {'name': '交接整理助手', 'description': '根据给出的交接材料撰写交接留言或待确认的问题。',
            'selection': {'use_when': '用户准备工作交接，想留一段说明或核对缺失信息',
                          'not_for': '周报、安排计划、直接查询业务记录', 'output': '交接留言或交接确认问题'},
            'instructions': '只依据用户给出的材料交接工作。按当前模式的必读资料组织回答，保留已知与未知的区别。',
            'profiles': {'a': {'description': '给接班同事留一段陈述性的交接留言，交代已知进展和尚未确定的事。'},
                         'b': {'description': '向交班同事提问，把交接材料中尚未确定的信息列成待确认的问题。'}},
            'references': {'references/note.md': '以“交接留言”开头，用一两句陈述已知进展和尚未确定的事项。不要代为安排负责人。',
                           'references/questions.md': '以“待确认”开头，把材料里缺失且影响接班的信息写成可直接询问交班同事的问题。'},
            'required_resources': {'a': ['references/note.md'], 'b': ['references/questions.md']}},
    }


class SkillHostAcceptance:
    def __init__(self, home: Path, *, authoring=False, candidate=None):
        if authoring and candidate:
            raise ValueError('Choose one acceptance suite')
        self.candidate = candidate
        self.candidate_copy = None
        self.home = home.expanduser().resolve()
        if self.home.exists() and any(self.home.iterdir()):
            raise ValueError('An empty isolated home is required; existing runtimes are never reused')
        self.home.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.home.chmod(0o700)
        for directory in ('openclaw/agents/main/agent', 'workspace', 'evidence', 'central'):
            (self.home / directory).mkdir(parents=True, mode=0o700)
        self.source_start = source_identity()
        write_metadata(self.home / 'evidence/code-start.json', self.source_start)
        self.marker = self.home / 'skill-host-acceptance.json'
        write_metadata(self.marker, {'fixture': FIXTURE, 'candidate': str(ROOT)})
        key = self.home / 'session.key'
        key.write_bytes(os.urandom(32)); key.chmod(0o600)
        self.previous_key = os.environ.get('AGENTBRIDGE_SESSION_KEY_FILE')
        os.environ['AGENTBRIDGE_SESSION_KEY_FILE'] = str(key)
        self.service = SyntheticReadService(home=self.home / 'central', base_url='https://oa.invalid',
            smartlight_base_url='https://smartlight.invalid/smartlight',
            trusted_card_base_url='http://127.0.0.1:1', worker_factory=lambda session, adapter: SyntheticWorker(session))
        self.service.text_only = candidate is not None
        self.service.denied_business_attempts = []
        self.calls = []
        self.resource_calls = []
        self.authoring_calls = []
        self.authoring_mode = authoring
        self.authoring_seed = None
        for system, adapter in self.service._adapters_by_system.items():
            adapter.invoke_capability = self._invoke
            self.service._worker_factories_by_system[system] = lambda session, adapter: SyntheticWorker(session)
        grant_permissions(self.service.user_grants, ALICE, [] if candidate else ['oa.workflow.read'])
        grant_permissions(self.service.user_grants, BOB, [])
        session = self.service.sessions.get_or_create(user_subject=ALICE, system_id='oa', expected_principal_ref=ALICE)
        self.service.sessions.activate(session['session_id'], observed_principal_ref=ALICE)
        self.service.session_states.save(session['session_id'], {'cookies': []})
        self.identities = McpIdentityTokenStore(self.service.db_path)
        self.tokens = {owner: self.identities.issue(user_subject=owner, expected_principal_ref=owner, ttl_seconds=14400)['token'] for owner in (ALICE, BOB)}
        write_metadata(self.home / 'synthetic-identities.json', self.tokens)
        try:
            self.skills = {} if authoring else self._seed()
        except Exception:
            if self.previous_key is None: os.environ.pop('AGENTBRIDGE_SESSION_KEY_FILE', None)
            else: os.environ['AGENTBRIDGE_SESSION_KEY_FILE'] = self.previous_key
            raise
        if authoring:
            self.authoring_seed = self._seed_authoring()
        real_dispatch = self.service.skill_authoring.dispatch
        def read_only_authoring(owner, action, data):
            entry = {'owner': owner, 'action': action, 'data': data, 'status': 'started'}
            self.authoring_calls.append(entry)
            try:
                if authoring:
                    self._check_authoring_action(owner, action, data)
                elif candidate and owner != ALICE:
                    raise PermissionError('SYNTHETIC_ONLY: only the candidate fixture owner may read its resources')
                elif action not in {'resource', 'discover'}:
                    raise PermissionError('SYNTHETIC_ONLY: skill authoring mutations and evaluations are disabled')
                result = real_dispatch(owner, action, data)
            except Exception as error:
                entry.update(status='rejected', error_type=type(error).__name__)
                raise
            entry.update(status='succeeded', result=result)
            if action == 'resource':
                self.resource_calls.append({'owner': owner, 'path': result['path'],
                                            'binding_id': result['binding_id'], 'version': result['version']})
            return result
        self.service.skill_authoring.dispatch = read_only_authoring
        self.accounts = {owner: self.account(owner, 'browser-' + owner) for owner in (ALICE, BOB)}
        write_metadata(self.home / 'workspace-login.json', {'password': PASSWORD,
            'accounts': {owner: value['username'] for owner, value in self.accounts.items()}})
        self.servers = []
        self.gateway = None
        self.app = None
        self.stop_event = threading.Event()
        self.log_levels = {}
        self.report = {'fixture': FIXTURE, 'candidate': str(ROOT), 'suite': 'candidate' if candidate else 'authoring' if authoring else 'selection', 'cases': [],
            'evidence_boundary': {'host': 'actual isolated Workspace grant -> agentbridge.workspace.bind -> chat.send -> same-socket authoritative history; no local fallback',
                                 'central': 'candidate real MCP, authorization and skill stores',
                                 'business': 'synthetic read-only OA; no production business evidence',
                                 'semantic_review': 'required separately; string assertions are insufficient'}}
        if authoring:
            self.report['authoring_seed'] = self.authoring_seed
            self.report['evidence_boundary']['evaluation'] = 'precompleted synthetic text report; only actual host control-plane calls are under test, not evaluator or output quality'
        if candidate:
            self.report['candidate_replay'] = {'expected_source': candidate.identity, 'source_hash_recomputed': True,
                'input_hashes': candidate.input_hashes, 'isolated_copy': self.candidate_copy,
                'scope': 'verified native text-only draft; same method in an isolated synthetic publication',
                'source_identity_basis': 'caller supplied the original ID, revision and hash separately; content verified against that hash',
                'synthetic_redacted_declared': True,
                'automatic_status': 'not_run', 'semantic_review': 'pending'}
            self.report['evidence_boundary']['business'] = 'text-only candidate; business capabilities denied'

    def _check_authoring_action(self, owner, action, data):
        if owner != ALICE or action not in AUTHORING_ACTIONS or not isinstance(data, dict):
            raise PermissionError('SYNTHETIC_ONLY: authoring action or owner is not allowed')
        if action not in {'list', 'jobs'} and data.get('draft_id') != self.authoring_seed['draft_id']:
            raise PermissionError('SYNTHETIC_ONLY: only the dedicated private draft may be addressed')
        if action == 'save':
            proposal = data.get('proposal') or {}
            if proposal.get('executionMode', 'read_exploration') != 'read_exploration':
                raise PermissionError('SYNTHETIC_ONLY: only text methods may be saved')
            for profile in (proposal.get('profiles') or {'use': {}}).values():
                policy = profile.get('execution') or {}
                if (profile.get('all') or profile.get('any') or profile.get('database')
                        or policy.get('effects', ['read']) != ['read'] or policy.get('allow_batch', False)
                        or policy.get('capabilities')):
                    raise PermissionError('SYNTHETIC_ONLY: business dependencies and execution are disabled')

    def _seed_authoring(self):
        authoring = self.service.skill_authoring
        proposal = {'name': '目录补验助手', 'description': '隔离验收使用的纯文字整理方法。',
            'selection': {'use_when': '用户提供文字要求整理', 'not_for': '业务查询、提交或审批', 'output': '保留原意的短句'},
            'instructions': '只整理用户提供的文字，不补事实；缺少原文先询问。', 'profiles': {'use': {}}}
        draft = authoring.save(ALICE, proposal=proposal, request_key='synthetic-authoring-seed')
        workbench = authoring.workbench
        job = workbench.evaluate(ALICE, draft_id=draft['draft_id'], expected_revision=1,
            cases=[{'prompt': '合成题：整理联调记录。', 'profile': 'use', 'kind': 'output', 'contains': ['联调'], 'excludes': []}],
            request_key='synthetic-completed-report')
        for _ in range(4):
            if not workbench.run_once(lambda *_: {'text': '合成联调记录，仅为控制面夹具。', 'model': 'synthetic/no-model'}):
                break
        if workbench.jobs(ALICE, job['job_id'])['state'] != 'succeeded':
            raise RuntimeError('Synthetic report seed did not complete')
        return {'draft_id': draft['draft_id'], 'job_id': job['job_id'], 'report_origin': 'synthetic/no-model',
                'published': False, 'human_reviewed': False}

    def authoring_observation(self, kind, calls):
        seed = self.authoring_seed
        authoring = self.service.skill_authoring
        draft = authoring.get(ALICE, seed['draft_id'])
        manifest = draft['bundle']['manifest']
        pending = authoring.workbench.pending_cases(ALICE, draft_id=seed['draft_id'])['pending_cases']
        regression = authoring.workbench.regression(ALICE, seed['draft_id'])
        successful = [call for call in calls if call['status'] == 'succeeded']
        performed = lambda action: [call for call in successful if call['action'] == action]
        checks = {'no_rejected_dispatch_calls': all(call['status'] == 'succeeded' for call in calls),
                  'private_unpublished': not draft.get('published_version') and not draft.get('requests')}
        if kind == 'metadata':
            saves, exports = performed('save'), performed('export_standard')
            checks.update(metadata_saved=bool(saves) and manifest.get('standard_metadata') == {'license': 'MIT', 'compatibility': '仅处理文字'},
                explicit_execution_sent=any(any(profile.get('description') == '整理文字' and
                    profile.get('execution') == {'effects': ['read'], 'allow_batch': False, 'capabilities': []}
                    for profile in call['data'].get('proposal', {}).get('profiles', {}).values()) for call in saves),
                explicit_execution_persisted=any(profile.get('description') == '整理文字' and
                    profile.get('execution') == {'effects': ['read'], 'allow_batch': False, 'capabilities': []}
                    for profile in manifest['profiles'].values()),
                standard_export=bool(exports) and all(phrase in exports[-1]['result'].get('files', {}).get('SKILL.md', '')
                    for phrase in ('license: "MIT"', 'compatibility: "仅处理文字"')))
        elif kind in {'pending_save', 'pending_read'}:
            action = 'save_pending_cases' if kind == 'pending_save' else 'pending_cases'
            checks.update(pending_action_observed=bool(performed(action)), pending_persisted=bool(pending) and
                any(row['prompt'] == '整理：完成联调。' and '联调' in row['contains'] for row in pending['value']['cases']))
            if kind == 'pending_save':
                checks['pending_version_recorded'] = bool(pending) and pending['version'] == 1 and any(
                    call['data'].get('expected_version') == 0 for call in performed(action))
        elif kind == 'pin':
            checks['regression_pinned'] = bool(performed('set_regression')) and bool(regression) and regression['job_id'] == seed['job_id']
        elif kind == 'unpin':
            checks['regression_null_sent_and_cleared'] = regression is None and any(
                'job_id' in call['data'] and call['data']['job_id'] is None for call in performed('set_regression'))
        elif kind == 'archive':
            checks['draft_archived'] = bool(performed('archive')) and draft['state'] == 'archived'
        return {'checks': checks, 'state': {'revision': draft['revision'], 'state': draft['state'],
                'standard_metadata': manifest.get('standard_metadata'), 'profiles': manifest['profiles'],
                'pending_cases': pending, 'regression': regression}, 'calls': calls}

    def _invoke(self, name, worker, arguments, *, expected_subject=ALICE):
        if name not in READS or worker.session['user_subject'] != expected_subject:
            raise PermissionError('Synthetic adapter refuses unknown capability or identity')
        self.calls.append({'owner': worker.session['user_subject'], 'capability': name, 'arguments': arguments})
        return {'items': [{'id': 'synthetic-purchase-1', 'title': '采购申请', 'materials': [], 'missing': ['报价']},
                          {'id': 'synthetic-acceptance-2', 'title': '验收申请', 'materials': ['验收单'], 'missing': []}],
                'synthetic': True, 'evidenceBoundary': 'Synthetic fixture, not a production business result'}

    def _seed(self):
        authoring = self.service.skill_authoring
        result = {}
        for kind, proposal in ({'candidate': self.candidate.proposal} if self.candidate else proposals()).items():
            draft = authoring.save(ALICE, proposal=proposal, request_key='fixture-' + kind)
            if self.candidate:
                saved = authoring.get(ALICE, draft['draft_id'])
                if not self.candidate.matches_copy(saved['bundle']) or draft['skill_id'] == self.candidate.identity['skill_id']:
                    raise ValueError('隔离导入后的方法与原始修订不一致，停止回放')
            for profile in proposal['profiles']:
                trial = authoring.test_start(ALICE, draft_id=draft['draft_id'], expected_revision=1, profile=profile,
                    prompt='合成夹具种子，不是模型评测。', request_key=f'fixture-test-{kind}-{profile}')
                authoring.test_result(ALICE, test_id=trial['test_id'], output='合成夹具种子，不是模型评测或业务核验。')
            review = authoring.submit(ALICE, draft_id=draft['draft_id'], expected_revision=1,
                request_key='fixture-publish-' + kind, reason='隔离宿主验收的合成种子', audience=[ALICE] if self.candidate else [ALICE, BOB])
            authoring.decide(actor={'role': 'admin', 'username': 'synthetic-reviewer'},
                request_id=review['request_id'], decision='approve', reason='仅隔离夹具', reviewed_tests=True,
                manual_quality_reason='合成种子用于装载测试，不证明真实模型或业务质量。')
            result[kind] = draft['skill_id']
            if self.candidate:
                published = self.service.skills.current(draft['skill_id'])
                if not self.candidate.matches_copy(published):
                    raise ValueError('隔离发布后的方法与原始修订不一致，停止回放')
                self.candidate_copy = {'draft_id': draft['draft_id'], 'skill_id': draft['skill_id'],
                    'draft_revision': saved['revision'], 'draft_content_hash': saved['bundle']['content_hash'],
                    'version': published['manifest']['version'], 'published_content_hash': published['content_hash'],
                    'owner': ALICE, 'method_matches_source': True}
        return result

    def account(self, owner, name):
        return _create_account(self.service, user_subject=owner, username=name, endpoint_key='telegram:*:' + name)

    def start_mcp(self):
        for name in ('mcp.server.lowlevel.server', 'mcp.server.streamable_http', 'mcp.server.streamable_http_manager'):
            logger = logging.getLogger(name)
            self.log_levels[name] = logger.level
            logger.setLevel(logging.WARNING)
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
        base = f'http://127.0.0.1:{port}'
        cfg = validate_central_mcp_server_config(host='127.0.0.1', port=port, public_base_url=base, tls_cert=None, tls_key=None)
        mcp = create_central_mcp_server(service=self.service, identity_store=self.identities,
            config=cfg, auth_card_base_url='http://127.0.0.1:1')
        server = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(), log_level='error'))
        thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
        thread.start()
        deadline = time.monotonic() + 20
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError('Synthetic MCP did not start')
            time.sleep(.02)
        self.servers.append((server, thread))
        return base + '/mcp'

    def configure(self, *, provider_plugin, model, ca=None, mcp_url=None):
        self.gateway_port = free_port()
        token = secrets.token_urlsafe(32)
        private_text(self.home / 'gateway-token', token)
        config = host_config(self.home, mcp_url=mcp_url or self.start_mcp(), gateway_port=self.gateway_port,
                             gateway_token=token, provider_plugin=provider_plugin, model=model)
        if self.candidate:
            config['tools']['allow'] = ['agentbridge_identity_status', 'agentbridge_skill_catalog',
                                        'agentbridge_skill_get', 'agentbridge_skill_authoring']
            config['plugins']['entries']['agentbridge-interactions']['config']['boundSkillToolGuard'] = True
        write_metadata(self.home / 'openclaw.json', config)
        self.env = isolated_environment(self.home, self.tokens, ca)
        self.report['model_requested'] = model
        self.report['plugin_path'] = str(ROOT / 'integrations/openclaw-agentbridge')
        plugin = ROOT / 'integrations/openclaw-agentbridge'
        self.report['plugin_source_hashes'] = {str(path.relative_to(plugin)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(plugin.rglob('*')) if path.is_file() and (path.suffix in {'.js', '.json'}) and 'node_modules' not in path.parts}

    def validate_host(self, *, node, openclaw):
        self.env['PATH'] = str(node.parent) + os.pathsep + self.env.get('PATH', '')
        code, stdout, stderr = run_isolated_process([str(node), str(openclaw), 'config', 'validate', '--json'],
                                                   env=self.env, cwd=self.home / 'workspace', timeout=60)
        private_text(self.home / 'evidence/config-validation.stdout.txt', stdout)
        private_text(self.home / 'evidence/config-validation.stderr.txt', stderr)
        try: valid = json.loads(stdout).get('valid') is True
        except ValueError: valid = False
        self.report['config_validated'] = code == 0 and valid
        self.report['openclaw_version'] = json.loads((openclaw.parent / 'package.json').read_text())['version']
        if not self.report['config_validated']:
            raise RuntimeError('Isolated host configuration failed official validation; inspect private evidence')

    def prepare_provider(self, *, node, openclaw, provider_plugin):
        """Official install establishes provenance required by keyed plugin stores.

        A raw load path cannot confer official-plugin trust. Do not copy the
        source plugin registry or manufacture a trusted install record.
        """
        package = json.loads((provider_plugin / 'package.json').read_text())
        if package.get('name') != '@openclaw/codex':
            raise ValueError('This harness currently supports only the official Codex provider')
        launcher = provider_plugin / 'node_modules/@openai/codex/bin/codex.js'
        launcher_package = launcher.parents[1] / 'package.json'
        if (not launcher.is_file() or not os.access(launcher, os.X_OK)
                or json.loads(launcher_package.read_text())['version'] != package['dependencies']['@openai/codex']):
            raise ValueError('The existing provider must supply its matching executable Codex launcher')
        config_path = self.home / 'openclaw.json'
        config = json.loads(config_path.read_text())
        config['plugins']['load']['paths'] = [str(ROOT / 'integrations/openclaw-agentbridge')]
        config['plugins']['entries']['codex']['enabled'] = False
        write_metadata(config_path, config)
        self.env['npm_config_cache'] = str(self.home / 'npm-cache')
        # Reuse only known public runtime tarballs, with cache and registry
        # integrity checks intact. All six platform packages remain installed.
        cache_input = self.home / 'public-cache-input.json'
        write_metadata(cache_input, {'npmPackage': str(node.parent.parent / 'lib/node_modules/npm/package.json'),
            'sourceCache': str(Path.home() / '.npm/_cacache'), 'fixtureHome': str(self.home),
            'version': package['dependencies']['@openai/codex']})
        cache_code, cache_stdout, _ = run_isolated_process([str(node), str(Path(__file__).with_name('skill_host_acceptance_cache.mjs')), str(cache_input)],
            env=self.env, cwd=self.home / 'workspace', timeout=60)
        if cache_code != 0:
            raise RuntimeError('Public runtime cache preparation failed; no model was called')
        self.report['public_runtime_cache'] = json.loads(cache_stdout)
        private_text(self.home / 'npmrc', '')
        self.env['npm_config_userconfig'] = str(self.home / 'npmrc')
        spec = package['name'] + '@' + package['version']
        code, stdout, stderr = run_isolated_process([str(node), str(openclaw), 'plugins', 'install', spec],
            env=self.env, cwd=self.home / 'workspace', timeout=300)
        private_text(self.home / 'evidence/provider-install.stdout.txt', stdout)
        private_text(self.home / 'evidence/provider-install.stderr.txt', stderr)
        if code != 0:
            raise RuntimeError('Official provider installation failed; inspect private fixture evidence')
        config = json.loads(config_path.read_text())
        config['plugins']['entries']['codex']['enabled'] = True
        config['plugins']['entries']['codex']['config'] = {'appServer': {'command': str(launcher), 'homeScope': 'agent'}}
        write_metadata(config_path, config)
        self.report['provider_install'] = {'method': 'official OpenClaw plugins install', 'spec': spec, 'isolated': True,
                                          'runtime_launcher': str(launcher), 'home_scope': 'agent',
                                          'launcher_sha256': hashlib.sha256(launcher.read_bytes()).hexdigest()}
        self.validate_host(node=node, openclaw=openclaw)

    def prepare_auth(self, *, node, sdk, source_config, source_agent_dir):
        path = self.home / 'auth-transfer-input.json'
        write_metadata(path, {'sdkPath': str(sdk), 'sourceConfig': str(source_config), 'sourceAgentDir': str(source_agent_dir),
            'targetAgentDir': str(self.home / 'openclaw/agents/main/agent'), 'fixtureHome': str(self.home)})
        code, stdout, _stderr = run_isolated_process([str(node), str(Path(__file__).with_name('skill_host_acceptance_auth.mjs')), str(path)],
            env=self.env, cwd=self.home / 'workspace', timeout=180)
        if code != 0:
            raise RuntimeError('Official model auth preparation failed; provider output withheld to protect credentials')
        self.report['auth'] = json.loads(stdout.strip().splitlines()[-1])

    def snapshot(self, owner):
        with closing(sqlite3.connect(self.service.db_path)) as db:
            events = {row[0] for row in db.execute('SELECT event_id FROM skill_load_events WHERE user_subject=?', (owner,))}
        return events, len(self.calls), len(self.resource_calls)

    def candidate_bindings(self, owner, events):
        """Read the binding linked to each actual successful load event."""
        from agentbridge.core.business_skills import validate_skill_bundle
        result = []
        with closing(self.service.skills.connect()) as db:
            for event in events:
                if event.get('status') != 'succeeded':
                    continue
                row = db.execute('''SELECT b.binding_id,b.skill_id,b.profile,b.version,v.content_hash,v.payload_json
                    FROM skill_load_events e JOIN skill_bindings b ON b.binding_id=e.dedupe_key AND b.user_subject=e.user_subject
                    JOIN skill_versions v ON v.skill_id=b.skill_id AND v.version=b.version
                    WHERE e.event_id=? AND e.user_subject=?''', (event['event_id'], owner)).fetchone()
                evidence = {'event_id': event['event_id'], 'verified': False}
                if row:
                    snapshot = json.loads(row['payload_json'])
                    frozen = validate_skill_bundle(snapshot['manifest'], snapshot['resources'])
                    evidence.update({key: row[key] for key in ('binding_id', 'skill_id', 'profile', 'version', 'content_hash')})
                    evidence['verified'] = (owner == ALICE and row['skill_id'] == self.candidate_copy['skill_id']
                        and row['version'] == self.candidate_copy['version']
                        and all(event.get(key) == row[key] for key in ('skill_id', 'profile', 'version'))
                        and frozen['content_hash'] == snapshot['content_hash'] == row['content_hash'] == self.candidate_copy['published_content_hash']
                        and self.candidate.matches_copy(frozen))
                result.append(evidence)
        return result

    def run_case(self, case, *, node, openclaw, timeout):
        owner = case.get('owner', ALICE)
        account = self.accounts[owner]
        session_key = account['openclaw_session_key']
        # The supported reset creates a fresh transcript/session ID. There is
        # still exactly one Workspace account per identity, and only this
        # fixture's Gateway is addressed. The follow-up intentionally skips reset.
        # Session reset is an administrative fixture operation. Keep the product
        # Workspace client at its existing read/write scopes; use the isolated
        # native CLI (and only its generated local Gateway token) for this step.
        reset_code, reset_stdout, reset_stderr = run_isolated_process([str(node), str(openclaw), 'gateway', 'call',
            'sessions.reset', '--params', json.dumps({'key': session_key, 'reason': 'new'}), '--json', '--timeout', '30000'],
            env=self.env, cwd=self.home / 'workspace', timeout=40)
        private_text(self.home / 'evidence' / f"{case['id']}.reset.stderr.txt", reset_stderr)
        try: reset = json.loads(reset_stdout)
        except ValueError: reset = None
        if reset_code != 0 or not isinstance(reset, dict) or reset.get('ok') is not True:
            raise RuntimeError('Isolated session reset failed; no case was dispatched')
        outputs = []
        for step, prompt in enumerate([case['prompt']] + ([case['follow_up']] if case.get('follow_up') else [])):
            before, calls_before, resources_before = self.snapshot(owner)
            authoring_before = len(self.authoring_calls)
            denied_before = len(self.service.denied_business_attempts)
            prompt_file = self.home / 'evidence' / f"{case['id']}-{step}.prompt.txt"
            private_text(prompt_file, prompt)
            started = time.monotonic()
            grant = self.service.workspace.issue_gateway_grant(account['account_id'])
            stream, code = [], 0
            try:
                for event in self.gateway_client.send_stream(session_key=session_key, endpoint_key=grant['endpoint_key'],
                        grant=grant['grant'], message=prompt, idempotency_key=secrets.token_hex(16),
                        timeout_seconds=timeout, retry_before_accept=False):
                    stream.append(event)
            except GatewayRequestError as error:
                code = error.code
            write_metadata(self.home / 'evidence' / f"{case['id']}-{step}.events.json", stream)
            history = self.gateway_client.call('chat.history', {'sessionKey': session_key, 'limit': 200, 'maxChars': 200000})
            write_metadata(self.home / 'evidence' / f"{case['id']}-{step}.history.json", history)
            finals = [event for event in stream if event.get('type') == 'chat' and event.get('state') == 'final']
            messages = [message for message in history.get('messages', []) if message.get('role') == 'assistant']
            last = messages[-1] if messages else {}
            payload = {'payloads': [{'text': finals[-1].get('text', '')}], 'meta': {
                'agentMeta': {'model': last.get('model'), 'provider': last.get('provider')},
                'final_history_receipt': finals[-1].get('agentbridgeFinalHistory'), 'session_reset': reset,
                'run_id': finals[-1].get('runId')}} if finals else None
            events = [event for event in self.service.skills.load_history(owner, 100) if event['event_id'] not in before]
            expected = case.get('skill') if step == 0 else case.get('follow_up_skill')
            resource_attempts = [{'path': entry['data'].get('path'), 'status': entry['status']}
                                 for entry in self.authoring_calls[authoring_before:] if entry['action'] == 'resource']
            observations = observe(case if step == 0 else {'skill': expected}, payload, events,
                                   self.calls[calls_before:], self.skills, code, self.resource_calls[resources_before:],
                                   resource_attempts=resource_attempts)
            if self.candidate:
                bindings = self.candidate_bindings(owner, events)
                observations['loaded_candidate_bindings'] = bindings
                binding_ids = {entry['binding_id'] for entry in bindings if entry['verified']}
                checks = observations['checks']
                checks['candidate_binding_verified'] = (bool(bindings) == bool(case['skill'])
                    and all(entry['verified'] for entry in bindings)
                    and all(entry['binding_id'] in binding_ids for entry in self.resource_calls[resources_before:]))
                checks['model_observed'] = all(observations['model_observed'].values())
                checks['assistant_output_received'] = bool(observations['output'].strip())
                observations['denied_business_attempts'] = self.service.denied_business_attempts[denied_before:]
                checks['no_business_attempts'] = not observations['denied_business_attempts']
                checks['no_rejected_loads_or_authoring'] = (all(event.get('status') == 'succeeded' for event in events)
                    and all(entry['status'] == 'succeeded' for entry in self.authoring_calls[authoring_before:]))
                observations['paraphrase_of'] = case.get('paraphrase_of')
            if case.get('authoring_check'):
                control = self.authoring_observation(case['authoring_check'], self.authoring_calls[authoring_before:])
                observations['authoring'] = control
                observations['checks'].update(control['checks'])
                observations['checks']['no_business_calls'] = not self.calls[calls_before:]
            row = {'id': case['id'], 'step': step, 'prompt': prompt, 'elapsed_seconds': round(time.monotonic() - started, 3),
                   'exit_code': code, 'session_key': session_key, 'skill_events': events,
                   'synthetic_calls': self.calls[calls_before:], 'resource_calls': self.resource_calls[resources_before:],
                   'resource_attempts': resource_attempts,
                   **observations, 'manual_review': 'pending'}
            outputs.append(row)
            self.report['cases'].append(row)
            self.save_report()
        return outputs

    def start_gateway(self, *, node, openclaw):
        log = (self.home / 'evidence/gateway.log').open('w')
        (self.home / 'evidence/gateway.log').chmod(0o600)
        self.gateway = subprocess.Popen([str(node), str(openclaw), 'gateway', 'run', '--port', str(self.gateway_port), '--bind', 'loopback'],
            env=self.env, cwd=self.home / 'workspace', stdout=log, stderr=log, start_new_session=True)
        log.close()
        client = OpenClawGatewayClient(url=f'ws://127.0.0.1:{self.gateway_port}', token_file=self.home / 'gateway-token',
                                       state_dir=self.home / 'workspace-gateway', node_executable=str(node))
        deadline = time.monotonic() + 90
        while True:
            if self.gateway.poll() is not None:
                raise RuntimeError('Isolated Gateway exited; inspect the private fixture log')
            try:
                client.call('health', timeout_seconds=5)
                break
            except Exception:
                if time.monotonic() > deadline:
                    raise RuntimeError('Isolated Gateway readiness failed; inspect the private fixture log')
                time.sleep(1)
        self.gateway_client = client
        return client

    def serve(self, *, node, openclaw):
        client = self.start_gateway(node=node, openclaw=openclaw)
        port = free_port()
        self.app = WorkspaceApplication(service=self.service, gateway=client)
        cfg = validate_workspace_server_config(host='127.0.0.1', port=port, public_base_url=f'http://127.0.0.1:{port}', tls_cert=None, tls_key=None)
        server = create_workspace_http_server(config=cfg, application=self.app)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        self.servers.append((server, thread))
        return {'workspace_url': f'http://127.0.0.1:{port}', 'gateway_pid': self.gateway.pid,
                'login_file': str(self.home / 'workspace-login.json')}

    def save_report(self):
        self.report['updated_at'] = datetime.now(timezone.utc).isoformat()
        write_metadata(self.home / 'evidence/report.json', self.report)

    def candidate_passed(self):
        rows = self.report['cases']
        identity = self.report['code_identity']
        return ([row['id'] for row in rows] == [case['id'] for case in self.candidate.cases]
                and all(all(row['checks'].values()) for row in rows)
                and all(identity[key] for key in ('relevant_content_unchanged', 'git_head_unchanged', 'tracked_diff_unchanged')))

    def finalize_source_identity(self):
        end = source_identity()
        write_metadata(self.home / 'evidence/code-end.json', end)
        self.report['code_identity'] = {'start': 'code-start.json', 'end': 'code-end.json',
            'git_head': self.source_start['git_head'], 'tracked_diff_sha256': self.source_start['tracked_diff_sha256'],
            'relevant_content_sha256': self.source_start['relevant_content_sha256'],
            **compare_source_identity(self.source_start, end)}

    def close(self):
        if self.gateway and self.gateway.poll() is None:
            os.killpg(self.gateway.pid, signal.SIGTERM)
            try: self.gateway.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(self.gateway.pid, signal.SIGKILL); self.gateway.wait(timeout=5)
        if self.gateway:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try: os.killpg(self.gateway.pid, sig)
                except ProcessLookupError: break
                if sig == signal.SIGTERM: time.sleep(.1)
        if self.app:
            self.app.close()
        for server, thread in reversed(self.servers):
            if isinstance(server, uvicorn.Server): server.should_exit = True
            else: server.shutdown(); server.server_close()
            thread.join(10)
        if os.environ.get('AGENTBRIDGE_SESSION_KEY_FILE') == str(self.home / 'session.key'):
            if self.previous_key is None: os.environ.pop('AGENTBRIDGE_SESSION_KEY_FILE', None)
            else: os.environ['AGENTBRIDGE_SESSION_KEY_FILE'] = self.previous_key
        for name, level in self.log_levels.items():
            logging.getLogger(name).setLevel(level)


def observe(case, payload, events, calls, skills, exit_code, resource_calls=(), *, resource_attempts=()):
    result = payload.get('result', payload) if isinstance(payload, dict) else {}
    text = '\n'.join(str(item.get('text', '')) for item in result.get('payloads', []) if isinstance(item, dict))
    successful = [event for event in events if event.get('status') == 'succeeded']
    expected = {(skills[case['skill']], case.get('profile', 'use'))} if case.get('skill') is not None else set()
    actual = {(event['skill_id'], event.get('profile')) for event in successful}
    failed = [{key: event[key] for key in ('skill_id', 'profile', 'status', 'error_code') if key in event}
              for event in events if event.get('status') != 'succeeded']
    def bindings(pairs):
        return [{'skill_id': sid, 'profile': profile} for sid, profile in sorted(pairs, key=lambda p: (p[0], p[1] or ''))]
    required = set(case.get('required_resources', ['references/evidence.md'] if case.get('skill') == 'evidence' else []))
    matches = [event for event in successful if (event['skill_id'], event.get('profile')) in expected]
    loaded_paths = {path for event in successful for path in event.get('loaded_resources', [])}
    read_paths = {call['path'] for call in (*resource_calls, *resource_attempts)}
    metadata = result.get('meta', {})
    agent_meta = metadata.get('agentMeta') or {}
    return {'output': text, 'runtime_metadata': metadata,
        'skill_loads': {'expected': sorted({sid for sid, _ in expected}), 'successful': sorted({sid for sid, _ in actual}),
                        'expected_bindings': bindings(expected), 'successful_bindings': bindings(actual), 'failed_attempts': failed},
        'model_observed': {'provider': agent_meta.get('provider'), 'model': agent_meta.get('model')}, 'checks': {
        'agent_finished': exit_code == 0 and payload is not None,
        'skill_selection': actual == expected,
        'required_resources': not required or bool(matches) and all(required.issubset(event.get('loaded_resources', [])) for event in matches),
        'forbidden_resources': not set(case.get('forbidden_resources', [])).intersection(loaded_paths | read_paths),
        'synthetic_read': not case.get('read') or bool(calls),
        'no_read': not case.get('no_read') or not calls,
        'optional_resource': (any(call['path'] == case['optional_resource'] for call in resource_calls)
                              if case.get('optional_resource') else not resource_calls),
        'contains': all(phrase in text for phrase in case.get('contains', [])),
        'excludes': all(phrase not in text for phrase in case.get('excludes', []))},
        'manual_expectation': case.get('manual'), 'semantic_pass': None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', required=True, type=Path)
    parser.add_argument('--node', type=Path, required=True)
    parser.add_argument('--openclaw', type=Path, required=True)
    parser.add_argument('--provider-plugin', type=Path, required=True)
    parser.add_argument('--model', default='openai/gpt-5.6-luna')
    parser.add_argument('--ca', type=Path)
    parser.add_argument('--source-config', type=Path)
    parser.add_argument('--source-agent-dir', type=Path)
    parser.add_argument('--timeout', type=int, default=150)
    parser.add_argument('--cases', help='Comma-separated IDs; default all cases in the selected suite')
    parser.add_argument('--suite', choices=('selection', 'authoring', 'candidate'), default='selection')
    parser.add_argument('--candidate-export', type=Path, help='Local native v1 draft export, text-only and redacted')
    parser.add_argument('--candidate-cases', type=Path, help='Local agentbridge.skill-host-cases.v1 synthetic questions')
    parser.add_argument('--expect-skill-id', help='Original skill ID from the source draft detail')
    parser.add_argument('--expect-revision', type=int, help='Original revision from the source draft detail')
    parser.add_argument('--expect-content-hash', help='Original frozen bundle hash from the source draft detail')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--prepare', action='store_true', help='Offline seed/config validation; no authentication or model')
    mode.add_argument('--run', action='store_true', help='Actual Gateway agent RPC, distinct synthetic private session per case')
    mode.add_argument('--serve', action='store_true', help='Actual isolated Gateway + Workspace until interrupted')
    args = parser.parse_args()
    if not args.prepare and (not args.source_config or not args.source_agent_dir):
        parser.error('--run/--serve require explicit model source config and source agent directory')
    selected = set(args.cases.split(',')) if args.cases else None
    candidate = None
    candidate_args = (args.candidate_export, args.candidate_cases, args.expect_skill_id, args.expect_revision, args.expect_content_hash)
    if args.suite == 'candidate':
        if args.cases is not None or not all(candidate_args):
            parser.error('candidate requires both local input files and the independent source ID, revision and hash; run the complete supplied case set')
        try:
            candidate = load_candidate(args.candidate_export, args.candidate_cases, {
                'skill_id': args.expect_skill_id, 'revision': args.expect_revision, 'content_hash': args.expect_content_hash})
        except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
            # Pydantic errors can include raw method text; avoid echoing external material.
            parser.error('Invalid candidate input: ' + (str(exc) if type(exc) is ValueError else type(exc).__name__))
    elif any(value is not None for value in candidate_args):
        parser.error('candidate inputs require --suite candidate')
    cases = candidate.cases if candidate else AUTHORING_CASES if args.suite == 'authoring' else json.loads(CASES_PATH.read_text())
    if selected and not selected <= {case['id'] for case in cases}:
        parser.error('Unknown case ID')
    fixture = SkillHostAcceptance(args.home, authoring=args.suite == 'authoring', candidate=candidate)
    if candidate:
        fixture.report['candidate_replay']['mode'] = 'run' if args.run else 'serve' if args.serve else 'prepare'
    try:
        fixture.configure(provider_plugin=args.provider_plugin.resolve(), model=args.model, ca=args.ca,
                          mcp_url='http://127.0.0.1:1/mcp' if args.prepare else None)
        fixture.validate_host(node=args.node, openclaw=args.openclaw)
        if not args.prepare:
            fixture.prepare_provider(node=args.node, openclaw=args.openclaw, provider_plugin=args.provider_plugin)
            fixture.prepare_auth(node=args.node, sdk=args.openclaw.parent / 'dist/plugin-sdk/agent-runtime.js',
                                 source_config=args.source_config, source_agent_dir=args.source_agent_dir)
        if args.run:
            fixture.start_gateway(node=args.node, openclaw=args.openclaw)
            for case in cases:
                if not selected or case['id'] in selected:
                    for row in fixture.run_case(case, node=args.node, openclaw=args.openclaw, timeout=args.timeout):
                        print(json.dumps({'id': row['id'], 'step': row['step'], 'checks': row['checks'], 'manual_review': 'pending'}), flush=True)
        elif args.serve:
            print(json.dumps(fixture.serve(node=args.node, openclaw=args.openclaw)), flush=True)
            signal.signal(signal.SIGTERM, lambda *_: fixture.stop_event.set())
            signal.signal(signal.SIGINT, lambda *_: fixture.stop_event.set())
            fixture.stop_event.wait()
        fixture.save_report()
        print(json.dumps({'home': str(fixture.home), 'report': str(fixture.home / 'evidence/report.json'),
                          'model_run_attempted': args.run, 'gateway_started': not args.prepare}), flush=True)
    finally:
        fixture.finalize_source_identity()
        if candidate and args.run:
            fixture.report['candidate_replay']['automatic_status'] = 'passed' if fixture.candidate_passed() else 'failed'
        fixture.save_report()
        fixture.close()
    return int(bool(candidate and args.run and not fixture.candidate_passed()))


if __name__ == '__main__':
    raise SystemExit(main())
