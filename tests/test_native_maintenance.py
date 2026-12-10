"""Offline native maintenance boundary tests: never contact/start production."""
import argparse
import hashlib
import json
from pathlib import Path
import plistlib
import sys
import tempfile
from unittest import mock

import pytest
pytest.importorskip('fcntl', reason='Native macOS/POSIX maintenance uses fcntl lifecycle leases')

NATIVE = Path(__file__).resolve().parents[1] / 'scripts/native'
sys.path.insert(0, str(NATIVE))
import common
import lifecycle
import publish
import validation
import acceptance


@pytest.fixture
def private(tmp_path):
    def write(name, data):
        path = tmp_path / name
        path.write_text(json.dumps(data) if isinstance(data, (dict, list)) else data)
        path.chmod(0o600)
        return path
    return write


@pytest.fixture
def host(tmp_path, private):
    return {'node': '/usr/bin/true', 'openclaw': '/usr/bin/true', 'port': 18789,
            'runtimeDir': str(tmp_path / 'runtime'), 'stateDir': str(tmp_path),
            'configPath': str(private('openclaw.json', {})),
            'envFile': str(private('host.env', 'A=literal$(id)\n')),
            'caCertificate': str(private('ca.crt', 'test-only')),
            'environment': {'HOME': str(tmp_path), 'OPENCLAW_CONFIG_PATH': str(tmp_path / 'openclaw.json')},
            'tunnel': {'host': 'example.invalid', 'user': 'test', 'remotePort': 18789,
                       'identityFile': str(private('key', 'test-only')),
                       'knownHostsFile': str(private('known_hosts', 'test-only'))}}


def test_plist_safety_and_private_render(host, tmp_path):
    destination = tmp_path / 'new'
    with mock.patch.object(lifecycle, 'run') as execute:
        lifecycle.render(host, destination)
    assert execute.call_count == 2
    for path in destination.glob('*.plist'):
        assert path.stat().st_mode & 0o077 == 0
        value = plistlib.loads(path.read_bytes())
        assert value['KeepAlive'] is True
    tunnel = lifecycle.plists(host)['tunnel']['ProgramArguments']
    assert '127.0.0.1:18789:127.0.0.1:18789' in tunnel
    for flag in ('StrictHostKeyChecking=yes', 'ExitOnForwardFailure=yes', 'BatchMode=yes', 'ServerAliveCountMax=2'):
        assert flag in tunnel
    gateway = lifecycle.plists(host)['gateway']['ProgramArguments']
    assert gateway[-4:] == ['--bind', 'loopback', '--port', '18789']
    assert '--force' not in gateway
    with pytest.raises(FileExistsError):
        lifecycle.render(host, destination)


def test_dotenv_is_literal_and_rejects_insecure_tls(private):
    assert common.environment_file(private('literal.env', 'A=$(touch nope)\n'))['A'] == '$(touch nope)'
    with pytest.raises(ValueError):
        common.environment_file(private('bad.env', 'NODE_TLS_REJECT_UNAUTHORIZED=0'))


def test_private_files_and_public_profile_refused(tmp_path, private):
    p = private('secret', 'x')
    p.chmod(0o644)
    with pytest.raises(ValueError):
        common.private_file(p)
    with pytest.raises(ValueError):
        common.external(common.ROOT / 'secrets.json')


@pytest.mark.parametrize('current,candidate,resume,expected', [
    ('a' * 12, 'b' * 12, False, 'compatible'),
    ('b' * 12, 'b' * 12, True, 'already_current'),
])
def test_release_compatibility(current, candidate, resume, expected):
    policy = {'schemaVersion': 'agentbridge.release-policy.v1', 'compatibleFrom': ['a' * 12], 'dataCompatibility': 'no-migration'}
    assert publish.compatibility(current, candidate, policy, resume) == expected


@pytest.mark.parametrize('current,policy,resume', [
    ('bad', {}, False), ('c' * 12, {}, False),
    ('a' * 12, {'schemaVersion': 'agentbridge.release-policy.v1', 'compatibleFrom': ['a' * 12], 'dataCompatibility': 'reviewed-schema-transition'}, False),
    ('a' * 12, {}, True),
])
def test_release_preflight_fails_closed(current, policy, resume):
    with pytest.raises(ValueError):
        publish.compatibility(current, 'b' * 12, policy, resume)


