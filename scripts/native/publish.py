"""Native release planning/transport. Reuses the existing Linux transaction."""
from __future__ import annotations
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tomllib
import uuid
from common import ROOT, external, private_file, read, run, save, sha, timestamp
import host_qualification
import host_scope
import nanobot_release
import pi_release
from pi_same_release import ORIGINS

PI_QUALIFICATION_BLOCKER = 'Pi runtime or candidate qualification is not approved'


def git(*args):
    return run(['git', *args])


def environment_profile(path, host, root):
    profile = read(external(path))
    if profile.get('schema') != 'agentbridge.environment.v1' or profile.get('host') != host or profile.get('root') != root:
        raise ValueError('Environment profile differs from explicit target')
    return profile


def environment(path, host, root):
    profile = environment_profile(path, host, root)
    units = {}
    for name in ('agentbridge.service', 'agentbridge-backup.service', 'agentbridge-backup.timer'):
        entry = profile['units'][name]
        data = external(entry['path']).read_bytes()
        if sha(data) != entry['sha256']:
            raise ValueError('Reviewed environment unit hash mismatch: ' + name)
        units[name] = data
    return units


def verify_git_ancestor(current_release, candidate='HEAD'):
    try:
        commit = git('rev-parse', '--disambiguate=' + current_release)
        if not re.fullmatch(current_release + r'[0-9a-f]{28}', commit) or git('cat-file', '-t', commit) != 'commit':
            raise RuntimeError('Unresolved release ID')
        git('merge-base', '--is-ancestor', commit, candidate)
        return commit
    except RuntimeError:
        raise ValueError(f'Live release {current_release} is not a verified Git ancestor of {candidate}') from None


def check_policy(current, policy, *, ancestor_verified=False):
    if not isinstance(policy, dict) or policy.get('schemaVersion') != 'agentbridge.release-policy.v1':
        raise ValueError('Review the schemaVersion in deploy/release-policy.json')
    mode = policy.get('dataCompatibility')
    if mode not in ('no-migration', 'reviewed-schema-transition', 'reviewed-forward-only'):
        raise ValueError('Review dataCompatibility in deploy/release-policy.json')
    allowed = policy.get('compatibleFrom')
    if mode == 'no-migration' and allowed == 'ancestor':
        if not ancestor_verified:
            raise ValueError(f'Live release {current} must be a verified Git ancestor for compatibleFrom="ancestor" in deploy/release-policy.json')
    elif (not isinstance(allowed, list)
            or not all(isinstance(v, str) and re.fullmatch(r'[0-9a-f]{12}', v) for v in allowed)
            or len(allowed) != len(set(allowed)) or current not in allowed):
        raise ValueError(f'Review compatibility with {current} and record the exact predecessor in deploy/release-policy.json')
    if mode == 'reviewed-forward-only' and not (isinstance(policy.get('reason'), str) and policy['reason'].strip()):
        raise ValueError('Record the reviewed forward-only compatibility reason in deploy/release-policy.json')
    if mode == 'reviewed-schema-transition':
        from scripts.agentbridge_release import DATABASES
        changes = policy.get('schemaTransitions')
        if not isinstance(changes, dict) or not changes or not set(changes).issubset(DATABASES):
            raise ValueError('Record the reviewed database names in deploy/release-policy.json')
        for transition in changes.values():
            for key in ('beforeSha256', 'afterSha256'):
                value = transition.get(key) if isinstance(transition, dict) else None
                if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
                    raise ValueError('Record the reviewed before/after SHA-256 in deploy/release-policy.json')


def compatibility(current, candidate, policy, resume=False, *, ancestor_verified=None):
    if not all(re.fullmatch(r'[0-9a-f]{12}', x) for x in (current, candidate)):
        raise ValueError('Exact current and candidate release IDs required')
    if current == candidate:
        return 'already_current'
    if resume:
        raise ValueError('Resume candidate is not current')
    if (ancestor_verified is None and isinstance(policy, dict)
            and policy.get('dataCompatibility') == 'no-migration'
            and policy.get('compatibleFrom') == 'ancestor'):
        verify_git_ancestor(current, 'HEAD')
        ancestor_verified = True
    check_policy(current, policy, ancestor_verified=bool(ancestor_verified))
    return 'compatible'


