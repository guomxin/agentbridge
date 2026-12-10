"""Bind deferred Mac admissions to the confirmed central release and its original preimages."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex

from common import external, private_file, read, save, sha
import nanobot_release


def digest(value):
    return sha(json.dumps(value, sort_keys=True, separators=(',', ':')).encode())


def file_hash(path):
    return sha(private_file(path).read_bytes())


def binding(pub, mac, fingerprint, artifact, hosts):
    # A single digest travels to Linux; private profile contents stay on the Mac.
    return digest(
        {
            'commit': pub.commit,
            'wheel': artifact['sha256'],
            'receipt': artifact['receiptSha256'],
            'target': [pub.args.user, pub.args.host, pub.args.remote_root],
            'policy': pub.policy,
            'units': {k: sha(v) for k, v in pub.units.items()},
            'macProfile': mac['profileSha256'],
            'macInputs': fingerprint,
            'environment': sha(external(pub.args.profile).read_bytes()),
            'authorization': file_hash(pub.args.authorization),
            'identities': sorted(pub.args.identity_label),
            'endpoints': sorted(pub.args.expect_endpoint),
            'hosts': hosts,
        }
    )


def marker(pub, spec):
    directory = nanobot_release.owned_directory(Path(spec['runtimeDir']) / 'publish-progress')
    return directory / (pub.commit + '.json')


def persist(path, value):
    save(path, value)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def staged_routes(pub, name, spec, central):
    staged = pub.args.remote_root + '/config/' + name + '-' + spec['instanceId']
    paths = [staged + '/routes.json', staged + '/service.token']
    if spec.get('routeTransition'):
        paths.extend(
            staged + '/transition-' + pub.release + '-' + phase + '.json' for phase in ('before', 'after')
        )
    remote_root = Path(pub.args.remote_root)
    # Capture the live central identity in the same SSH call as the route bytes.
    # The initial snapshot may use a legacy central layout without a current
    # pointer. A confirmed candidate always has a canonical current pointer.
    read_release = shlex.join(
        ['sed', '-n', 's/^AGENTBRIDGE_RELEASE_ID=//p', str(remote_root / 'config/release.env')]
    )
    guard = 'test "$(' + read_release + ')" = ' + shlex.quote(central)
    if central == pub.release:
        current = shlex.quote(str(remote_root / 'current'))
        target = shlex.quote(str(remote_root / 'releases' / central))
        guard += f' && test "$(readlink -f {current})" = {target}'
    checksums = pub.ssh(guard + ' && ' + shlex.join(['sha256sum', '--', *paths])).splitlines()
    if len(checksums) != len(paths) or any(
        line != line[:64] + '  ' + path or not re.fullmatch('[a-f0-9]{64}', line[:64])
        for line, path in zip(checksums, paths)
    ):
        raise ValueError('Cannot verify the originally staged host route')
    return checksums


def _preimage_with_observation(pub, name, spec, mac, *, central):
    import pi_local
    import pi_release

    root = Path(spec['runtimeDir'])
    pointer = pi_local.current_target(root)
    state = root / 'native-release.json'
    last = read(private_file(state)) if os.path.lexists(state) else {}
    # Preserve existing admission/rollback rules on the initial run. Only an
    # unambiguous original installation may be started on a subsequent run.
    files = [spec['serviceTokenFile'], spec['modelConfigFile'], spec['tunnelIdentityFile']]
    if name == 'pi':
        model = read(private_file(spec['modelConfigFile']))
        files.append(model['authFile'])
        if model.get('modelsFile'):
            files.append(model['modelsFile'])
        _, jobs = pi_local.job_sets(spec, mac)
        observation = pi_release.remote(pub, spec, 'observe')
    else:
        files.append(spec['modelOAuthTokenFile'])
        jobs = nanobot_release.managed_jobs(nanobot_release.jobs(spec, mac))
        observation = nanobot_release.remote(pub, spec, 'observe')
    credentials = [root / 'credentials' / (ref + '.token') for ref in spec['subjects'].values()]
    stable = (
        not last
        and not pointer
        and not any(os.path.lexists(p) for p in credentials)
        and not any(loaded for _, _, loaded in jobs.values())
        and not observation['scopePresent']
        and not observation['portOccupied']
        and not observation['tunnelAuthorized']
    )
    wheel_hash = None
    if pointer:
        stable = last.get('stage') == 'confirmed' and last.get('candidate') == pointer.name
        files.append(pointer / 'host.json')
        wheel = pointer / 'agentbridge.whl'
        if wheel.resolve(strict=True) != wheel or not wheel.is_file():
            raise ValueError('Original host archive wheel changed')
        wheel_hash = sha(wheel.read_bytes())
        if os.path.lexists(pointer / 'telegram.json'):
            files.append(pointer / 'telegram.json')
    snapshot = {
        'pointer': pointer.name if pointer else None,
        'transaction': last,
        'remote': observation,
        'staged': staged_routes(pub, name, spec, central),
        'wheel': wheel_hash,
        'files': [file_hash(p) for p in files],
        'credentials': [file_hash(p) if os.path.lexists(p) else None for p in credentials],
        'jobs': {label: [path.exists(), loaded] for label, (path, _, loaded) in jobs.items()},
    }
    info = {
        'stable': stable,
        'originalCandidate': last.get('candidate'),
        'originalTransaction': digest(last),
        'digest': digest(snapshot),
    }
    return info, observation


def preimage(pub, name, spec, mac, *, central):
    info, _ = _preimage_with_observation(pub, name, spec, mac, central=central)
    return info


def prepare(pub, mac, fingerprint, artifact, current, hosts):
    """Called after route staging and before deploying the central artifact."""
    before = {}
    for name, spec in hosts.items():
        with nanobot_release.pilot_lock(spec):
            before[name] = preimage(pub, name, spec, mac, central=current)
    plan = {
        'schema': 'agentbridge.host-admissions.v1',
        'predecessor': current,
        'inputs': binding(pub, mac, fingerprint, artifact, hosts),
        'hosts': before,
    }
    pending = {'plan': digest(plan), 'stage': 'pending'}
    for spec in hosts.values():
        with nanobot_release.pilot_lock(spec):
            path = marker(pub, spec)
            if os.path.lexists(path):
                if read(private_file(path)) != pending:
                    raise ValueError('A different or started host publication requires inspection')
            else:
                persist(path, pending)
    return plan


def saved(pub, artifact):
    """Read only the host plan from the original, confirmed Linux transaction."""
    root = Path(pub.args.remote_root)
    directory = root / 'releases' / pub.release
    script = """import hashlib, json, sys