def test_forward_only_preflight_requires_explicit_review_reason():
    policy = {'schemaVersion':'agentbridge.release-policy.v1', 'compatibleFrom':['a'*12],
              'dataCompatibility':'reviewed-forward-only'}
    with pytest.raises(ValueError):
        publish.compatibility('a'*12, 'b'*12, policy)
    policy['reason'] = 'Previous code ignores newly persisted execution restrictions.'
    assert publish.compatibility('a'*12, 'b'*12, policy) == 'compatible'


def test_ancestor_policy_compatibility_and_deploy_resolution(tmp_path, monkeypatch):
    policy = {'schemaVersion': 'agentbridge.release-policy.v1', 'compatibleFrom': 'ancestor', 'dataCompatibility': 'no-migration', 'reason': 'ok'}
    with pytest.raises(ValueError, match='verified Git ancestor'):
        publish.check_policy('a' * 12, policy, ancestor_verified=False)
    publish.check_policy('a' * 12, policy, ancestor_verified=True)
    for mode in ('reviewed-forward-only', 'reviewed-schema-transition'):
        with pytest.raises(ValueError, match='exact predecessor'):
            publish.check_policy('a' * 12, {**policy, 'dataCompatibility': mode}, ancestor_verified=True)
    with mock.patch.object(publish, 'verify_git_ancestor', return_value='a' * 40) as verify:
        assert publish.compatibility('a' * 12, 'b' * 12, policy) == 'compatible'
        verify.assert_called_once_with('a' * 12, 'HEAD')

    wheel = tmp_path / 'pkg.whl'
    wheel.write_bytes(b'wheel')
    manifest = tmp_path / 'artifact.json'
    manifest.write_text('{}')
    receipt = tmp_path / 'validation.json'
    receipt.write_text('{}')
    pub = object.__new__(publish.Publisher)
    pub.args = argparse.Namespace(resume=False, remote_root='/home/test/agentbridge', host='example.invalid')
    pub.commit, pub.release = 'b' * 40, 'b' * 12
    pub.policy = policy
    pub.units = {}
    pub.ssh_options = []
    pub.target = 'root@example.invalid'
    pub._verified_predecessor = 'a' * 12
    monkeypatch.setattr(publish, 'verify_git_ancestor', lambda live, cand: 'a' * 40)
    monkeypatch.setattr(publish, 'run', lambda *a, **kw: None)
    captured = {}
    def fake_ssh(_script, *, input=None, timeout=1800):
        captured['input'] = input
    monkeypatch.setattr(pub, 'ssh', fake_ssh)
    pub.deploy({'wheel': str(wheel), 'manifest': str(manifest), 'receiptPath': str(receipt),
                'receiptSha256': common.sha(receipt.read_bytes()), 'sha256': common.sha(wheel.read_bytes())})
    import base64, re as _re
    m = _re.search(r"printf '%s' '?([^'\s]+)'? \| base64 --decode > \"\$tmp/config\.json\"", captured['input'])
    tx = json.loads(base64.b64decode(m.group(1)))
    assert tx['policy']['compatibleFrom'] == ['a' * 12]
    assert tx['policy']['resolvedFrom'] == 'ancestor'


def test_unit_hash_and_external_path_gate(private):
    unit = private('unit', 'approved bytes')
    units = {name: {'path': str(unit), 'sha256': common.sha(unit.read_bytes())}
             for name in ('agentbridge.service', 'agentbridge-backup.service', 'agentbridge-backup.timer')}
    profile = private('profile.json', {'schema': 'agentbridge.environment.v1', 'host': 'host', 'root': '/home/test', 'units': units})
    assert len(publish.environment(profile, 'host', '/home/test')) == 3
    unit.write_text('changed')
    with pytest.raises(ValueError):
        publish.environment(profile, 'host', '/home/test')


def test_conditional_restart_pid_start_and_content():
    process = {'pid': 10, 'started': 'original'}
    baseline = {'fingerprint': 'abc', 'runtime': process}
    assert not lifecycle.decision('abc', baseline, process)['required']
    assert lifecycle.decision('def', baseline, process)['reason'] == 'inputs_changed'
    assert lifecycle.decision('abc', baseline, {'pid': 10, 'started': 'reused-pid'})['required']
    assert lifecycle.decision('abc', baseline, None)['required']


def test_content_fingerprint_ignores_docs_but_tracks_host_env(host, tmp_path):
    plugin = tmp_path / 'integrations/openclaw-agentbridge'
    (plugin / 'lib').mkdir(parents=True)
    (plugin / 'index.js').write_bytes(b'hello\r\n')
    with mock.patch.object(lifecycle, 'ROOT', tmp_path):
        original = lifecycle.fingerprint(host)
        (plugin / 'index.js').write_bytes(b'hello\n')
        (plugin / 'README.md').write_text('documentation change')
        assert lifecycle.fingerprint(host) == original
        Path(host['envFile']).write_text('A=changed')
        assert lifecycle.fingerprint(host) != original




