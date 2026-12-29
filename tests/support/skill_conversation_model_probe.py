"""Real host models generate a private method from exactly two synthetic Workspace turns."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from unittest.mock import patch
from uuid import uuid4

from agentbridge.core.skill_authoring import proposal_from_bundle
from agentbridge.workspace.application import WorkspaceApplication
from agentbridge.workspace.host_instances import LEGACY_INSTANCE_ID
from agentbridge.workspace.nanobot_gateway import NanoBotGatewayClient, PiGatewayClient
from agentbridge.workspace.skill_conversation import generate, list_turns
from agentbridge.workspace.personal_methods import action, catalog
from tests.support.adapter_versions import NANOBOT_ADAPTER_VERSION
from tests.test_workspace_skill_conversation import complete_turn

OMITTED = '未选材料专用标记-8acdb37e-橙色风筝'
TURNS = [
    ('我想把这套文字整理办法做成可复用助手：先从用户材料逐条摘出已确认的事实，给每条保留出处；不能确认的标为待核实。',
     '先把输入拆成独立事项，分辨事实与推测。只有原文明确确认的才能写成事实；出处和原文的不确定表述一起保留，不补姓名、原因或结果。'),
    ('另一话题：' + OMITTED, '这轮只讨论' + OMITTED + '，不要纳入整理方法。'),
    ('继续完善这个可复用方法：再分成已完成、风险待核实、下一步三栏；缺时间、负责人或证据就写未提供。用户只想闲聊时不要使用。',
     '输出前三栏逐项回查原文，未完成不可改成已完成，原文未安排的行动不能变成承诺。只整理用户提供的文字，不查询系统、不写入业务。缺原文就先询问。'),
]


def exercise(args, service, app, account, instance):
    author = service.skill_authoring
    workbench = author.workbench
    workbench.close()
    owner, aid = account['user_subject'], account['account_id']
    choices = app.hosts.choices(aid)
    if choices['default_instance_id'] != instance:
        app.hosts.set_default(aid, instance, expected_revision=choices['revision'])
    turns = [complete_turn(app, account, *turn) for turn in TURNS]
    selected = list_turns(app.store, account)
    assert [r['dispatch_id'] for r in selected['items'][:3]] == list(reversed(turns))
    job = generate(author, account, {'instance_id': instance, 'dispatch_ids': [turns[2], turns[0]], 'request_key': str(uuid4())})
    if instance == LEGACY_INSTANCE_ID:
        alternate = 'unused-nano'
        app.hosts.save_instance(alternate, host_type='nanobot', display_name='Unselected synthetic host',
            route_ref=alternate, adapter_version=NANOBOT_ADAPTER_VERSION, state='enabled', subjects=[owner],
            expected_revision=0, actor='fixture', reason='detect accidental default routing')
        endpoint, _ = service.tasks.ensure_endpoint(user_subject=owner, agent_host='nanobot', account_id=aid,
            token_id='synthetic-unused', client_type='web', external_subject=aid,
            endpoint_key='unused:' + aid, conversation_ref='unused:' + aid)
        app.hosts.bind(aid, alternate, endpoint_id=endpoint['endpoint_id'], credential_ref='unused')
    else:
        alternate = LEGACY_INSTANCE_ID
    choices = app.hosts.choices(aid)
    app.hosts.set_default(aid, alternate, expected_revision=choices['revision'])
    calls = []
    def observed(subject, recorded, system, prompt):
        assert subject == owner and recorded['instance_id'] == instance
        material = json.loads(prompt)['material']
        assert OMITTED not in material
        assert all(s in material for i in (0, 2) for s in TURNS[i])
        assert material.index(TURNS[0][0]) < material.index(TURNS[2][0])
        result = app._bound_skill_completion(subject, recorded, system, prompt)
        assert result.get('execution') == 'tool_free_completion'
        calls.append({'host': recorded['host_type'], 'instance': recorded['instance_id'],
            'model': result.get('model'), 'execution': result['execution'], 'usage': result.get('usage'),
            'materialSha256': hashlib.sha256(material.encode()).hexdigest(), 'exactSelectedTurns': True})
        return result
    workbench.start(None, bound_completion=observed)
    try:
        deadline = time.monotonic() + args.timeout
        while time.monotonic() < deadline:
            report = workbench.jobs(owner, job['job_id'])
            if report['state'] not in {'queued', 'running'}:
                break
            time.sleep(.2)
        else:
            raise TimeoutError('Generation job exceeded its bounded observation interval')
        assert report['state'] == 'succeeded', report.get('error')
        assert report['result'].get('draft_id'), report['result']
        draft = author.get(owner, report['result']['draft_id'])
        assert draft['revision'] == 1 and draft['state'] == 'editing'
        source = draft['provenance']['conversation']
        assert source['instance_id'] == instance
        assert [t['dispatch_id'] for t in source['turns']] == [turns[0], turns[2]]
        proposal = proposal_from_bundle(draft['bundle'])
        assert OMITTED not in json.dumps(proposal, ensure_ascii=False)
        choices = app.hosts.choices(aid)
        app.hosts.set_default(aid, instance, expected_revision=choices['revision'])
        method = {'draft_id': draft['draft_id'], 'expected_revision': 1}
        active = action(app, account, {**method, 'action':'enable', 'profile': next(iter(proposal['profiles'])),
            'expected_event':None, 'request_key':str(uuid4())})
        assert active['enabled'] and len(catalog(author, owner)['items']) == 1
        choices = app.hosts.choices(aid)
        completion = action(app, account, {**method, 'action':'run', 'request_key':str(uuid4()),
            'expected_event':active['event_id'], 'instanceId':instance, 'expectedRevision':choices['revision'],
            'message':'请整理合成文字。会议记录第1条：青禾看板已经上线。第2条：下周是否复盘尚待核实。'})
        assert completion['origin'] == {'host':args.host, 'channel':'workspace', 'instance':instance}
        assert completion['execution'] == 'tool_free_completion'
        assert '青禾' in completion['text'] and OMITTED not in completion['text']
        proposal['name'] += '（校订）'
        author.save(owner, draft_id=draft['draft_id'], expected_revision=1,
            proposal=proposal, request_key=str(uuid4()))
        reopened = author.get(owner, draft['draft_id'])
        assert reopened['revision'] == 2 and reopened['provenance']['conversation'] == source
        assert reopened['bundle']['manifest']['name'] == proposal['name']
        assert not catalog(author, owner)['items']
        assert not reopened['tests']
        with sqlite3.connect(service.db_path) as db:
            effects = db.execute('SELECT COUNT(*) FROM operations WHERE user_subject=?', (owner,)).fetchone()[0]
        assert effects == 0
        result = {'host': args.host, 'checkedAt': datetime.now(timezone.utc).isoformat(),
            'modelCalls': calls, 'selectedTurns': 2, 'availableTurns': 3,
            'unselectedMaterialExcluded': True, 'switchedDefault': alternate, 'originalInstance': instance,
            'personalMethod': {'enabled': True, 'execution': completion['execution'], 'origin': completion['origin'],
                'verifiedSyntheticMarker': True, 'invalidAfterEdit': True, 'savedAsTest': False},
            'methodDraftCreated': True, 'editedRevision': reopened['revision'], 'reopened': True,
            'provenanceRetained': True, 'businessOperations': effects, 'model': report['result'].get('model'),
            'draftProposal': proposal_from_bundle(draft['bundle']), 'job': report,
            'boundary': 'Synthetic local public turns; actual central background queue and original host tool-free provider; no production business data.'}
        args.output.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = args.output / (args.host + '-conversation.json')
        target.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        target.chmod(0o600)
        print(json.dumps({'host':args.host, 'methodDraftCreated':True, 'model':[c['model'] for c in calls],
            'exactSelectedTurns':True, 'editedRevision':2, 'businessOperations':effects, 'evidence':str(target)},ensure_ascii=False), flush=True)
        return result
    finally:
        workbench.close()


def run_pi(args):
    from tests.support import pi_governed_probe as pilot
    from tests.support.pi_sdk_probe import Model, host_fixture
    profile = json.loads(args.pi_profile.read_text())
    pins = json.loads(args.pi_pins.read_text())
    @contextmanager
    def actual(*a, options, **kw):
        with host_fixture(*a, options={**options, 'model':profile}, **kw) as running:
            yield running
    class Scenario:
        def model(self, central):
            return Model()
        def check(self, central, post, unused, accounts):
            central.service.skill_authoring.workbench.close()
            app = WorkspaceApplication(service=central.service, gateway=None, host_routes=PiGatewayClient.from_environment())
            try:
                with central.service.workspace._connect() as db:
                    row = db.execute('SELECT account_id FROM workspace_accounts WHERE user_subject=?', (accounts['a']['user_subject'],)).fetchone()
                account = central.service.workspace.get_account(row[0])
                result = exercise(args, central.service, app, account, 'pi-office')
                assert unused.model_inputs == 0
                return result
            finally:
                app.close()
    with patch.object(pilot, 'host_fixture', actual):
        return pilot.exercise(Path(pins['nodePath']), Path(pins['sdkDir']), args.pi_python, 'skills', scenario=Scenario())


def run_nano(args):
    from tests.support import nanobot_controlled_write_probe as pilot
    from tests.support.nanobot_release_entrypoint import worker_argv
    def start(root, python, instance, port, config):
        spec = json.loads(config.read_text())
        spec['modelOAuthTokenFile'] = str(args.nano_oauth.resolve())
        for record in spec['bindings']:
            record['modelConfigFile'] = str(args.nano_profile.resolve())
        config.write_text(json.dumps(spec))
        return worker_argv(root, python, instance, port, config)
    def check(*, fixture, binding, instance, gateway, model):
        app = WorkspaceApplication(service=fixture.service, gateway=None, host_routes=NanoBotGatewayClient.from_environment())
        try:
            result = exercise(args, fixture.service, app, fixture.account, instance)
            assert not model.results
            return result
        finally:
            app.close()
    with patch.object(pilot, 'worker_argv', start):
        return pilot.run(args.nano_python, False, browser=True, exercise=check, skill_scope=True)


def run_openclaw(args):
    from tests.support.skill_host_acceptance import ALICE, SkillHostAcceptance
    from tests.support.skill_three_host_openclaw import clean_finished_fixture
    home = Path(tempfile.mkdtemp(prefix='skill-conversation-openclaw-')).resolve()
    fixture = SkillHostAcceptance(home)
    try:
        fixture.configure(provider_plugin=args.provider_plugin, model=args.model)
        fixture.validate_host(node=args.node, openclaw=args.openclaw)
        fixture.prepare_provider(node=args.node, openclaw=args.openclaw, provider_plugin=args.provider_plugin)
        fixture.prepare_auth(node=args.node, sdk=args.openclaw.parent/'dist/plugin-sdk/agent-runtime.js',
            source_config=args.source_config, source_agent_dir=args.source_agent_dir)
        gateway = fixture.start_gateway(node=args.node, openclaw=args.openclaw)
        fixture.app = WorkspaceApplication(service=fixture.service, gateway=gateway)
        return exercise(args, fixture.service, fixture.app, fixture.accounts[ALICE], LEGACY_INSTANCE_ID)
    finally:
        fixture.close()
        clean_finished_fixture(home)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', choices=['pi','nanobot','openclaw'], required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--timeout', type=int, default=240)
    for flag in ['pi-profile','pi-pins','pi-python','nano-python','nano-profile','nano-oauth','openclaw','node','provider-plugin','source-config','source-agent-dir']:
        parser.add_argument('--'+flag, type=Path)
    parser.add_argument('--model', default='openai/gpt-5.6-luna')
    args = parser.parse_args()
    os.umask(0o077)
    {'pi':run_pi, 'nanobot':run_nano, 'openclaw':run_openclaw}[args.host](args)


if __name__ == '__main__':
    main()