def candidate_artifact(*, require_receipt, mcp_app=False):
    receipt = ROOT / 'output/release-validation/full.json'
    if receipt.is_file():
        try:
            previous = read(receipt)
            python = next(stage['command'][0] for stage in previous['plan']['stages'] if stage['id'] == 'python-full')
            if (previous['status'] == 'succeeded' and python != sys.executable
                    and previous['inputs']['commit'] == git('rev-parse', 'HEAD')):
                raise RuntimeError('This candidate has a Full from another Python environment. '
                                   'Use the original checkout and interpreter, or explicitly rebuild with validate --full.')
        except (ValueError, KeyError, IndexError, TypeError, StopIteration):
            pass  # The formal verifier handles malformed and legacy receipts.
    command = [sys.executable, ROOT / 'scripts/validation_plan.py', 'prepare', '--root', ROOT]
    if require_receipt:
        command.append('--reuse-only')
    if mcp_app:
        command.append('--mcp-app')
    result = json.loads(run(command, timeout=7200))
    return {**result['artifact'], 'receiptPath': result['receiptPath'],
            'receiptSha256': result['receiptSha256']}, result['validation']


def mcp_app_changed(current, candidate):
    if not current:
        return None
    try:
        return bool(git('diff', '--name-only', current, candidate, '--', 'integrations/mcp-app'))
    except RuntimeError:
        return True  # An unavailable comparison cannot narrow the release plan.


def _resolve_profile_pair(args, section, mapping, mismatch_message):
    for key, attr in mapping.items():
        if key not in section:
            continue
        value = section[key]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'Invalid environment profile setting: {key}')
        explicit = getattr(args, attr, None)
        if explicit is not None and explicit != value:
            raise ValueError(mismatch_message)
        setattr(args, attr, value)


def _resolve_profile_list(args, section, key, attr, mismatch_message):
    if key not in section:
        return
    values = section[key]
    if not isinstance(values, list) or any(not isinstance(item, str) or not item.strip() for item in values):
        raise ValueError(f'Invalid environment profile setting: {key}')
    explicit = list(getattr(args, attr, None) or ())
    if explicit and explicit != values:
        raise ValueError(mismatch_message)
    if not explicit:
        setattr(args, attr, list(values))


def apply_profile_defaults(args):
    """Fill optional target, SSH, Mac host, and acceptance defaults from --profile."""
    profile_path = getattr(args, 'profile', None)
    if not profile_path:
        return None
    profile = read(external(profile_path))
    if not isinstance(profile, dict) or profile.get('schema') != 'agentbridge.environment.v1':
        raise ValueError('Invalid environment profile')
    if getattr(args, 'host', None) is None:
        args.host = profile.get('host') or '10.10.50.213'
    if getattr(args, 'remote_root', None) is None:
        args.remote_root = profile.get('root') or '/home/guomao/agentbridge'
    if 'user' in profile:
        _resolve_profile_pair(args, profile, {'user': 'user'}, 'Explicit user differs from reviewed environment profile')
    elif getattr(args, 'user', None) is None:
        args.user = 'root'
    for key, mapping, message in (
        ('ssh', {'identity': 'identity', 'knownHosts': 'known_hosts'},
         'Explicit SSH input differs from reviewed environment profile'),
        ('github', {'identity': 'github_identity', 'knownHosts': 'github_known_hosts'},
         'Explicit GitHub SSH input differs from reviewed environment profile'),
        ('macHost', {'profile': 'host_profile', 'authorization': 'authorization'},
         'Explicit Mac host input differs from reviewed environment profile'),
    ):
        if key in profile:
            section = profile[key]
            if not isinstance(section, dict):
                raise ValueError(f'Invalid environment profile section: {key}')
            _resolve_profile_pair(args, section, mapping, message)
    if 'acceptance' in profile:
        acceptance_cfg = profile['acceptance']
        if not isinstance(acceptance_cfg, dict):
            raise ValueError('Invalid environment profile section: acceptance')
        _resolve_profile_list(args, acceptance_cfg, 'identityLabels', 'identity_label',
                              'Explicit identity labels differ from reviewed environment profile')
        _resolve_profile_list(args, acceptance_cfg, 'expectEndpoints', 'expect_endpoint',
                              'Explicit expected endpoints differ from reviewed environment profile')
    if not getattr(args, 'identity', None) or not getattr(args, 'known_hosts', None):
        raise ValueError('SSH identity and known-hosts required via CLI or environment profile')
    return profile