def test_full_validation_stops_before_receipt_on_failure():
    with mock.patch.object(validation, 'run', side_effect=RuntimeError('test failure')) as execute:
        with pytest.raises(RuntimeError):
            validation.validate(full=True)
    assert execute.call_count == 1
    assert Path(execute.call_args.args[0][1]).name == 'validation_plan.py'


def test_full_validation_preserves_required_checks():
    with mock.patch.object(validation, 'run') as execute:
        validation.validate(full=True)
    calls = [c.args[0] for c in execute.call_args_list]
    assert len(calls) == 1
    assert Path(calls[0][1]).name == 'validation_plan.py'
    assert calls[0][2:] == ['full', '--root', validation.ROOT]
    # The common runner owns stage ordering/evidence; test_validation_plan uses
    # real subprocesses to prove failed/missing stages cannot reach finish.
    from scripts.validation_plan import plan, CHECKS
    assert [s['id'] for s in plan(validation.ROOT)['stages']] == CHECKS


def test_targeted_validation_never_invokes_full_runner():
    with mock.patch.object(validation, 'run') as execute:
        result = validation.validate(tests=['tests/test_native_maintenance.py'])
    assert not result['formalReceipt']
    assert all('full' not in call.args[0] for call in execute.call_args_list)


@pytest.mark.parametrize('state,strict,events', [
    ('valid', False, ['verify']), ('missing', False, ['full', 'verify']),
    ('invalid', False, ['verify', 'full', 'verify']),
    ('invalid', True, ['verify']), ('running', False, []),
])
def test_publish_reuses_only_verified_evidence(tmp_path, monkeypatch, state, strict, events):
    from scripts import validation_plan
    artifact_module = validation_plan.artifact_module()
    receipt = tmp_path / 'output/release-validation/full.json'
    if state != 'missing':
        common.save(receipt, {'status': 'running' if state == 'running' else 'succeeded'})
    calls = []
    def verify(root, checked_receipt):
        assert root == tmp_path and checked_receipt == receipt
        calls.append('verify')
        if state == 'invalid' and 'full' not in calls:
            raise ValueError('wheel or inputs changed')
        return {'wheel': 'verified.whl', 'manifest': str(tmp_path / 'artifact.json')}
    def full(root, checked_receipt, artifact, *, mcp_app):
        assert root == tmp_path and checked_receipt == receipt and artifact is artifact_module
        calls.append('full')
        common.save(receipt, {'status': 'succeeded'})
    monkeypatch.setattr(artifact_module, 'verify', verify)
    monkeypatch.setattr(validation_plan, '_run_full', full)
    if state == 'running' or (strict and state == 'invalid'):
        with pytest.raises(ValueError):
            validation_plan.prepare_candidate(tmp_path, reuse_only=strict)
    else:
        result = validation_plan.prepare_candidate(tmp_path, reuse_only=strict)
        assert result['artifact']['wheel'] == 'verified.whl'
        assert result['validation'] == ('full' if 'full' in events else 'reused')
    assert calls == events


def test_offline_plan_never_connects_and_reports_branch_blocker():
    publisher = object.__new__(publish.Publisher)
    publisher.args = argparse.Namespace(resume=False, reuse_validation=False)
    publisher.commit = 'a' * 40
    publisher.units = {'unit': b'x'}
    def git(*args):
        if args[:2] == ('rev-parse', '--abbrev-ref'):
            return 'codex/macos-native-migration'
        if args[0] == 'remote':
            return 'https://github.com/guomxin/agentbridge.git'
        if args[0] == 'status':
            return ''
        return 'a' * 40
    with mock.patch.object(publish, 'git', side_effect=git), mock.patch.object(publisher, 'ssh') as ssh:
        result = publisher.plan(offline=True)
    ssh.assert_not_called()
    assert result['releasePreflight'] == 'not_checked_offline'
    assert not result['releaseBranchAllowed']
    assert result['blockers']