from pathlib import Path

directory = Path(sys.argv[1])
root = directory.parent.parent
transaction = json.loads((directory / 'transaction.json').read_bytes())
state = json.loads((directory / 'deployment.json').read_bytes())
if (state.get('status') != 'confirmed'
        or state.get('releaseId') != directory.name or transaction['releaseId'] != directory.name
        or (root / 'current').resolve(strict=True) != directory or Path(transaction['root']).resolve() != root):
    raise ValueError('Unconfirmed transaction')

plan = transaction.get('hostAdmissionPlan')
if 'hostAdmissionPlan' in transaction:
    wheel_name = transaction['wheelName']
    wheel = directory / wheel_name
    if (Path(wheel_name).name != wheel_name or wheel.resolve(strict=True) != wheel
            or hashlib.sha256(wheel.read_bytes()).hexdigest() != sys.argv[2]
            or not isinstance(plan, dict) or plan['predecessor'] != state['previousRelease']
            or transaction['sha256'] != sys.argv[2]
            or hashlib.sha256((directory / 'validation.json').read_bytes()).hexdigest() != sys.argv[3]):
        raise ValueError('Central transaction inputs differ')
print(json.dumps(plan))
"""
    result = pub.ssh(
        shlex.join(
            [
                str(directory / 'venv/bin/python'),
                '-I',
                '-B',
                '-',
                str(directory),
                artifact['sha256'],
                artifact['receiptSha256'],
            ]
        ),
        input=script,
    )
    return json.loads(result)


def verify_plan(pub, plan, mac, fingerprint, artifact, hosts):
    if (
        plan.get('schema') != 'agentbridge.host-admissions.v1'
        or set(plan['hosts']) != set(hosts)
        or plan['inputs'] != binding(pub, mac, fingerprint, artifact, hosts)
    ):
        raise ValueError('Release inputs differ from the original central host admission plan')


def begin(pub, name, spec, mac):
    """Under the pilot lock, decide whether admission must be read-only."""
    plan = getattr(pub, 'host_admission_plan', None)
    if plan is None:
        return pub.args.resume
    path = marker(pub, spec)
    record = read(private_file(path))
    signature = digest(plan)
    if (
        not isinstance(record, dict)
        or record.get('plan') != signature
        or record.get('stage') not in ('pending', 'started', 'confirmed')
    ):
        raise ValueError('Missing or changed original host admission progress')
    if record['stage'] != 'pending':
        state = read(private_file(Path(spec['runtimeDir']) / 'native-release.json'))
        if (
            state.get('stage') != 'confirmed'
            or state.get('candidate') != pub.release
            or not (
                state.get('admissionPlan') == signature
                or (
                    plan['hosts'][name]['originalCandidate'] == pub.release
                    and digest(state) == plan['hosts'][name]['originalTransaction']
                )
            )
        ):
            raise ValueError(
                'Host admission was started with an unknown outcome; inspect the original transaction'
            )
        return True
    expected = plan['hosts'][name]
    if pub.args.resume and not expected['stable']:
        raise ValueError('Uncertain original host predecessor; inspect the original transaction')
    current_preimage, observation = _preimage_with_observation(pub, name, spec, mac, central=pub.release)
    if current_preimage != expected:
        raise ValueError('Original host predecessor, bindings or staged route changed')
    if pub.args.resume:
        nanobot_release.verify_bot(spec)
    persist(path, {'plan': signature, 'stage': 'started'})
    if not hasattr(pub, '_last_host_observe') or pub._last_host_observe is None:
        pub._last_host_observe = {}
    pub._last_host_observe[(name, pub.release)] = observation
    return False


def stamp(pub, record):
    plan = getattr(pub, 'host_admission_plan', None)
    if plan is not None:
        record['admissionPlan'] = digest(plan)


def confirmed(pub, spec):
    plan = getattr(pub, 'host_admission_plan', None)
    if plan is not None:
        persist(marker(pub, spec), {'plan': digest(plan), 'stage': 'confirmed'})


def reported_stages(pub):
    """Best-effort display only. A started intent is not proof of completion."""
    plan = getattr(pub, 'host_admission_plan', None)
    if not isinstance(plan, dict):
        return {}
    stages = {}
    for name in ('nanobot', 'pi'):
        if name not in plan.get('hosts', {}):
            continue
        try:
            spec = getattr(pub, name)
            path = Path(spec['runtimeDir']) / 'publish-progress' / (pub.commit + '.json')
            record = read(private_file(path))
            if record.get('plan') == digest(plan) and record.get('stage') in (
                'pending',
                'started',
                'confirmed',
            ):
                stages[name] = record['stage']
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            pass
    return stages
