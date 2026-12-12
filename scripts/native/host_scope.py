"""Select Workspace checks by the files actually shipped to each native host."""
from __future__ import annotations

import re
import subprocess

from pi_same_release import git

ALL = frozenset({'openclaw', 'nanobot', 'pi'})
ADAPTERS = frozenset({'nanobot', 'pi'})
_PI_CONFORMANCE_TEST_FILES = frozenset({
    b'tests/test_pi_private_telegram.py',
    b'tests/test_pi_central.py',
    b'tests/test_pi_journal_conformance.py',
    b'tests/test_pi_workspace_result_views.py',
    b'tests/test_pi_resume_observation.py',
})
_NON_RUNTIME = frozenset({
    b'README.md', b'AGENTS.md', b'deploy/release-policy.json',
    b'scripts/ci_validation.py', b'scripts/ci_validation_plan.py', b'scripts/validation_plan.py',
    b'scripts/agentbridge_artifact.py', b'scripts/agentbridge_release.py',
    b'scripts/check_public_content.py', b'scripts/current_facts.py',
})


def consumers(name):
    if (name in _NON_RUNTIME or (name.startswith(b'docs/') and name.endswith(b'.md'))
            or name.startswith((b'.github/', b'agentbridge/admin/static/', b'integrations/mcp-app/',
                                b'scripts/native/', b'integrations/openclaw-agentbridge/test/'))):
        return ()
    if name.startswith(b'integrations/openclaw-agentbridge/'):
        return ('openclaw',)
    if (name.startswith((b'integrations/pi-agentbridge/', b'tests/support/pi_'))
            or name in _PI_CONFORMANCE_TEST_FILES or name == b'scripts/run_pi_conformance.py'):
        return ('pi',)
    # pi_local.archive packages the NanoBot Python package and the reference
    # coordinator alongside Pi. The NanoBot distribution metadata is separate.
    if name == b'integrations/nanobot-agentbridge/pyproject.toml' or name == b'scripts/run_nanobot_conformance.py':
        return ('nanobot',)
    if name.startswith((b'integrations/nanobot-agentbridge/', b'integrations/reference-host/')):
        return ADAPTERS
    if name.startswith(b'tests/'):
        return ()
    return ALL


def affected(root, original, candidate):
    if not all(re.fullmatch('[0-9a-f]{40}', value or '') for value in (original, candidate)):
        raise ValueError('Host qualification requires exact commit identities')
    git(root, 'merge-base', '--is-ancestor', original, candidate)
    names = git(root, 'diff', '--no-ext-diff', '--no-renames', '--ignore-submodules=none',
                '--name-only', '-z', original, candidate, '--').split(b'\0')
    return {host for name in names if name for host in consumers(name)}


def plan(root, current, candidate, policy, nanobot, pi):
    enabled = {'openclaw'}
    if nanobot:
        enabled.add('nanobot')
    if pi:
        enabled.add('pi')
    base = None
    try:
        if not re.fullmatch('[0-9a-f]{12}', current or ''):
            raise ValueError('Unverified release')
        original = git(root, 'rev-parse', '--disambiguate=' + current).decode().strip()
        if not original.startswith(current):
            raise ValueError('Unknown predecessor')
        selected = affected(root, original, candidate)
        base, reason = original, 'git_diff'
    except (OSError, ValueError, subprocess.SubprocessError):
        selected, reason = set(enabled), 'unverified_diff'
    if current is not None and current != candidate[:12]:
        if not isinstance(policy, dict) or policy.get('dataCompatibility') != 'no-migration':
            selected, reason = set(enabled), 'data_transition'
        for host, spec in (('nanobot', nanobot), ('pi', pi)):
            if spec and 'routeTransition' in spec:
                selected.add(host)
    return {'baseCommit': base, 'reason': reason, 'enabled': sorted(enabled),
            'affected': sorted(enabled & selected)}
