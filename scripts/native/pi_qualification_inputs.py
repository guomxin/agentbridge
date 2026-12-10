"""Compare a confirmed Pi deployment to a new central release before reusing client observations."""
import hashlib
import json
from pathlib import Path
import re
import zipfile
from zipfile import BadZipFile

from common import private_file, read, save, sha
from pi_same_release import git, wheel_members

_PI_IGNORED_WHEEL_PREFIXES = ('agentbridge/admin/static/',)
_PI_CONFORMANCE_TEST_FILES = frozenset({
    b'tests/test_pi_private_telegram.py',
    b'tests/test_pi_central.py',
    b'tests/test_pi_journal_conformance.py',
    b'tests/test_pi_workspace_result_views.py',
    b'tests/test_pi_resume_observation.py',
})
_PI_ALLOWED_EXACT = frozenset({
    b'README.md',
    b'AGENTS.md',
    b'deploy/release-policy.json',
    b'scripts/ci_validation.py',
    b'scripts/ci_validation_plan.py',
    b'scripts/validation_plan.py',
    b'scripts/agentbridge_artifact.py',
    b'scripts/agentbridge_release.py',
    b'scripts/check_public_content.py',
    b'scripts/current_facts.py',
})


def inputs_digest(pub, spec, mac):
    # The transition describes the switch that has already completed. A proposed
    # new transition is rejected separately. The original qualification pointer,
    # account bindings, SDK pins and routes are all included in the remaining spec.
    config = {k: v for k, v in spec.items() if k != 'routeTransition'}
    model = read(private_file(spec['modelConfigFile']))
    private_inputs = [spec['modelConfigFile'], model['authFile'], spec['serviceTokenFile'],
                      spec['tunnelIdentityFile'], *(Path(spec['runtimeDir']) / 'credentials' / (ref + '.token')
                                                    for ref in spec['subjects'].values())]
    if 'modelsFile' in model:
        private_inputs.append(model['modelsFile'])
    value = {'profile': config, 'host': pub.args.host, 'remoteRoot': pub.args.remote_root,
             'units': {k: sha(v) for k, v in pub.units.items()},
             'ca': sha(Path(mac['caCertificate']).read_bytes()),
             'files': {str(p): sha(private_file(p).read_bytes()) for p in private_inputs}}
    return sha(json.dumps(value, sort_keys=True, separators=(',', ':')).encode())


def active_release(spec):
    from pi_local import current_target
    root = Path(spec['runtimeDir'])
    active = current_target(root)
    record = read(private_file(root / 'native-release.json'))
    if active is None or record.get('stage') != 'confirmed' or record.get('candidate') != active.name:
        raise ValueError('Pi qualification reuse requires a confirmed active release')
    return active


def record_baseline(pub, spec, mac, artifact):
    from nanobot_release import owned_directory, pilot_lock
    from pi_local import verify_active_configuration
    from pi_release import pinned

    receipt = pinned(spec['contractReceipt'])
    if getattr(pub.args, 'resume', False) and receipt['commit'] == pub.commit:
        return 'original_publication_required'
    with pilot_lock(spec):
        active = active_release(spec)
        archived = private_file(active / 'agentbridge.whl')
        if active.name != pub.release or sha(archived.read_bytes()) != artifact['sha256']:
            raise ValueError('Active Pi archive differs from the qualified release')
        verify_active_configuration(spec, mac, Path(spec['runtimeDir']), active)
        directory = owned_directory(Path(spec['runtimeDir']) / 'qualifications')
        origin = receipt['commit']
        inputs = inputs_digest(pub, spec, mac)
        qualified = {'commit': origin, 'qualificationCommit': origin, 'wheelSha256': receipt['wheelSha256'],
                     'inputs': inputs}
        if origin == pub.commit:
            if artifact['sha256'] != receipt['wheelSha256']:
                raise ValueError('Qualified Pi wheel differs from deployment')
        elif read(private_file(directory / (origin + '-deployment.json'))) != qualified:
            raise ValueError('Original Pi qualification inputs changed during deployment')
        entry = {**qualified, 'commit': pub.commit, 'wheelSha256': artifact['sha256']}
        path = directory / (pub.commit + '-deployment.json')
        if path.exists():
            if read(private_file(path)) != entry:
                raise ValueError('Published Pi baseline differs from its recorded inputs')
        else:
            save(path, entry)
    return 'recorded'


