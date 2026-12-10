"""Recovery uses the saved central transaction and the original Mac pilot records."""

import json
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip('fcntl')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts/native'))
import common
import nanobot_release
import pi_local
import pi_release
import publish_progress as progress


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    root = tmp_path.resolve()

    def file(name):
        p = root / name
        common.save(p, {'fixture': name})
        return str(p)

    current = 'b' * 12
    commit = 'a' * 40
    args = SimpleNamespace(
        resume=False,
        user='fixture',
        host='fixture',
        remote_root=str(root),
        profile=file('environment.json'),
        authorization=file('authorization.json'),
        identity_label=['one', 'two'],
        expect_endpoint=['one=host', 'two=host'],
    )
    Path(args.profile).chmod(0o644)
    artifact = {'sha256': common.sha(b'wheel'), 'receiptSha256': common.sha(b'validation')}
    pub = SimpleNamespace(
        args=args,
        release=commit[:12],
        commit=commit,
        policy={'compatibleFrom': [current]},
        units={'service': b'unit'},
    )
    observed = {
        'subjects': 2,
        'routeInstalled': True,
        'portOccupied': True,
        'scopePresent': True,
        'tunnelAuthorized': True,
    }
    bots = []
    monkeypatch.setattr(nanobot_release, 'verify_bot', lambda spec: bots.append(spec['instanceId']))
    monkeypatch.setattr(nanobot_release, 'managed_jobs', lambda jobs: {})
    monkeypatch.setattr(nanobot_release, 'jobs', lambda *args: {})
    monkeypatch.setattr(nanobot_release, 'remote', lambda *args: observed.copy())
    monkeypatch.setattr(pi_local, 'job_sets', lambda *args: ({}, {}))
    monkeypatch.setattr(pi_release, 'remote', lambda *args: observed.copy())
    host = {'profileSha256': common.sha(b'mac')}
    hosts = {}
    for name in ('nanobot', 'pi'):
        runtime = root / name
        runtime.mkdir(mode=0o700)
        spec = {
            'runtimeDir': str(runtime),
            'instanceId': name,
            'subjects': {'one': 'a', 'two': 'b'},
            'serviceTokenFile': file(name + '-service'),
            'tunnelIdentityFile': file(name + '-identity'),
            'modelConfigFile': file(name + '-model'),
            'modelOAuthTokenFile': file(name + '-model-auth'),
        }
        common.save(spec['modelConfigFile'], {'authFile': spec['modelOAuthTokenFile']})
        for ref in ('a', 'b'):
            common.save(runtime / 'credentials' / (ref + '.token'), {'fixture': ref})
        old = runtime / 'releases' / current
        old.mkdir(parents=True, mode=0o700)
        common.save(old / 'host.json', {'fixture': name})
        (old / 'agentbridge.whl').write_bytes(b'original wheel')
        (old / 'agentbridge.whl').chmod(0o644)
        (runtime / 'current').symlink_to(old, target_is_directory=True)
        common.save(runtime / 'native-release.json', {'stage': 'confirmed', 'candidate': current})
        route = root / 'config' / (name + '-' + name)
        common.save(route / 'routes.json', {'fixture': 'original route'})
        common.save(route / 'service.token', {'fixture': 'original service'})
        setattr(pub, name, spec)
        hosts[name] = spec
    (root / 'config/release.env').write_text('AGENTBRIDGE_RELEASE_ID=' + current + '\n')

    def ssh(command, *, input=None):
        if command.startswith('test '):
            return subprocess.run(
                ['sh', '-c', command], text=True, capture_output=True, check=True
            ).stdout.strip()
        argv = shlex.split(command)
        assert argv[1:4] == ['-I', '-B', '-']
        return subprocess.run(
            [sys.executable, *argv[1:]], input=input, text=True, capture_output=True, check=True
        ).stdout.strip()

    pub.ssh = ssh
    plan = progress.prepare(pub, host, 'fingerprint', artifact, current, hosts)
    pub.host_admission_plan = plan
    candidate = root / 'releases' / pub.release
    candidate.mkdir(parents=True)
    (root / 'current').symlink_to(candidate, target_is_directory=True)
    (root / 'config/release.env').write_text('AGENTBRIDGE_RELEASE_ID=' + pub.release + '\n')
    return SimpleNamespace(
        pub=pub,
        hosts=hosts,
        plan=plan,
        host=host,
        observed=observed,
        artifact=artifact,
        initial=current,
        bots=bots,
        root=root,
    )