def test_prepare_reports_live_predecessor_and_package_mismatch_before_build(monkeypatch):
    p = object.__new__(publish.Publisher)
    p.args = argparse.Namespace(resume=False, reuse_validation=False, remote_root='/fixture')
    p.commit, p.release, p.units = 'a' * 40, 'a' * 12, {}
    p.policy = {}
    p.pi, p.nanobot = None, {'adapterVersion': '0.3.8'}
    monkeypatch.setattr(p, 'ssh', lambda *_: 'b' * 12)
    def git(*args):
        if args[0] == 'remote':
            return 'https://github.com/guomxin/agentbridge.git'
        if args[0] == 'show':
            return '[project]\nversion = "0.3.9"'
        if args[0] == 'rev-parse':
            return 'main' if '--abbrev-ref' in args else p.commit
        return ''
    monkeypatch.setattr(publish, 'git', git)
    monkeypatch.setattr(publish.nanobot_release, 'observability',
                        lambda *_args, **_kwargs: {'compatibility': {'approved': True}})
    monkeypatch.setattr(publish, 'candidate_artifact', lambda **_: pytest.fail('built a blocked candidate'))
    result = p.prepare()
    assert result['status'] == 'blocked' and result['currentRelease'] == 'b' * 12
    assert result['hostVersions']['nanobot'] == {'candidate': '0.3.9', 'reviewed': '0.3.8'}
    assert len(result['blockers']) == 2


def test_resume_uses_saved_transaction_without_upload():
    publisher = object.__new__(publish.Publisher)
    publisher.args = argparse.Namespace(resume=True, remote_root='/home/test/agentbridge')
    publisher.release = 'a' * 12
    with mock.patch.object(publisher, 'ssh') as ssh, mock.patch.object(publish, 'run') as execute:
        publisher.deploy({})
    execute.assert_not_called()
    assert '--complete' in ssh.call_args.args[0]
    assert 'transaction.json' in ssh.call_args.args[0]


@pytest.mark.parametrize('pi_ready', [False, True])
def test_prepare_collects_one_artifact_with_readonly_preflight_and_reports_qualification(monkeypatch, pi_ready):
    p = object.__new__(publish.Publisher)
    p.args = argparse.Namespace(identity_label=['first', 'second'], expect_endpoint=['a=b'], host_profile='reviewed',
                                reuse_validation=False)
    p.commit, p.pi = 'a' * 40, {'instanceId': 'fixture', 'requiredLevel': 'L3'}
    monkeypatch.setattr(p, 'plan', lambda **_: {'blockers': [publish.PI_QUALIFICATION_BLOCKER],
        'piPilot': {'compatibility': {'approved': False}}, 'currentRelease': 'b' * 12, 'mcpAppRequired': True, 'productionActions': False})
    monkeypatch.setattr(lifecycle, 'settings', lambda _: {})
    checked = []
    monkeypatch.setattr(acceptance, 'identity_sessions', lambda host, labels: checked.extend(labels))
    monkeypatch.setattr(publish, 'git', lambda cmd, *_: p.commit if cmd == 'rev-parse' else
                        'integrations/mcp-app/src/index.ts' if cmd == 'diff' else '')
    def artifact(*, require_receipt, mcp_app):
        assert not require_receipt and mcp_app
        return {'sha256': 'fixture'}, 'reused'
    monkeypatch.setattr(publish, 'candidate_artifact', artifact)
    monkeypatch.setattr(publish.pi_release, 'release_qualification',
                        lambda *args: {'approved': pi_ready})
    result = p.prepare()
    assert result['status'] == ('prepared' if pi_ready else 'blocked')
    assert result['artifact'] == {'sha256': 'fixture'} and result['validation'] == 'reused'
    assert checked == ['first', 'second'] and not result['productionActions']
    assert bool(result['blockers']) is not pi_ready


def test_failed_identity_preflight_precedes_artifact_or_deployment(monkeypatch):
    p = object.__new__(publish.Publisher)
    p.args = argparse.Namespace(offline=False, resume=False, host_profile='reviewed', authorization='reviewed',
                                identity_label=['first', 'second'], expect_endpoint=['a=b'])
    monkeypatch.setattr(p, 'plan', lambda: {'currentRelease': 'b' * 12, 'mcpAppRequired': False, 'blockers': [], 'remoteUrl': 'https://example.invalid'})
    monkeypatch.setattr(lifecycle, 'settings', lambda _: {})
    monkeypatch.setattr(lifecycle, 'authorize', lambda *_: None)
    monkeypatch.setattr(lifecycle, 'fingerprint', lambda *_: {})
    monkeypatch.setattr(acceptance, 'smoke', lambda *_: {'sessionStatus': 'expired'})
    monkeypatch.setattr(publish, 'candidate_artifact', lambda **_: pytest.fail('Full ran after failed preflight'))
    monkeypatch.setattr(p, 'deploy', lambda *_: pytest.fail('remote mutation'))
    with pytest.raises(ValueError, match='session is not active'):
        p.execute()