def compatible_source(root, original, candidate):
    if not all(re.fullmatch('[0-9a-f]{40}', value or '') for value in (original, candidate)):
        raise ValueError('Pi qualification requires exact commit identities')
    git(root, 'merge-base', '--is-ancestor', original, candidate)
    names = git(root, 'diff', '--no-ext-diff', '--no-renames', '--ignore-submodules=none',
                '--name-only', '-z', original, candidate, '--').split(b'\0')
    for name in filter(None, names):
        if (name in _PI_ALLOWED_EXACT
                or (name.startswith(b'docs/') and name.endswith(b'.md'))
                or name.startswith((
                    b'integrations/openclaw-agentbridge/',
                    b'integrations/mcp-app/',
                    b'agentbridge/admin/static/',
                    b'.github/',
                    b'scripts/native/',
                ))
                or (name.startswith(b'tests/') and not name.startswith(b'tests/support/pi_')
                    and name not in _PI_CONFORMANCE_TEST_FILES)):
            continue
        raise ValueError('Pi or shared inputs changed; qualify the new candidate')


def pi_relevant_wheel_members(path):
    members = {}
    for name, entry in wheel_members(path).items():
        if name.startswith(_PI_IGNORED_WHEEL_PREFIXES):
            continue
        if name.endswith('.dist-info/RECORD'):
            with zipfile.ZipFile(path) as archive:
                lines = [
                    line
                    for line in archive.read(name).decode('utf-8').splitlines()
                    if not line.split(',', 1)[0].startswith(_PI_IGNORED_WHEEL_PREFIXES)
                ]
            mode, is_dir, _ = entry
            members[name] = (mode, is_dir, hashlib.sha256('\n'.join(lines).encode('utf-8')).digest())
            continue
        members[name] = entry
    return members


def verify_equivalent(pub, spec, receipt, artifact):
    from common import ROOT
    import lifecycle
    from pi_local import verify_active_configuration

    if 'routeTransition' in spec or pub.policy.get('dataCompatibility') != 'no-migration':
        raise ValueError('Pi route or data transitions require fresh qualification')
    original = receipt['commit']
    compatible_source(ROOT, original, pub.commit)
    root = Path(spec['runtimeDir'])
    baseline = read(private_file(root / 'qualifications' / (original + '-deployment.json')))
    mac = lifecycle.settings(pub.args.host_profile)
    if baseline != {'commit': original, 'qualificationCommit': original, 'wheelSha256': receipt['wheelSha256'],
                    'inputs': inputs_digest(pub, spec, mac)}:
        raise ValueError('Pi deployment inputs have changed since qualification')
    active = active_release(spec)
    active_commit = git(ROOT, 'rev-parse', '--verify', active.name + '^{commit}').decode().strip()
    if not active_commit.startswith(active.name):
        raise ValueError('Active Pi release identifier does not resolve to its commit')
    compatible_source(ROOT, original, active_commit)
    git(ROOT, 'merge-base', '--is-ancestor', active_commit, pub.commit)
    # A confirmed switch can still be awaiting its final push. Resume rechecks
    # that same candidate/installed wheel and the original client evidence.
    completing_current = getattr(pub.args, 'resume', False) and active_commit == pub.commit
    if active_commit != original and not completing_current:
        confirmed = read(private_file(root / 'qualifications' / (active_commit + '-deployment.json')))
        if confirmed != {**baseline, 'commit': active_commit,
                         'wheelSha256': sha(private_file(active / 'agentbridge.whl').read_bytes())}:
            raise ValueError('Active Pi publication lacks the same qualification baseline')
    verify_active_configuration(spec, mac, root, active)
    origin = root / 'releases' / original[:12] / 'agentbridge.whl'
    if origin.resolve() != origin or sha(private_file(origin).read_bytes()) != receipt['wheelSha256']:
        raise ValueError('Original qualified Pi wheel is unavailable')
    current = Path(artifact['wheel'])
    try:
        members = pi_relevant_wheel_members(origin)
        equal = (sha(current.read_bytes()) == artifact['sha256'] and pi_relevant_wheel_members(current) == members
                 and pi_relevant_wheel_members(private_file(active / 'agentbridge.whl')) == members)
    except BadZipFile:
        equal = False
    if not equal:
        raise ValueError('Pi requires equal installed wheel contents for qualification reuse')
