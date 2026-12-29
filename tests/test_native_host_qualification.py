"""Impact selection and publication boundary. All targets and observations are synthetic."""
from argparse import Namespace
from contextlib import contextmanager
from pathlib import Path
import json
import shlex
import subprocess
import sys
import zipfile

import pytest

pytest.importorskip('fcntl', reason='Native releases require POSIX')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts/native'))
import common
import host_observation as observation
import host_qualification as checks
import host_scope
import lifecycle
import pi_qualification_inputs as pi_inputs
import publish
from tests.support import host_release_echo as echo
from tests.support import openclaw_release_workspace as openclaw

NO_MIGRATION = {'dataCompatibility': 'no-migration'}
ENABLED = {'requiredLevel': 'L3'}


@pytest.mark.parametrize('name,expected', [
    ('agentbridge/workspace/application.py', host_scope.ALL),
    ('agentbridge/core/dispatch.py', host_scope.ALL),
    ('agentbridge/business_skills/weekly.md', host_scope.ALL),
    ('future/runtime.json', host_scope.ALL),
    ('integrations/openclaw-agentbridge/lib/bridge.js', {'openclaw'}),
    ('integrations/pi-agentbridge/pi_agentbridge/worker.mjs', {'pi'}),
    ('tests/support/pi_archive_probe.py', {'pi'}),
    ('integrations/nanobot-agentbridge/pyproject.toml', {'nanobot'}),
    ('integrations/nanobot-agentbridge/nanobot_agentbridge/server.py', host_scope.ADAPTERS),
    ('integrations/reference-host/reference_host/bound_coordinator.py', host_scope.ADAPTERS),
    ('agentbridge/admin/static/admin.js', set()),
    ('docs/发布.md', set()), ('tests/test_workspace.py', set()), ('scripts/native/publish.py', set()),
    ('integrations/mcp-app/src/index.ts', set()), ('integrations/openclaw-agentbridge/test/ui.test.js', set()),
])
def test_packaged_dependencies(name, expected):
    assert set(host_scope.consumers(name.encode())) == expected


def test_verified_ancestor_diff_includes_deletions_and_both_sides_of_moves(tmp_path):
    def git(*args):
        return common.run(['git', '-c', 'user.name=fixture', '-c', 'user.email=test@example.invalid',
                           '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false', *args], cwd=tmp_path)

    def commit():
        git('add', '.')
        git('commit', '-qm', 'fixture')
        return git('rev-parse', 'HEAD')

    git('init', '-q')
    plugin = tmp_path / 'integrations/openclaw-agentbridge/index.js'
    plugin.parent.mkdir(parents=True)
    plugin.write_text('source')
    original = commit()
    target = tmp_path / 'integrations/pi-agentbridge/renamed\ncode'
    target.parent.mkdir(parents=True)
    plugin.rename(target)
    candidate = commit()
    plan = host_scope.plan(tmp_path, original[:12], candidate, NO_MIGRATION, ENABLED, ENABLED)
    assert plan['affected'] == ['openclaw', 'pi'] and plan['baseCommit'] == original
    assert host_scope.plan(tmp_path, original[:12], candidate, NO_MIGRATION, None, None)['affected'] == ['openclaw']
    with pytest.raises(ValueError, match='shared inputs changed'):
        pi_inputs.compatible_source(tmp_path, original, candidate)
    target.unlink()
    newer = commit()
    assert host_scope.affected(tmp_path, candidate, newer) == {'pi'}
    for base in (None, 'f' * 12, newer[:12]):
        unknown = host_scope.plan(tmp_path, base, candidate, NO_MIGRATION, ENABLED, ENABLED)
        assert unknown['reason'] == 'unverified_diff' and set(unknown['affected']) == host_scope.ALL
    assert set(host_scope.plan(tmp_path, candidate[:12], newer, {}, ENABLED, ENABLED)['affected']) == host_scope.ALL
    (tmp_path / 'README.md').write_text('unchanged host')
    docs = commit()
    assert host_scope.plan(tmp_path, newer[:12], docs, NO_MIGRATION, {'routeTransition': {}}, ENABLED)['affected'] == ['nanobot']
    pi_inputs.compatible_source(tmp_path, newer, docs)