def test_publisher_identifies_an_existing_full_from_different_python_before_rebuilding(tmp_path, monkeypatch):
    monkeypatch.setattr(publish, 'ROOT', tmp_path)
    monkeypatch.setattr(publish, 'git', lambda *_: 'a' * 40)
    common.save(tmp_path / 'output/release-validation/full.json', {
        'status': 'succeeded', 'inputs': {'commit': 'a' * 40},
        'plan': {'stages': [{'id':'python-full', 'command':['/a/different/venv/bin/python']}]}})
    monkeypatch.setattr(publish, 'run', lambda *_args, **_kw: pytest.fail('started another Full'))
    with pytest.raises(RuntimeError, match='another Python environment'):
        publish.candidate_artifact(require_receipt=False)


def test_failed_warmup_retains_pending(host):
    root = Path(host['runtimeDir'])
    root.mkdir()
    common.save(root / 'warmup.pending.json', {'fingerprint': 'abc'})
    common.save(root / 'gateway-baseline.json', {'fingerprint': 'abc', 'runtime': {'pid': 1}})
    with mock.patch.object(lifecycle, 'observe', return_value={'pid': 1}), mock.patch.object(lifecycle, 'fingerprint', return_value='abc'), mock.patch.object(acceptance, 'host_run', return_value={'status': 'error'}):
        with pytest.raises(ValueError):
            acceptance.warmup(host)
    assert (root / 'warmup.pending.json').exists()


def test_failed_deployment_cannot_push(host):
    publisher = object.__new__(publish.Publisher)
    publisher.args = argparse.Namespace(offline=False, reuse_validation=True, resume=False,
        host_profile='private', authorization='private', identity_label=[], expect_endpoint=[],
        profile='private', host='example.invalid', remote_root='/home/test')
    publisher.commit = 'a' * 40
    publisher.units = {'unit': b'x'}
    plan = {'currentRelease': 'b' * 12, 'mcpAppRequired': False, 'blockers': [], 'remoteUrl': 'https://github.com/guomxin/agentbridge.git'}
    with mock.patch.object(publisher, 'plan', return_value=plan), \
         mock.patch.object(lifecycle, 'settings', return_value=host), \
         mock.patch.object(lifecycle, 'authorize'), \
         mock.patch.object(lifecycle, 'fingerprint', return_value='same'), \
         mock.patch.object(publish, 'environment', return_value=publisher.units), \
         mock.patch.object(publish, 'git', return_value=publisher.commit), \
         mock.patch.object(publish, 'candidate_artifact', return_value=({}, 'reused')), \
         mock.patch.object(publish, 'run', return_value='{}') as execute, \
         mock.patch.object(publisher, 'deploy', side_effect=RuntimeError('injected failure')):
        with pytest.raises(RuntimeError, match='injected failure'):
            publisher.execute()
    assert not any('push' in c.args[0] for c in execute.call_args_list)






def test_observe_normalizes_localized_process_start(host, monkeypatch):
    monkeypatch.setenv('LC_ALL', 'zh_CN.UTF-8')
    monkeypatch.setenv('LANG', 'zh_CN.UTF-8')
    def execute(args, **kwargs):
        if args[0] == '/bin/launchctl':
            return 'pid = 123\n'
        if args[0] == '/bin/ps':
            env = kwargs.get('env', {})
            return ('Wed Sep 30 01:23:25 2026' if env.get('LC_ALL') == env.get('LANG') == 'C'
                    else '三 9月/30 01:23:25 2026')
        return 'p123\nn127.0.0.1:18789\n'
    import io
    with mock.patch.object(lifecycle, 'run', side_effect=execute), \
         mock.patch.object(lifecycle.urllib.request, 'urlopen', return_value=io.BytesIO(b'{"ready":true,"failing":[]}')):
        observed = lifecycle.observe(host)
    assert observed == {'pid': 123, 'started': 'Wed Sep 30 01:23:25 2026'}