def test_partial_release_resumes_exactly_one_pending_host(fixture):
    f = fixture
    pub = f.pub
    assert progress.reported_stages(pub) == {'pi': 'pending', 'nanobot': 'pending'}
    with nanobot_release.pilot_lock(pub.nanobot):
        assert progress.begin(pub, 'nanobot', pub.nanobot, f.host) is False
        record = {'stage': 'confirmed', 'candidate': pub.release}
        progress.stamp(pub, record)
        common.save(Path(pub.nanobot['runtimeDir']) / 'native-release.json', record)
        progress.confirmed(pub, pub.nanobot)
    pub.args.resume = True
    with nanobot_release.pilot_lock(pub.nanobot):
        assert progress.begin(pub, 'nanobot', pub.nanobot, f.host) is True
    with nanobot_release.pilot_lock(pub.pi):
        assert progress.begin(pub, 'pi', pub.pi, f.host) is False
        with pytest.raises(BlockingIOError):
            with nanobot_release.pilot_lock(pub.pi):
                pytest.fail('second publisher entered the same pilot lock')
    assert f.bots == ['pi']
    assert progress.reported_stages(pub) == {'nanobot': 'confirmed', 'pi': 'started'}
    with nanobot_release.pilot_lock(pub.pi), pytest.raises(ValueError, match='unknown outcome'):
        progress.begin(pub, 'pi', pub.pi, f.host)
    assert f.bots == ['pi']


@pytest.mark.parametrize(
    'drift', ['credential', 'route', 'service', 'current_record', 'port', 'scope', 'archive', 'marker']
)
def test_drift_or_missing_evidence_cannot_start_bound_pending_host(fixture, drift):
    f = fixture
    pub = f.pub
    pub.args.resume = True
    runtime = Path(pub.pi['runtimeDir'])
    if drift == 'credential':
        common.save(runtime / 'credentials/a.token', {'changed': True})
    elif drift == 'route':
        common.save(f.root / 'config/pi-pi/routes.json', {'changed': True})
    elif drift == 'service':
        common.save(pub.pi['serviceTokenFile'], {'changed': True})
    elif drift == 'current_record':
        common.save(runtime / 'native-release.json', {'stage': 'restoring', 'candidate': pub.release})
    elif drift == 'port':
        f.observed['portOccupied'] = False
    elif drift == 'scope':
        f.observed['scopePresent'] = False
    elif drift == 'archive':
        (runtime / 'current/agentbridge.whl').write_bytes(b'changed')
    else:
        progress.marker(pub, pub.pi).unlink()
    with nanobot_release.pilot_lock(pub.pi), pytest.raises(ValueError):
        progress.begin(pub, 'pi', pub.pi, f.host)
    assert not f.bots


def test_ambiguous_progress_and_legacy_admission_cannot_replay(fixture):
    f = fixture
    pub = f.pub
    pub.args.resume = True
    with nanobot_release.pilot_lock(pub.pi):
        assert not progress.begin(pub, 'pi', pub.pi, f.host)
        common.save(
            Path(pub.pi['runtimeDir']) / 'native-release.json',
            {'stage': 'confirmed', 'candidate': pub.release, 'admissionPlan': 'wrong'},
        )
        with pytest.raises(ValueError, match='unknown outcome'):
            progress.begin(pub, 'pi', pub.pi, f.host)
        del pub.host_admission_plan
        assert progress.begin(pub, 'pi', pub.pi, f.host) is True
    assert not progress.reported_stages(pub)


def test_saved_linux_plan_binds_current_to_original_artifact_and_inputs(fixture):
    f = fixture
    p = f.root / 'releases' / f.pub.release
    state = {'status': 'confirmed', 'releaseId': f.pub.release, 'previousRelease': f.initial}
    common.save(p / 'deployment.json', state)
    (p / 'candidate.whl').write_bytes(b'wheel')
    tx = {
        'root': str(f.root),
        'releaseId': f.pub.release,
        'sha256': f.artifact['sha256'],
        'wheelName': 'candidate.whl',
        'hostAdmissionPlan': f.plan,
    }
    common.save(p / 'transaction.json', tx)
    (p / 'validation.json').write_bytes(b'validation')
    assert progress.saved(f.pub, f.artifact) == f.plan
    progress.verify_plan(f.pub, f.plan, f.host, 'fingerprint', f.artifact, f.hosts)
    for artifact, fp, hosts in [
        (f.artifact, 'changed', f.hosts),
        (f.artifact, 'fingerprint', {'nanobot': f.pub.nanobot}),
        ({**f.artifact, 'receiptSha256': 'wrong'}, 'fingerprint', f.hosts),
    ]:
        with pytest.raises(ValueError, match='differ'):
            progress.verify_plan(f.pub, f.plan, f.host, fp, artifact, hosts)
    common.save(f.pub.args.authorization, {'changed': True})
    with pytest.raises(ValueError, match='differ'):
        progress.verify_plan(f.pub, f.plan, f.host, 'fingerprint', f.artifact, f.hosts)
    (p / 'validation.json').write_bytes(b'different')
    with pytest.raises(subprocess.CalledProcessError):
        progress.saved(f.pub, f.artifact)
    (p / 'validation.json').write_bytes(b'validation')
    common.save(p / 'deployment.json', {**state, 'previousRelease': 'c' * 12})
    with pytest.raises(subprocess.CalledProcessError):
        progress.saved(f.pub, f.artifact)
    del tx['hostAdmissionPlan']
    common.save(p / 'transaction.json', tx)
    assert progress.saved(f.pub, f.artifact) is None
    common.save(p / 'deployment.json', {**state, 'status': 'switching'})
    with pytest.raises(subprocess.CalledProcessError):
        progress.saved(f.pub, f.artifact)