class ReleaseTarget:
    def __init__(self, args):
        apply_profile_defaults(args)
        self.args = args
        if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]*', args.host)
                or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9._-]*', args.user)
                or not re.fullmatch(r'/home/[A-Za-z0-9._/-]+', args.remote_root)
                or '..' in args.remote_root):
            raise ValueError('Invalid explicit deployment target')
        self.target = args.user + '@' + args.host
        self.ssh_options = ['-F', '/dev/null', '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes',
                            '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=15',
                            '-o', 'UserKnownHostsFile=' + str(external(args.known_hosts)),
                            '-i', str(private_file(args.identity))]
        if not external(args.known_hosts).is_file():
            raise ValueError('Known-hosts file required')

    def ssh(self, command, *, input=None, timeout=900):
        return run(['ssh', *self.ssh_options, '-T', self.target, command], input=input, timeout=timeout)

    def current_release(self):
        path = shlex.quote(self.args.remote_root + '/config/release.env')
        return self.ssh("sed -n 's/^AGENTBRIDGE_RELEASE_ID=//p' " + path)


def checked_origin():
    remote = git('remote', 'get-url', '--push', '--all', 'origin')
    if remote not in ORIGINS or git('remote', 'get-url', '--all', 'origin') not in ORIGINS:
        raise ValueError('Release remote mismatch')
    return remote


def check_predecessor(args):
    """Check the proposed policy in a developer's worktree, before freezing a candidate."""
    target = ReleaseTarget(args)
    environment_profile(args.profile, args.host, args.remote_root)
    checked_origin()
    current = target.current_release()
    if not re.fullmatch(r'[0-9a-f]{12}', current):
        raise ValueError('Verify the deployment target and its single 12-character release ID')
    result = {'currentRelease': current, 'productionActions': False, 'blockers': []}
    ancestor_verified = False
    try:
        commit = git('rev-parse', '--disambiguate=' + current)
        if not re.fullmatch(current + r'[0-9a-f]{28}', commit) or git('cat-file', '-t', commit) != 'commit':
            raise RuntimeError('Unresolved release ID')
        result['predecessorCommit'] = commit
        git('merge-base', '--is-ancestor', commit, 'HEAD')
        ancestor_verified = True
    except RuntimeError:
        result['blockers'].append('Check that local Git history contains the deployed commit and HEAD descends from it')
    try:
        policy = read(ROOT / 'deploy/release-policy.json')
    except (OSError, ValueError):
        result['blockers'].append('Provide valid JSON in the working tree at deploy/release-policy.json')
    else:
        try:
            if (isinstance(policy, dict) and policy.get('dataCompatibility') == 'no-migration'
                    and policy.get('compatibleFrom') == 'ancestor' and not ancestor_verified):
                if policy.get('schemaVersion') != 'agentbridge.release-policy.v1':
                    raise ValueError('Review the schemaVersion in deploy/release-policy.json')
            else:
                check_policy(current, policy, ancestor_verified=ancestor_verified)
            if not isinstance(policy.get('reason'), str) or not policy['reason'].strip():
                raise ValueError('Describe the reviewed data compatibility in deploy/release-policy.json')
        except ValueError as error:
            result['blockers'].append(str(error))
    result['status'] = 'blocked' if result['blockers'] else 'predecessor_checked'
    return result