def test_runtime_uses_normalized_observation_without_second_ps(host, tmp_path):
    observed = {'pid': 123, 'started': 'Wed Sep 30 01:23:25 2026'}
    host['openclawLogDir'] = str(tmp_path)
    from datetime import datetime, timezone
    start = datetime(2026, 9, 30, 1, 23, 25).astimezone(timezone.utc).isoformat()
    version = common.read(common.ROOT / 'integrations/openclaw-agentbridge/package.json')['version']
    common.save(Path(host['configPath']), {'plugins': {'entries': {
        'agentbridge-interactions': {'hooks': {'allowConversationAccess': True}}}}})
    Path(host['runtimeDir']).mkdir()
    Path(host['runtimeDir'], 'gateway.out.log').write_text(
        start + f' [plugins] AgentBridge interaction plugin registered (version={version}, state=test)\n')
    responses = [{'rpc': {'ok': True}, 'cli': {'version': '2026.7.1'},
                  'gateway': {'version': '2026.7.1'}, 'pluginVersionDrift': {'drifts': []}},
                 {'plugin': {'status': 'loaded', 'version': version},
                  'policy': {'allowConversationAccess': True},
                  'typedHooks': [{'name': name} for name in acceptance.required_runtime_hooks(version)]}]
    with mock.patch.object(lifecycle, 'observe', return_value=observed), \
         mock.patch.object(acceptance, 'host_run', side_effect=responses) as inspected, \
         mock.patch.object(acceptance, 'run', side_effect=AssertionError('Unexpected second ps')):
        result = acceptance.runtime(host)
        assert result['rpc'] == 'ok'
        assert result['nativeHooks'] == sorted(acceptance.required_runtime_hooks(version))
    assert '--runtime' in inspected.call_args_list[1].args[1]


def registered_host(host, private):
    from datetime import datetime, timezone
    host.update(preparationOnly=False, profileSha256='a' * 64)
    ownership = private('ownership.json', {
        'schema': 'agentbridge.host-ownership.v1', 'bindings': lifecycle.authorization_bindings(host),
        'gatewaySingleOwner': True, 'tunnelSingleOwner': True, 'identityBindingsReviewed': True,
        'checkedAt': datetime.now(timezone.utc).isoformat(),
    })
    path = ownership.parent / 'authorization.json'
    result = lifecycle.register(host, ownership, path)
    assert result['productionActions'] is False
    return path, ownership


def test_host_registration_binding_and_changed_ownership(host, private):
    path, ownership = registered_host(host, private)
    assert lifecycle.authorize(host, path)['schema'] == 'agentbridge.host-authorization.v1'
    host['profileSha256'] = 'changed'
    with pytest.raises(ValueError, match='reviewed'):
        lifecycle.authorize(host, path)
    host['profileSha256'] = 'a' * 64
    original = Path(host['caCertificate']).read_bytes()
    Path(host['caCertificate']).write_bytes(b'new CA')
    with pytest.raises(ValueError, match='reviewed'):
        lifecycle.authorize(host, path)
    Path(host['caCertificate']).write_bytes(original)
    with mock.patch.object(lifecycle, 'host_id', return_value='another login'):
        with pytest.raises(ValueError, match='reviewed'):
            lifecycle.authorize(host, path)
    ownership.write_text('{}')
    with pytest.raises(ValueError, match='ownership'):
        lifecycle.authorize(host, path)


def test_preparation_missing_and_legacy_evidence_never_start(host, private):
    path, _ = registered_host(host, private)
    host['preparationOnly'] = True
    with mock.patch.object(lifecycle, 'run') as execute:
        with pytest.raises(ValueError, match='Preparation'):
            lifecycle.manage(host, 'start', 'gateway', path)
    execute.assert_not_called()
    host['preparationOnly'] = False
    legacy = private('old.json', {'schema': 'agentbridge.mac-cutover.v1'})
    with pytest.raises(ValueError, match='authorization'):
        lifecycle.authorize(host, legacy)
    path.chmod(0o644)
    with pytest.raises(ValueError, match='Private file'):
        lifecycle.authorize(host, path)


def test_registration_refuses_incomplete_stale_and_overwrite(host, private):
    path, ownership = registered_host(host, private)
    with pytest.raises(FileExistsError):
        lifecycle.register(host, ownership, path)
    value = common.read(ownership)
    value['checkedAt'] = '2000-01-01T00:00:00+00:00'
    ownership.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='last 24 hours'):
        lifecycle.register(host, ownership, ownership.parent / 'new.json')
    value['gatewaySingleOwner'] = False
    ownership.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='ownership'):
        lifecycle.register(host, ownership, ownership.parent / 'new.json')


def test_private_file_symlink_is_rejected(private):
    target = private('source-secret', 'fixture')
    link = target.parent / 'alias'
    link.symlink_to(target)
    with pytest.raises(ValueError, match='symbolic'):
        common.private_file(link)