def artifact(root, core='same', admin='first'):
    wheel = root / 'release.whl'
    with zipfile.ZipFile(wheel, 'w') as archive:
        archive.writestr('agentbridge/core.py', core)
        archive.writestr('agentbridge/admin/static/test.js', admin)
        archive.writestr('agentbridge.dist-info/RECORD', 'agentbridge/core.py,hash,10\nagentbridge/admin/static/test.js,' + admin)
    return {'wheel': str(wheel), 'sha256': common.sha(wheel.read_bytes())}


def captures(directory):
    rows = []
    for slot in ('first', 'second'):
        marker = 'AB-' + common.sha((directory.name + slot).encode())[:32]
        path = directory / (slot + '.txt')
        path.write_text(echo._PROMPT + marker + '\n' + marker + '\n')
        path.chmod(0o600)
        rows.append({'markerSha256': common.sha(marker.encode()), 'captureSha256': common.sha(path.read_bytes()),
                     **{k + 'Sha256': common.sha((directory.name + k + slot).encode()) for k in ('dispatch', 'subject', 'run')}})
    return rows


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    profile = tmp_path / 'env.json'
    mac = {'profileSha256': '1' * 64, 'configPath': str(tmp_path / 'mac.json')}
    common.save(mac['configPath'], {'agents': {'defaults': {'model': 'openai/test'}}})
    mac['stateDir'] = str(tmp_path / 'state')
    (tmp_path / 'state/agents/main/agent').mkdir(parents=True)
    provider = tmp_path / 'state/npm/projects/openclaw-codex-x/node_modules/@openclaw/codex'
    common.save(provider / 'package.json', {'name': '@openclaw/codex'})
    common.save(provider / 'node_modules/@openai/codex/bin/codex.js', {})
    monkeypatch.setattr(lifecycle, 'fingerprint', lambda _: 'gateway')
    nano = {'schema': 'agentbridge.nanobot-mac-pilot.v1', 'enginePython': sys.executable,
            'modelConfigFile': str(tmp_path / 'model.json')}
    common.save(nano['modelConfigFile'], {'agents': {'defaults': {'model': 'openai-codex/test'}}})
    pub = object.__new__(publish.Publisher)
    pub.commit, pub.release, pub.pi, pub.nanobot, pub.units = 'a' * 40, 'a' * 12, None, nano, {}
    pub.args = Namespace(profile=str(profile), remote_root=str(tmp_path / 'server'), offline=False, resume=False,
                         host_profile='fixture', authorization='review', identity_label=[], expect_endpoint=[],
                         reuse_validation=True, host='fixture.invalid')
    server = Path(pub.args.remote_root)
    active = server / 'releases' / ('b' * 12)
    active.mkdir(parents=True)
    (server / 'current').symlink_to(active)
    (server / 'config').mkdir()
    (server / 'config/release.env').write_text('AGENTBRIDGE_RELEASE_ID=' + active.name + '\n')
    common.save(active / 'deployment.json', {'releaseId': active.name, 'status': 'confirmed'})

    def record(records=None):
        common.save(active / 'transaction.json', {'releaseId': active.name, **(
            {'hostWorkspace': records} if records is not None else {})})
    record()

    def ssh(command, *, input):
        argv = shlex.split(command)
        assert argv[:4] == ['python3', '-I', '-B', '-'] and argv[4:] == [str(server), active.name]
        return subprocess.check_output([sys.executable, *argv[1:]], input=input, text=True)

    monkeypatch.setattr(pub, 'ssh', ssh)
    pkg = artifact(tmp_path)
    refs = {}

    def pin(component, **overrides):
        host = component
        directory = tmp_path / host
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / 'observation.json'
        data = observation.header(host, mac if host == 'openclaw' else nano, pub.commit, pkg['sha256'])
        common.save(path, {**data, 'observedAt': common.timestamp(), 'accounts': captures(directory), **overrides})
        refs[host] = {'path': str(path), 'sha256': common.sha(path.read_bytes())}
        common.save(profile, {'acceptance': {'hostObservations': refs}})
        pub._profile_sha = common.sha(profile.read_bytes())

    common.save(profile, {})
    pub._profile_sha = common.sha(profile.read_bytes())

    def plan(changed=observation.HOSTS):
        return {'currentRelease': active.name, 'mcpAppRequired': False, 'remoteUrl': 'https://fixture.invalid',
                'nanoBotPilot': {'remote': {'scopePresent': True}}, 'blockers': [], 'productionActions': False,
                'hostScope': {'affected': list(changed), 'enabled': list(observation.HOSTS)}}
    return Namespace(pub=pub, plan=plan, pin=pin, mac=mac, pkg=pkg, record=record, refs=refs, active=active)