def test_central_changing_during_acceptance_keeps_host_pending(fixture):
    f = fixture
    f.pub.args.resume = True
    (f.root / 'config/release.env').write_text('AGENTBRIDGE_RELEASE_ID=' + 'c' * 12 + '\n')
    with nanobot_release.pilot_lock(f.pub.pi), pytest.raises(subprocess.CalledProcessError):
        progress.begin(f.pub, 'pi', f.pub.pi, f.host)
    assert progress.reported_stages(f.pub)['pi'] == 'pending'
    assert not f.bots


@pytest.mark.parametrize('maintenance', [True, False])
def test_publisher_dispatch_keeps_gateway_maintenance_and_normal_resume_separate(
    fixture, monkeypatch, maintenance
):
    import acceptance
    import gateway_maintenance
    import lifecycle
    import publish

    f = fixture
    pub = object.__new__(publish.Publisher)
    pub.__dict__.update(f.pub.__dict__)
    pub.args.offline = False
    pub.args.reuse_validation = True
    pub.args.host_profile = pub.args.profile
    f.host['runtimeDir'] = str(f.root)
    f.host['profileSha256'] = common.sha(b'mac')
    current = [f.initial]
    original = [None]
    next_acceptance = ['fail']
    pause_before_pi = [] if maintenance else ['interrupt']
    pushes = []
    staged = []
    admissions = []
    mac_activations = []

    def plan(**opts):
        return {
            'currentRelease': current[0],
            'blockers': [],
            'mcpAppRequired': False,
            'remoteUrl': 'https://github.com/guomxin/agentbridge.git',
        }

    def remote(pub, spec, action, **params):
        if action == 'stage':
            staged.append(spec['instanceId'])
        return f.observed.copy()

    def deploy(artifact):
        if pub.args.resume:
            assert current[0] == pub.release
            return
        original[0] = pub.host_admission_plan
        current[0] = pub.release
        (f.root / 'config/release.env').write_text('AGENTBRIDGE_RELEASE_ID=' + pub.release + '\n')

    def accept(*args):
        if next_acceptance:
            next_acceptance.pop()
            raise RuntimeError('offline identity expired')
        return {}

    def admit(pub, spec, mac, artifact, **kw):
        if spec['instanceId'] == 'pi' and pause_before_pi:
            pause_before_pi.pop()
            raise RuntimeError('stopped before Pi admission')
        with nanobot_release.pilot_lock(spec):
            readonly = progress.begin(pub, spec['instanceId'], spec, mac)
            admissions.append((spec['instanceId'], readonly))
            if not readonly:
                state = {'stage': 'confirmed', 'candidate': pub.release}
                progress.stamp(pub, state)
                common.save(Path(spec['runtimeDir']) / 'native-release.json', state)
                progress.confirmed(pub, spec)
        return {'ready': True}

    def command(args, **kw):
        if 'push' in args:
            pushes.append(pub.commit)
        return pub.commit if 'ls-remote' in args else '{}'

    monkeypatch.setattr(pub, 'plan', plan)
    monkeypatch.setattr(pub, 'gateway_maintenance', lambda: {'phase': 'stopped'} if maintenance else None)
    monkeypatch.setattr(pub, 'deploy', deploy)
    monkeypatch.setattr(progress, 'saved', lambda *args: original[0])
    monkeypatch.setattr(lifecycle, 'settings', lambda _: f.host)
    monkeypatch.setattr(lifecycle, 'authorize', lambda *_: True)
    monkeypatch.setattr(lifecycle, 'fingerprint', lambda _: 'fingerprint')
    monkeypatch.setattr(lifecycle, 'observe', lambda _: None)
    monkeypatch.setattr(lifecycle, 'decision', lambda *_: {'required': False})
    monkeypatch.setattr(gateway_maintenance, 'start', lambda *_: mac_activations.append(1))
    monkeypatch.setattr(acceptance, 'identity_sessions', lambda *_: {})
    monkeypatch.setattr(acceptance, 'warmup', lambda *_: None)
    monkeypatch.setattr(acceptance, 'acceptance', accept)
    monkeypatch.setattr(pi_release, 'profile_for', lambda _: pub.pi)
    monkeypatch.setattr(pi_release, 'verify_conformance', lambda *_: None)
    monkeypatch.setattr(pi_release, 'release_qualification', lambda *_: {'approved': True})
    monkeypatch.setattr(nanobot_release, 'profile_for', lambda _: pub.nanobot)
    monkeypatch.setattr(nanobot_release, 'remote', remote)
    monkeypatch.setattr(pi_release, 'remote', remote)
    monkeypatch.setattr(pi_local, 'admission', admit)
    monkeypatch.setattr(nanobot_release, 'admission', admit)
    import pi_qualification_inputs

    monkeypatch.setattr(pi_qualification_inputs, 'record_baseline', lambda *_: 'verified')
    monkeypatch.setattr(publish, 'git', lambda *_: pub.commit)
    monkeypatch.setattr(publish, 'run', command)
    monkeypatch.setattr(publish, 'candidate_artifact', lambda **_: (f.artifact, 'reused'))
    monkeypatch.setattr(publish, 'environment', lambda *_: pub.units)
    pub.args.gateway_maintenance_receipt = 'reviewed' if maintenance else None
    (f.root / 'config/release.env').write_text('AGENTBRIDGE_RELEASE_ID=' + f.initial + '\n')
    with pytest.raises(RuntimeError, match='identity expired'):
        pub.execute()
    assert not pushes and not admissions and staged == ['nanobot', 'pi']
    if maintenance:
        assert original[0] is None and len(mac_activations) == 1
    else:
        assert original[0] == f.plan
        pub.args.gateway_maintenance_receipt = 'reviewed'
        with pytest.raises(ValueError, match='Use --resume'):
            pub.execute()
        pub.args.gateway_maintenance_receipt = None
        pub.args.resume = True
    if not maintenance:
        with pytest.raises(RuntimeError, match='stopped before Pi admission'):
            pub.execute()
        assert not pushes and progress.reported_stages(pub) == {'nanobot': 'confirmed', 'pi': 'pending'}
    assert pub.execute()['pushed']
    if not maintenance:
        assert admissions == [('nanobot', False), ('nanobot', True), ('pi', False)]
        assert staged == ['nanobot', 'pi']
        assert pub.execute()['pushed']
        assert admissions[-2:] == [('nanobot', True), ('pi', True)]
    else:
        assert admissions == [('nanobot', False), ('pi', False)]
        assert len(mac_activations) == 2