def test_host_changes_during_validation_refuse_before_deploy(host):
    publisher = object.__new__(publish.Publisher)
    publisher.args = argparse.Namespace(offline=False, reuse_validation=True, resume=False,
        host_profile='private', authorization='private', identity_label=[], expect_endpoint=[],
        profile='private', host='example.invalid', remote_root='/home/test')
    publisher.commit = 'a' * 40
    publisher.units = {'unit': b'x'}
    with mock.patch.object(publisher, 'plan', return_value={'currentRelease': 'b' * 12, 'mcpAppRequired': False, 'blockers': [], 'remoteUrl': 'https://github.com/guomxin/agentbridge.git'}), \
         mock.patch.object(lifecycle, 'settings', return_value=host), \
         mock.patch.object(lifecycle, 'authorize'), \
         mock.patch.object(lifecycle, 'fingerprint', side_effect=['before', 'changed']), \
         mock.patch.object(publish, 'environment', return_value=publisher.units), \
         mock.patch.object(publish, 'git', return_value=publisher.commit), \
         mock.patch.object(publish, 'candidate_artifact', return_value=({}, 'reused')), \
         mock.patch.object(publish, 'run', return_value='{}'), \
         mock.patch.object(publisher, 'deploy') as deploy:
        with pytest.raises(ValueError, match='changed during validation'):
            publisher.execute()
    deploy.assert_not_called()


def test_apply_returns_outstanding_evidence_before_any_mutation(monkeypatch):
    pub = object.__new__(publish.Publisher)
    pub.args = argparse.Namespace(offline=False, resume=False, host_profile='reviewed',
                                  authorization='reviewed', identity_label=[], expect_endpoint=[])
    plan = {'blockers': [publish.PI_QUALIFICATION_BLOCKER], 'remoteUrl': 'https://test.invalid/'}
    pending = {'status': 'blocked', 'artifact': {'sha256': 'candidate'}, 'nextActions': ['required evidence']}
    monkeypatch.setattr(pub, 'plan', lambda: plan)
    monkeypatch.setattr(lifecycle, 'settings', lambda _: {})
    monkeypatch.setattr(lifecycle, 'authorize', lambda *_: None)
    monkeypatch.setattr(lifecycle, 'fingerprint', lambda _: {})
    monkeypatch.setattr(pub, 'prepare', lambda existing: pending if existing is plan else pytest.fail('changed plan'))
    monkeypatch.setattr(pub, 'deploy', lambda *_: pytest.fail('deployed without qualification'))
    assert pub.execute() == pending


def test_reused_validation_skips_second_plan_and_checks_artifact_before_push(tmp_path, host, monkeypatch):
    receipt = tmp_path / 'validation.json'
    wheel = tmp_path / 'pkg.whl'
    receipt.write_text('{"status":"succeeded"}')
    wheel.write_bytes(b'wheel-bytes')
    artifact = {
        'receiptPath': str(receipt),
        'receiptSha256': common.sha(receipt.read_bytes()),
        'wheel': str(wheel),
        'sha256': common.sha(wheel.read_bytes()),
    }
    publisher = object.__new__(publish.Publisher)
    publisher.args = argparse.Namespace(
        offline=False, reuse_validation=True, resume=False,
        host_profile='private', authorization='private', identity_label=[], expect_endpoint=[],
        profile=str(tmp_path / 'env.json'), host='example.invalid', remote_root='/home/test',
        github_identity=None, github_known_hosts=None,
    )
    Path(publisher.args.profile).write_text('{"schema":"agentbridge.environment.v1"}')
    publisher._profile_sha = common.sha(Path(publisher.args.profile).read_bytes())
    publisher.commit, publisher.release = 'a' * 40, 'a' * 12
    publisher.units = {'unit': b'x'}
    plan_calls = []

    def fake_plan():
        plan_calls.append(1)
        return {'currentRelease': 'b' * 12, 'mcpAppRequired': False, 'blockers': [],
                'remoteUrl': 'https://github.com/guomxin/agentbridge.git'}

    monkeypatch.setattr(publisher, 'plan', fake_plan)
    monkeypatch.setattr(lifecycle, 'settings', lambda _: host)
    monkeypatch.setattr(lifecycle, 'authorize', lambda *_: None)
    monkeypatch.setattr(lifecycle, 'fingerprint', lambda _: 'same')
    monkeypatch.setattr(lifecycle, 'observe', lambda _: None)
    monkeypatch.setattr(lifecycle, 'decision', lambda *_: {'required': False})
    monkeypatch.setattr(acceptance, 'warmup', lambda *_: None)
    monkeypatch.setattr(acceptance, 'acceptance', lambda *_: {'status': 'succeeded'})
    monkeypatch.setattr(publish, 'environment', lambda *_: pytest.fail('unexpected profile re-read'))
    monkeypatch.setattr(publish, 'git', lambda *_: publisher.commit)
    monkeypatch.setattr(publish, 'candidate_artifact', lambda **_: (artifact, 'reused'))
    monkeypatch.setattr(publisher, 'deploy', lambda *_: None)
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        if 'ls-remote' in argv:
            return publisher.commit
        return ''

    monkeypatch.setattr(publish, 'run', fake_run)
    result = publisher.execute()
    assert result['pushed'] is True
    assert len(plan_calls) == 1
    assert not any('agentbridge_artifact.py' in str(a) for cmd in calls for a in cmd)

    # Tampered wheel before push must fail closed without invoking git push.
    calls.clear()
    wheel.write_bytes(b'tampered')
    with pytest.raises(ValueError, match='wheel changed'):
        publisher.execute()
    assert not any('push' in cmd for cmd in calls)