def test_review_reuses_only_unchanged_confirmed_inputs(fixture, tmp_path):
    f = fixture
    f.pin('openclaw')
    f.pin('nanobot')
    first = f.plan()
    previous = checks.review(f.pub, first, f.pkg, f.mac)
    assert not first['blockers'] and all(r['status'] == 'verified' for r in first['hostObservations'].values())
    assert str(tmp_path) not in json.dumps(previous) and 'model' not in json.dumps(previous)
    f.record(previous)
    f.pub.commit = 'c' * 40
    admin = artifact(tmp_path, admin='changed')
    plan = f.plan([])
    assert checks.review(f.pub, plan, admin, f.mac) == previous
    assert all(r == {'status': 'reused', 'qualificationCommit': 'a' * 40} for r in plan['hostObservations'].values())
    for hosts in (['openclaw'], ['nanobot'], list(observation.HOSTS)):
        plan = f.plan(hosts)
        checks.review(f.pub, plan, admin, f.mac)
        assert [a['component'] for a in plan['nextActions']] == hosts
    plan = f.plan([])
    checks.review(f.pub, plan, artifact(tmp_path, core='changed'), f.mac)
    assert len(plan['blockers']) == 2


def test_legacy_unchanged_host_is_not_reported_as_observed(fixture):
    f = fixture
    plan = f.plan(['nanobot'])
    records = checks.review(f.pub, plan, f.pkg, f.mac)
    assert plan['hostObservations']['openclaw'] == {'status': 'required', 'reason': 'no_baseline'}
    assert 'openclaw' not in records
    assert [a['component'] for a in plan['nextActions']] == ['openclaw', 'nanobot']
    f.pin('openclaw')
    f.pin('nanobot')
    f.record(checks.review(f.pub, f.plan(), f.pkg, f.mac))
    f.pub.commit = 'd' * 40
    plan = f.plan([])
    plan['nanoBotPilot']['remote']['scopePresent'] = False
    checks.review(f.pub, plan, f.pkg, f.mac)
    assert [a['component'] for a in plan['nextActions']] == ['nanobot']


@pytest.mark.parametrize('overrides', [
    {'commit': 'c' * 40}, {'wheelSha256': 'c' * 64}, {'syntheticModel': True},
    {'businessToolsUsed': True}, {'model': 'other'}, {'client': 'api'}, {'host': 'nanobot'},
])
def test_fresh_observation_must_match_host_and_candidate(fixture, overrides):
    f = fixture
    f.pin('nanobot')
    f.pin('openclaw', **overrides)
    plan = f.plan(['openclaw'])
    checks.review(f.pub, plan, f.pkg, f.mac)
    assert [a['component'] for a in plan['nextActions']] == ['openclaw']


def test_recheck_private_evidence_after_reuse_and_configuration_change(fixture, tmp_path):
    f = fixture
    f.pin('openclaw')
    f.pin('nanobot')
    f.record(checks.review(f.pub, f.plan(), f.pkg, f.mac))
    f.pub.commit = 'd' * 40
    (tmp_path / 'openclaw/second.txt').write_text('modified')
    f.pub.nanobot['instanceId'] = 'changed'
    plan = f.plan([])
    checks.review(f.pub, plan, f.pkg, f.mac)
    assert len(plan['blockers']) == 2


def test_prepare_lists_all_missing_hosts_and_direct_apply_stops_before_staging(fixture, monkeypatch):
    f = fixture
    pub = f.pub
    monkeypatch.setattr(pub, 'plan', lambda **kw: f.plan())
    monkeypatch.setattr(lifecycle, 'settings', lambda _: f.mac)
    monkeypatch.setattr(lifecycle, 'authorize', lambda *_: None)
    monkeypatch.setattr(publish, 'candidate_artifact', lambda **kw: (f.pkg, 'reused'))
    monkeypatch.setattr(publish, 'git', lambda op, *_: pub.commit if op == 'rev-parse' else '')
    monkeypatch.setattr(publish.nanobot_release, 'remote', lambda *_: pytest.fail('stage reached'))
    monkeypatch.setattr(pub, 'deploy', lambda *_: pytest.fail('deploy reached'))
    pub.pi = {'requiredLevel': 'L3'}
    monkeypatch.setattr(publish.pi_release, 'release_qualification', lambda *_: {'approved': False})
    monkeypatch.setattr(pub, 'plan', lambda **kw: {**f.plan(), 'piPilot': {}})
    prepared = pub.prepare()
    assert prepared['status'] == 'blocked' and prepared['artifact'] == f.pkg
    assert [a['component'] for a in prepared['nextActions']] == ['pi', 'openclaw', 'nanobot']
    pub.pi = None
    f.pin('openclaw')
    f.pin('nanobot')
    assert pub.prepare()['status'] == 'prepared'
    # Passing both isolated observations cannot make the missing live archive safe.
    with pytest.raises(ValueError, match='Fixed OpenClaw'):
        pub.execute()
    Path(f.refs['nanobot']['path']).write_text('{}')
    result = pub.execute()
    assert result['status'] == 'blocked' and not result['productionActions']
    assert [a['component'] for a in result['nextActions']] == ['nanobot']