@pytest.mark.parametrize('orphaned', [False, True])
def test_first_host_installation_requires_an_unambiguous_empty_predecessor(fixture, orphaned):
    f = fixture
    root = Path(f.pub.pi['runtimeDir'])
    (root / 'current').unlink()
    (root / 'native-release.json').unlink()
    for token in (root / 'credentials').iterdir():
        token.unlink()
    if orphaned:
        common.save(root / 'credentials/a.token', {'unexpected': True})
    f.observed.update(scopePresent=False, portOccupied=False, tunnelAuthorized=False)
    progress.marker(f.pub, f.pub.pi).unlink()
    (f.root / 'config/release.env').write_text('AGENTBRIDGE_RELEASE_ID=' + f.initial + '\n')
    f.pub.host_admission_plan = progress.prepare(
        f.pub, f.host, 'fingerprint', f.artifact, f.initial, {'pi': f.pub.pi}
    )
    (f.root / 'config/release.env').write_text('AGENTBRIDGE_RELEASE_ID=' + f.pub.release + '\n')
    f.pub.args.resume = True
    with nanobot_release.pilot_lock(f.pub.pi):
        if orphaned:
            with pytest.raises(ValueError, match='Uncertain'):
                progress.begin(f.pub, 'pi', f.pub.pi, f.host)
        else:
            assert progress.begin(f.pub, 'pi', f.pub.pi, f.host) is False


def test_begin_caches_observation_for_admission_without_second_observe(fixture, monkeypatch):
    f = fixture
    observe_calls = []

    def counting_remote(pub, spec, action, **kw):
        if action == 'observe':
            observe_calls.append(spec['instanceId'])
        return f.observed.copy()

    monkeypatch.setattr(pi_release, 'remote', counting_remote)
    with nanobot_release.pilot_lock(f.pub.pi):
        assert progress.begin(f.pub, 'pi', f.pub.pi, f.host) is False
    assert observe_calls == ['pi']
    cached = f.pub._last_host_observe.pop(('pi', f.pub.release))
    assert cached == f.observed