def test_apply_profile_defaults_resolves_pinned_inputs_and_rejects_mismatches(tmp_path):
    identity = tmp_path / 'id_ed25519'
    known = tmp_path / 'known_hosts'
    gh_identity = tmp_path / 'gh_id'
    gh_known = tmp_path / 'gh_known'
    host_profile = tmp_path / 'mac-host.json'
    auth = tmp_path / 'authorization.json'
    for item in (identity, known, gh_identity, gh_known, host_profile, auth):
        item.write_text('fixture')

    full_profile = tmp_path / 'env-full.json'
    full_profile.write_text(json.dumps({
        'schema': 'agentbridge.environment.v1',
        'host': '10.10.50.213',
        'user': 'deployer',
        'root': '/home/deployer/agentbridge',
        'ssh': {'identity': str(identity), 'knownHosts': str(known)},
        'github': {'identity': str(gh_identity), 'knownHosts': str(gh_known)},
        'macHost': {'profile': str(host_profile), 'authorization': str(auth)},
        'acceptance': {'identityLabels': ['用户甲', '用户乙'], 'expectEndpoints': ['a=telegram', 'b=web']},
    }))

    minimal = argparse.Namespace(
        profile=str(full_profile), host=None, user=None, remote_root=None,
        identity=None, known_hosts=None, github_identity=None, github_known_hosts=None,
        host_profile=None, authorization=None, identity_label=[], expect_endpoint=[],
    )
    publish.apply_profile_defaults(minimal)
    assert minimal.host == '10.10.50.213'
    assert minimal.user == 'deployer'
    assert minimal.remote_root == '/home/deployer/agentbridge'
    assert minimal.identity == str(identity)
    assert minimal.known_hosts == str(known)
    assert minimal.github_identity == str(gh_identity)
    assert minimal.github_known_hosts == str(gh_known)
    assert minimal.host_profile == str(host_profile)
    assert minimal.authorization == str(auth)
    assert minimal.identity_label == ['用户甲', '用户乙']
    assert minimal.expect_endpoint == ['a=telegram', 'b=web']

    legacy_profile = tmp_path / 'env-legacy.json'
    legacy_profile.write_text(json.dumps({
        'schema': 'agentbridge.environment.v1',
        'host': '10.10.50.213',
        'root': '/home/guomao/agentbridge',
    }))
    missing_ssh = argparse.Namespace(profile=str(legacy_profile), identity=None, known_hosts=None)
    with pytest.raises(ValueError, match='SSH identity and known-hosts required'):
        publish.apply_profile_defaults(missing_ssh)

    legacy_ok = argparse.Namespace(
        profile=str(legacy_profile), host=None, user=None, remote_root=None,
        identity=str(identity), known_hosts=str(known),
    )
    publish.apply_profile_defaults(legacy_ok)
    assert (legacy_ok.host, legacy_ok.user, legacy_ok.remote_root) == ('10.10.50.213', 'root', '/home/guomao/agentbridge')

    for attr, bad, msg in (
        ('user', 'root', 'Explicit user differs'),
        ('identity', str(gh_identity), 'Explicit SSH input differs'),
        ('github_identity', str(identity), 'Explicit GitHub SSH input differs'),
        ('host_profile', str(auth), 'Explicit Mac host input differs'),
    ):
        args = argparse.Namespace(
            profile=str(full_profile), host=None, user=None, remote_root=None,
            identity=None, known_hosts=None, github_identity=None, github_known_hosts=None,
            host_profile=None, authorization=None, identity_label=[], expect_endpoint=[],
        )
        setattr(args, attr, bad)
        with pytest.raises(ValueError, match=msg):
            publish.apply_profile_defaults(args)