class Publisher(ReleaseTarget):
    def __init__(self, args):
        super().__init__(args)
        self._profile_sha = sha(external(args.profile).read_bytes())
        self.units = environment(args.profile, args.host, args.remote_root)
        self.nanobot = nanobot_release.profile_for(self)
        self.pi = pi_release.profile_for(self)
        self.policy = read(ROOT / 'deploy/release-policy.json')
        self.commit = git('rev-parse', 'HEAD')
        if not re.fullmatch(r'[0-9a-f]{40}', self.commit):
            raise ValueError('Invalid candidate commit')
        self.release = self.commit[:12]

    def plan(self, *, offline=False, preparing=False):
        branch = git('rev-parse', '--abbrev-ref', 'HEAD')
        remote = checked_origin()
        try:
            main = git('rev-parse', 'refs/heads/main')
        except RuntimeError:
            main = None
        clean = not git('status', '--porcelain', '--untracked-files=normal')
        branch_ok = branch == 'main' or (branch == 'HEAD' and main == self.commit)
        current = None if offline else self.current_release()
        preflight = 'not_checked_offline'
        policy_blockers = []
        if not offline:
            try:
                ancestor_verified = None
                if (isinstance(self.policy, dict)
                        and self.policy.get('dataCompatibility') == 'no-migration'
                        and self.policy.get('compatibleFrom') == 'ancestor'
                        and current != self.release
                        and not self.args.resume):
                    if not re.fullmatch(r'[0-9a-f]{12}', current or ''):
                        raise ValueError('Exact current and candidate release IDs required')
                    verify_git_ancestor(current, self.commit)
                    ancestor_verified = True
                preflight = compatibility(current, self.release, self.policy, self.args.resume,
                                          ancestor_verified=ancestor_verified)
            except ValueError as exc:
                if not preparing or not re.fullmatch(r'[0-9a-f]{12}', current):
                    raise
                preflight = 'blocked'
                policy_blockers.append(str(exc))
        pilot = getattr(self, 'nanobot', None)
        pilot_plan = nanobot_release.observability(self, pilot, offline=offline) if pilot else None
        pi = getattr(self, 'pi', None)
        pi_plan = pi_release.observability(self, pi, offline=offline, defer_qualification=preparing) if pi else None
        reverting = getattr(self.args, 'rollback_nanobot', False) or getattr(self.args, 'rollback_pi', False)
        versions = {}
        for name, spec in (('nanobot', pilot), ('pi', pi)):
            if spec and not reverting:
                package = git('show', f'{self.commit}:integrations/{name}-agentbridge/pyproject.toml')
                versions[name] = {'candidate': tomllib.loads(package)['project']['version'],
                                  'reviewed': spec['adapterVersion']}
        maintenance = self.gateway_maintenance(offline=offline)
        scope = None if reverting else host_scope.plan(
            ROOT, current, self.commit, getattr(self, 'policy', {}), pilot, pi)
        return {'status': 'planned', 'commit': self.commit, 'branch': branch, 'remoteUrl': remote,
                'hostScope': scope,
                'gatewayMaintenance': maintenance,
                'nanoBotPilot': pilot_plan,
                'piPilot': pi_plan,
                'trackedFilesClean': clean, 'releaseBranchAllowed': branch_ok, 'hostVersions': versions,
                'releasePreflight': preflight, 'currentRelease': current,
                'unitHashes': {n: sha(v) for n, v in self.units.items()},
                'mcpAppRequired': mcp_app_changed(current, self.commit),
                'resumeCompletion': self.args.resume, 'productionActions': False,
                'validation': 'reuse_receipt' if self.args.reuse_validation or self.args.resume else 'reuse_if_valid_else_full',
                'requiredAcceptance': ['governance', 'TLS/readiness', 'release-smoke', 'backup',
                    'gateway-runtime', 'conditional-restart', 'pending-warmup', 'identity-isolation'],
                'blockers': policy_blockers + ([] if branch_ok else ['candidate must be integrated into main']) +
                            ([] if clean else ['prepare the release in a clean checkout']) +
                            [name + ' candidate and reviewed adapter versions differ' for name, v in versions.items()
                             if v['candidate'] != v['reviewed']] +
                            (['NanoBot runtime level is not approved for this candidate'] if not reverting and pilot_plan and not pilot_plan['compatibility']['approved'] else []) +
                            ([PI_QUALIFICATION_BLOCKER] if not reverting and pi_plan and not pi_plan['compatibility']['approved'] else []) +
                            (['remote predecessor unverified'] if offline else [])}

    def check_identity_inputs(self):
        labels = self.args.identity_label
        if labels and (len(labels) < 2 or len(set(x.lower() for x in labels)) != len(labels)
                       or not self.args.expect_endpoint):
            raise ValueError('Isolation requires distinct identities and expected endpoints')
        if any(not re.fullmatch(r'[A-Za-z0-9_.@-]+=[A-Za-z0-9_.-]+', e) for e in self.args.expect_endpoint):
            raise ValueError('Invalid endpoint expectation')

    def prepare(self, plan=None):
        """Prepare one local artifact while checking the current deployment read-only."""
        import lifecycle
        from acceptance import identity_sessions

        if plan is None:
            plan = self.plan(preparing=True)
        # Final Pi observations depend on the wheel produced here.
        blocking = [item for item in plan['blockers'] if item != PI_QUALIFICATION_BLOCKER]
        if blocking:
            return {**plan, 'status': 'blocked', 'blockers': blocking}
        self.check_identity_inputs()
        labels = self.args.identity_label
        if labels and not self.args.host_profile:
            raise ValueError('Identity preflight requires the reviewed host profile')
        host = lifecycle.settings(self.args.host_profile) if labels else None
        with ThreadPoolExecutor(max_workers=1) as pool:
            sessions = pool.submit(identity_sessions, host, labels) if labels else None
            artifact, mode = candidate_artifact(require_receipt=self.args.reuse_validation, mcp_app=plan['mcpAppRequired'])
            if sessions:
                sessions.result()
        if git('rev-parse', 'HEAD') != self.commit or git('status', '--porcelain', '--untracked-files=all'):
            raise ValueError('Candidate changed during release preparation')
        if self.pi:
            # Check the pinned observations once, against the verified wheel.
            try:
                review = pi_release.release_qualification(self, self.pi, artifact)
                plan['piPilot']['compatibility'] = review
                approved = review['approved']
            except (ValueError, OSError, KeyError, TypeError, RuntimeError):
                approved = False
                review = None
            plan['blockers'] = [b for b in plan['blockers'] if b != PI_QUALIFICATION_BLOCKER]
            if not approved:
                plan['piPilot']['compatibility']['approved'] = False
                plan['blockers'].append(PI_QUALIFICATION_BLOCKER)
                plan['nextActions'] = pi_release.qualification_next_steps(self, self.pi, artifact, review=review)
        if plan.get('hostScope'):
            if not self.args.host_profile:
                raise ValueError('Scoped Workspace verification requires the reviewed Mac host profile')
            host_qualification.review(self, plan, artifact, host or lifecycle.settings(self.args.host_profile))
        return {**plan, 'status': 'blocked' if plan['blockers'] else 'prepared', 'validation': mode,
                'artifact': artifact, 'checkout': str(ROOT), 'python': sys.executable,
                'identitySessionsChecked': len(labels)}

    def gateway_maintenance(self, *, offline=False):
        path = getattr(self.args, 'gateway_maintenance_receipt', None)
        if not path:
            return None
        if (self.args.resume or getattr(self.args, 'rollback_nanobot', False)
                or getattr(self.args, 'rollback_pi', False) or getattr(self.args, 'restore_pi_from', None)):
            raise ValueError('Gateway maintenance start cannot be combined with resume or host rollback')
        if not self.args.host_profile or not self.args.authorization:
            raise ValueError('Gateway maintenance requires the original host profile and authorization')
        import gateway_maintenance
        import lifecycle
        receipt = gateway_maintenance.check(lifecycle.settings(self.args.host_profile),
            self.args.authorization, self.commit, path, runtime=not offline)
        return {'phase': receipt['phase'], 'candidate': receipt['candidate'],
                'runtimeChecked': not offline, 'explicitEnableAuthorized': True,
                'receiptSha256': sha(private_file(path).read_bytes())}

    def deploy(self, artifact):
        if self.args.resume:
            saved = self.args.remote_root + '/releases/' + self.release
            self.ssh(shlex.join([saved + '/venv/bin/python', '-I', saved + '/release.py',
                                '--complete', saved + '/transaction.json']))
            return
        wheel = Path(artifact['wheel'])
        if not re.fullmatch(r'[A-Za-z0-9_.+-]+\.whl', wheel.name):
            raise ValueError('Unsafe wheel filename')
        remote_wheel = '/tmp/' + self.release + '-' + uuid.uuid4().hex + '-' + wheel.name
        encode = lambda b: base64.b64encode(b).decode('ascii')
        receipt = Path(artifact['receiptPath']).read_bytes()
        if sha(receipt) != artifact['receiptSha256']:
            raise ValueError('Prepared validation receipt changed')
        wire_policy = self.policy
        if (isinstance(self.policy, dict)
                and self.policy.get('dataCompatibility') == 'no-migration'
                and self.policy.get('compatibleFrom') == 'ancestor'):
            live = getattr(self, '_verified_predecessor', None)
            if not isinstance(live, str) or not re.fullmatch(r'[0-9a-f]{12}', live):
                raise ValueError('Exact verified live predecessor required to resolve ancestor policy')
            verify_git_ancestor(live, self.commit)
            wire_policy = {**self.policy, 'compatibleFrom': [live], 'resolvedFrom': 'ancestor'}
        transaction = {'root': self.args.remote_root, 'releaseId': self.release,
            'service': 'agentbridge', 'host': self.args.host, 'wheel': remote_wheel,
            'wheelName': wheel.name, 'sha256': artifact['sha256'], 'policy': wire_policy,
            'artifact': encode(Path(artifact['manifest']).read_bytes()),
            'validation': encode(receipt),
            'units': {n: encode(b) for n, b in self.units.items()}}
        if getattr(self, 'host_admission_plan', None) is not None:
            transaction['hostAdmissionPlan'] = self.host_admission_plan
        if getattr(self, 'host_workspace', None) is not None:
            transaction['hostWorkspace'] = self.host_workspace
        # No package/system dependency installation bypass. Original transaction handles rollback.
        script = '\n'.join([
            'set -euo pipefail', 'umask 077',
            'wheel=' + shlex.quote(remote_wheel),
            'tmp=$(mktemp -d /tmp/agentbridge-native.XXXXXX)',
            "trap 'rm -f -- \"$wheel\"; rm -rf -- \"$tmp\"' EXIT",
            'for cmd in Xvfb x11vnc websockify xauth; do command -v "$cmd" >/dev/null; done',
            'test -d /usr/share/novnc',
            "printf '%s' " + shlex.quote(encode((ROOT / 'scripts/agentbridge_release.py').read_bytes())) + ' | base64 --decode > "$tmp/release.py"',
            "printf '%s' " + shlex.quote(encode(json.dumps(transaction).encode())) + ' | base64 --decode > "$tmp/config.json"',
            # Staged transport files stay private; installed code must be readable
            # by the fixed service identity, as in the original release runner.
            'umask 0022',
            shlex.quote(self.args.remote_root + '/venv/bin/python') + ' -I "$tmp/release.py" "$tmp/config.json"',
        ])
        run(['scp', *self.ssh_options, wheel, self.target + ':' + remote_wheel])
        self.ssh('bash -s', input=script, timeout=1800)

    def execute(self):
        from acceptance import acceptance, identity_sessions, warmup
        import lifecycle
        if self.args.offline:
            raise ValueError('Offline is plan-only')
        plan = self.plan()
        prepare_missing = (plan['blockers'] == [PI_QUALIFICATION_BLOCKER] and not self.args.resume
                           and not getattr(self.args, 'rollback_pi', False)
                           and not getattr(self.args, 'rollback_nanobot', False))
        if plan['blockers'] and not prepare_missing:
            raise ValueError('; '.join(plan['blockers']))
        git_env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0'}
        if plan['remoteUrl'].startswith('git@'):
            if not self.args.github_identity or not self.args.github_known_hosts:
                raise ValueError('GitHub SSH push requires explicit identity and pinned known-hosts')
            identity = private_file(self.args.github_identity)
            known = external(self.args.github_known_hosts)
            if not re.search(r'(?m)^github\.com ssh-ed25519 ', known.read_text()):
                raise ValueError('Pinned GitHub ED25519 host key required')
            git_env['GIT_SSH_COMMAND'] = shlex.join(['ssh', '-F', '/dev/null', '-i', str(identity),
                '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=yes',
                '-o', 'UserKnownHostsFile=' + str(known), '-o', 'ConnectTimeout=15'])
        host = lifecycle.settings(self.args.host_profile)
        lifecycle.authorize(host, self.args.authorization)
        self.check_identity_inputs()
        if getattr(self.args, 'rollback_pi', False):
            import pi_local
            if not self.pi or self.args.resume or getattr(self.args, 'rollback_nanobot', False):
                raise ValueError('Pi rollback requires its reviewed, distinct host transaction')
            candidate_artifact(require_receipt=True)
            if self.plan()['blockers'] or pi_release.profile_for(self) != self.pi:
                raise ValueError('Pi rollback inputs changed during validation')
            return pi_local.restore(self, self.pi, host, remote=pi_release.remote)
        if getattr(self.args,"rollback_nanobot",False):
            if not self.nanobot or self.args.resume:
                raise ValueError("Pilot rollback requires its reviewed configuration and cannot be resumed as a deployment")
            candidate_artifact(require_receipt=True)
            if self.plan()["blockers"] or nanobot_release.profile_for(self) != self.nanobot:
                raise ValueError("Pilot rollback inputs changed during validation")
            with nanobot_release.pilot_lock(self.nanobot):
                return nanobot_release.restore(self,self.nanobot,host)
        before = lifecycle.fingerprint(host)
        maintenance = self.gateway_maintenance()
        if prepare_missing:
            prepared = self.prepare(plan)
            if prepared['status'] != 'prepared':
                return prepared
            artifact, validation_mode = prepared['artifact'], prepared['validation']
        else:
            if self.args.identity_label and not self.args.resume:
                identity_sessions(host, self.args.identity_label)
            artifact, validation_mode = candidate_artifact(require_receipt=self.args.reuse_validation or self.args.resume,
                                                          mcp_app=plan['mcpAppRequired'])
        # Recheck before the first remote mutation, after potentially long validation.
        reused = validation_mode == 'reused'
        checked_plan = plan if reused else self.plan()
        if (git('rev-parse', 'HEAD') != self.commit or checked_plan['blockers']
                or checked_plan['currentRelease'] != plan['currentRelease']):
            raise ValueError('Candidate changed during validation')
        profile_unchanged = (
            reused
            and getattr(self, '_profile_sha', None) is not None
            and sha(external(self.args.profile).read_bytes()) == self._profile_sha
        )
        if not profile_unchanged and environment(self.args.profile, self.args.host, self.args.remote_root) != self.units:
            raise ValueError('Environment changed during validation')
        reviewed_host = lifecycle.settings(self.args.host_profile)
        lifecycle.authorize(reviewed_host, self.args.authorization)
        if (reviewed_host.get('profileSha256') != host.get('profileSha256')
                or lifecycle.fingerprint(reviewed_host) != before):
            raise ValueError('Host configuration changed during validation')
        if self.gateway_maintenance() != maintenance:
            raise ValueError('Gateway maintenance evidence changed during validation')
        if checked_plan.get('hostScope'):
            # Re-read private captures even on --reuse-validation. No route staging,
            # channel activation or deployment may precede this review.
            if sha(external(self.args.profile).read_bytes()) != self._profile_sha:
                raise ValueError('Environment profile changed during validation')
            self.host_workspace = host_qualification.review(self, checked_plan, artifact, reviewed_host)
            if checked_plan['blockers']:
                return {**checked_plan, 'status': 'blocked', 'artifact': artifact, 'validation': validation_mode,
                        'checkout': str(ROOT), 'python': sys.executable}
            # Managed current links switch after deployment. A fixed archive must
            # match now, before staging either pilot or replacing Central.
            if 'openclaw' in checked_plan['hostScope']['enabled'] and not reviewed_host.get('pluginRuntimeDir'):
                import openclaw_plugin
                openclaw_plugin.verify_fixed_archive(read(reviewed_host['configPath']))
        pilot = getattr(self, 'nanobot', None)
        pi = getattr(self, 'pi', None)
        import publish_progress
        hosts = {name: spec for name, spec in (('nanobot', pilot), ('pi', pi)) if spec}
        self.host_admission_plan = None
        already_current = checked_plan['currentRelease'] == self.commit[:12]
        if already_current:
            self.host_admission_plan = publish_progress.saved(self, artifact)
            if self.host_admission_plan is not None:
                if not self.args.resume:
                    raise ValueError('Use --resume to continue the original central host admission plan')
                publish_progress.verify_plan(self, self.host_admission_plan, host, before, artifact, hosts)
        if pi:
            if (not profile_unchanged and pi_release.profile_for(self) != pi) or not pi_release.release_qualification(self, pi, artifact)['approved']:
                raise ValueError('Pi pilot inputs or reviewed qualification changed during validation')
            self._pi_qualification_verified = (self.commit, artifact.get('sha256'))
            pi_release.verify_conformance(self, pi, artifact)
            if not self.args.resume:
                nanobot_release.verify_bot(pi)
                cached_pi_remote = (checked_plan.get('piPilot') or {}).get('remote')
                state = cached_pi_remote if isinstance(cached_pi_remote, dict) else pi_release.remote(self, pi, 'observe')
                if state['portOccupied'] and not state['routeInstalled']:
                    raise ValueError('Pi listener is occupied outside the reviewed route')
        if pilot:
            if not profile_unchanged and nanobot_release.profile_for(self) != pilot:
                raise ValueError('NanoBot pilot configuration changed during validation')
            if not self.args.resume:
                nanobot_release.verify_bot(pilot)
                cached_nano_remote = (checked_plan.get('nanoBotPilot') or {}).get('remote')
                remote_state = cached_nano_remote if isinstance(cached_nano_remote, dict) else nanobot_release.remote(self, pilot, 'observe')
                if remote_state['portOccupied'] and not remote_state['routeInstalled']:
                    raise ValueError('Remote pilot listener has no matching reviewed route')
                # The new central unit reads this file on startup. It contains references only.
                nanobot_release.remote(self,pilot,'stage',
                                       serviceSecret=private_file(pilot['serviceTokenFile']).read_text())
        if pi and not self.args.resume:
            pi_release.remote(self, pi, 'stage', serviceSecret=private_file(pi['serviceTokenFile']).read_text())
        # A reviewed Gateway maintenance stop has its own activation receipt and recovery path.
        if hosts and not already_current and not maintenance:
            self.host_admission_plan = publish_progress.prepare(self, host, before, artifact,
                                                                 checked_plan['currentRelease'], hosts)
        self._verified_predecessor = checked_plan['currentRelease']
        staged_plugin = None
        switched_plugin = None
        if host.get('pluginRuntimeDir') and not maintenance and not self.args.resume:
            import openclaw_plugin
            if openclaw_plugin.needs_update(host['pluginRuntimeDir']):
                staged_plugin = openclaw_plugin.stage_archive(self.commit, host['pluginRuntimeDir'])
        self.deploy(artifact)
        if self.host_admission_plan is not None and publish_progress.saved(self, artifact) != self.host_admission_plan:
            raise ValueError('Central transaction differs from the original host admission plan')
        if staged_plugin:
            import openclaw_plugin
            switched_plugin = openclaw_plugin.switch_current(
                host['pluginRuntimeDir'], Path(staged_plugin['path']), commit=self.commit)
        if lifecycle.fingerprint(host) != before:
            raise ValueError('Host inputs changed during deployment')
        root = Path(host['runtimeDir'])
        baseline = read(root / 'gateway-baseline.json') if (root / 'gateway-baseline.json').exists() else None
        try:
            observed = lifecycle.observe(host)
        except (RuntimeError, ValueError, OSError):
            observed = None
        restart = lifecycle.decision(before, baseline, observed)
        if maintenance:
            if self.gateway_maintenance() != maintenance:
                raise ValueError('Gateway maintenance evidence changed during deployment')
            import gateway_maintenance
            gateway_maintenance.start(host, self.args.authorization, self.commit,
                                      self.args.gateway_maintenance_receipt)
        elif switched_plugin or restart['required']:
            if self.args.resume:
                raise ValueError('Resume requires verified unchanged Gateway; restart forbidden')
            lifecycle.manage(host, 'restart', 'gateway', self.args.authorization)
        warmup(host)
        result = acceptance(self, host, self.args.identity_label, self.args.expect_endpoint)
        if pilot:
            result['nanoBotPilot'] = nanobot_release.admission(self,pilot,host,artifact)
        if pi:
            import pi_local
            result['piPilot'] = pi_local.admission(self, pi, host, artifact, remote=pi_release.remote)
        # Push is the last step; no push on any failed acceptance or changed candidate.
        if artifact.get('receiptPath') and sha(Path(artifact['receiptPath']).read_bytes()) != artifact['receiptSha256']:
            raise ValueError('Prepared validation receipt changed during acceptance')
        if artifact.get('wheel') and sha(Path(artifact['wheel']).read_bytes()) != artifact['sha256']:
            raise ValueError('Candidate wheel changed during acceptance')
        if git('rev-parse', 'HEAD') != self.commit:
            raise ValueError('Candidate changed during acceptance')
        if self.host_admission_plan is not None and publish_progress.saved(self, artifact) != self.host_admission_plan:
            raise ValueError('Central release changed during host acceptance')
        run(['git', 'push', '--porcelain', 'origin', 'HEAD:refs/heads/main'], env=git_env)
        if run(['git', 'ls-remote', '--exit-code', 'origin', 'refs/heads/main'], env=git_env).split()[0] != self.commit:
            raise ValueError('GitHub verification mismatch')
        if switched_plugin:
            import openclaw_plugin
            openclaw_plugin.prune_old_releases(
                host['pluginRuntimeDir'],
                keep=5,
                protect=(switched_plugin['release'], switched_plugin.get('previous')),
            )
        if pi:
            from pi_qualification_inputs import record_baseline
            try:
                result['piPilot']['qualificationBaseline'] = record_baseline(self, pi, host, artifact)
            except (OSError, ValueError, KeyError, RuntimeError):
                # Publishing already succeeded. A missing baseline requires fresh observations next time.
                result['piPilot']['qualificationBaseline'] = 'unavailable'
        payload = {'status': 'succeeded', 'commit': self.commit, 'acceptance': result, 'validation': validation_mode, 'pushed': True}
        if checked_plan.get('hostScope'):
            payload.update(hostScope=checked_plan['hostScope'], hostObservations=checked_plan['hostObservations'])
        if switched_plugin:
            payload['openclawPlugin'] = switched_plugin
        return payload