def test_issuer_waits_for_final_host_checks_and_uses_full_manifest(fixture, tmp_path, monkeypatch):
    f = fixture
    manifest = tmp_path / 'manifest.json'
    common.save(manifest, {'commit': f.pub.commit})
    monkeypatch.setattr(publish, 'candidate_artifact', lambda **_: ({**f.pkg, 'manifest': str(manifest)}, 'reused'))
    monkeypatch.setattr(observation, 'run', lambda args: f.pub.commit if args[1] == 'rev-parse' else '')
    monkeypatch.setattr(observation, 'profile', lambda *_: f.mac)
    monkeypatch.setattr(echo, 'observe', lambda app, accounts, host, directory, timeout: captures(directory))

    @contextmanager
    def workspace(home, spec, options):
        assert options.commit == f.pub.commit and options.wheel_sha256 == f.pkg['sha256']
        yield None, [], 'openai/test'
        if options.fail:
            raise ValueError('failed final host checks')

    monkeypatch.setattr(openclaw, 'workspace', workspace)
    options = Namespace(host='openclaw', profile='fixture', timeout=1, directory=tmp_path / 'bad', fail=True)
    with pytest.raises(ValueError, match='final host checks'):
        observation.collect(options)
    assert not (options.directory / 'observation.json').exists()
    options.fail, options.directory = False, tmp_path / 'good'
    ref = observation.collect(options)
    assert checks.check_receipt(ref, options.host, f.mac, f.pub.commit, f.pkg['sha256'], set())['receiptSha256'] == ref['sha256']


def test_legacy_layout_needs_baseline_but_old_resume_keeps_original_rules(fixture):
    f = fixture
    f.pub.args.resume = True
    plan = f.plan([])
    checks.review(f.pub, plan, f.pkg, f.mac)
    assert not plan['blockers'] and all(v['status'] == 'legacy_resume' for v in plan['hostObservations'].values())
    f.pub.args.resume = False
    server = Path(f.pub.args.remote_root)
    (server / 'current').unlink()
    f.active.rename(server / 'old-layout-fixture')
    plan = f.plan([])
    checks.review(f.pub, plan, f.pkg, f.mac)
    assert len(plan['blockers']) == 2
    f.pin('openclaw')
    f.pin('nanobot')
    plan = f.plan([])
    checks.review(f.pub, plan, f.pkg, f.mac)
    assert not plan['blockers']
    (server / 'config/release.env').write_text('AGENTBRIDGE_RELEASE_ID=' + '1' * 12)
    with pytest.raises(subprocess.CalledProcessError):
        checks.review(f.pub, f.plan(), f.pkg, f.mac)


def test_new_provider_or_copied_host_run_cannot_reuse_evidence(fixture, tmp_path):
    f = fixture
    f.pin('openclaw')
    f.pin('nanobot')
    f.record(checks.review(f.pub, f.plan(), f.pkg, f.mac))
    provider = next((tmp_path / 'state').rglob('package.json'))
    common.save(provider, {'name': '@openclaw/codex', 'version': '2'})
    plan = f.plan([])
    checks.review(f.pub, plan, f.pkg, f.mac)
    assert plan['hostObservations']['openclaw'] == {'status': 'required', 'reason': 'inputs_changed'}
    f.pin('openclaw')
    original = common.read(f.refs['openclaw']['path'])['accounts']
    rows = common.read(f.refs['nanobot']['path'])['accounts']
    rows[0]['runSha256'] = original[0]['runSha256']
    f.pin('nanobot', accounts=rows)
    plan = f.plan()
    checks.review(f.pub, plan, f.pkg, f.mac)
    assert [a['component'] for a in plan['nextActions']] == ['nanobot']


def test_reports_only_enabled_hosts_including_pi_original_commit(fixture):
    f = fixture
    f.pin('openclaw')
    plan = f.plan([])
    plan['hostScope']['enabled'] = ['pi', 'openclaw']
    plan['piPilot'] = {'remote': {'scopePresent': True},
                       'compatibility': {'approved': True, 'reusedQualification': True,
                                         'qualificationCommit': 'e' * 40}}
    records = checks.review(f.pub, plan, f.pkg, f.mac)
    assert not plan['blockers'] and set(records) == {'openclaw'}
    assert plan['hostObservations'] == {
        'pi': {'status': 'reused', 'qualificationCommit': 'e' * 40},
        'openclaw': {'status': 'verified', 'qualificationCommit': f.pub.commit},
    }
    plan['piPilot']['remote']['scopePresent'] = False
    checks.review(f.pub, plan, f.pkg, f.mac)
    assert plan['blockers'] and plan['nextActions'][0]['action'] == 'check_central_ownership'
    assert plan['hostObservations']['pi']['status'] == 'required'


def test_central_scope_can_require_fresh_pi_despite_unchanged_mac(fixture):
    f = fixture
    f.pub.pi = ENABLED
    f.pin('openclaw')
    plan = f.plan(['pi'])
    plan['hostScope']['enabled'] = ['pi', 'openclaw']
    plan['piPilot'] = {'remote': {'scopePresent': True},
                       'compatibility': {'approved': True, 'reusedQualification': True,
                                         'qualificationCommit': 'e' * 40}}
    checks.review(f.pub, plan, f.pkg, f.mac)
    assert plan['blockers'] and not plan['piPilot']['compatibility']['approved']
    assert plan['hostObservations']['pi']['status'] == 'required'
    assert [a['action'] for a in plan['nextActions']] == ['provide_candidate_qualification']


def test_blocks_mismatched_tool_routes_and_openclaw_runtime_model(fixture):
    f = fixture
    f.pin('openclaw')
    f.pin('nanobot')
    routes = {
        'version': 2,
        'subjects': ['alice'],
        'routes': [
            {'host': 'openclaw', 'instance': 'openclaw-gateway', 'version': '0.4.161',
             'model': 'openai/stale', 'channel': 'web', 'protocol': 'responses', 'mode': 'nativeStep'},
            {'host': 'nanobot', 'instance': 'nanobot-office', 'version': '0.3.24',
             'model': 'openai-codex/stale', 'channel': 'web', 'protocol': 'responses', 'mode': 'nativeStep'},
        ],
    }
    f.pub.units = {'agentbridge.service': f"[Service]\nEnvironment='AGENTBRIDGE_CONVERSATION_TOOL_ROUTES={json.dumps(routes)}'\n".encode()}
    plan = f.plan([])
    checks.review(f.pub, plan, f.pkg, f.mac)
    assert 'openclaw AGENTBRIDGE_CONVERSATION_TOOL_ROUTES model differs from configured host model' in plan['blockers']
    assert 'nanobot AGENTBRIDGE_CONVERSATION_TOOL_ROUTES model differs from configured host model' in plan['blockers']

    # Align routes to match configured models -> passes cleanly.
    routes['routes'][0]['model'] = 'openai/test'
    routes['routes'][1]['model'] = 'openai-codex/test'
    f.pub.units = {'agentbridge.service': f"[Service]\nEnvironment='AGENTBRIDGE_CONVERSATION_TOOL_ROUTES={json.dumps(routes)}'\n".encode()}
    plan = f.plan([])
    checks.review(f.pub, plan, f.pkg, f.mac)
    assert not plan['blockers']

    # Mismatched OpenClaw conversationRuntimeModel -> blocked before deploy.
    common.save(f.mac['configPath'], {
        'agents': {'defaults': {'model': 'openai/test'}},
        'plugins': {'entries': {'agentbridge-interactions': {'config': {'conversationRuntimeModel': 'openai/other'}}}},
    })
    plan = f.plan([])
    checks.review(f.pub, plan, f.pkg, f.mac)
    assert 'openclaw conversationRuntimeModel differs from agents.defaults.model' in plan['blockers']
