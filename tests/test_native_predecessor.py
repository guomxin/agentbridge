"""Check draft release policy through the CLI without a candidate build or any live access."""
import json
from pathlib import Path
import sys

import pytest

pytest.importorskip('fcntl', reason='Native release tooling uses POSIX lifecycle leases')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts/native'))
import cli
import common
import publish


@pytest.fixture
def draft(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    repo.mkdir()

    def git(*args):
        return common.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                           '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false', *args], cwd=repo)

    git('init', '-b', 'development')
    git('remote', 'add', 'origin', 'https://github.com/guomxin/agentbridge.git')
    path = repo / 'deploy/release-policy.json'
    path.parent.mkdir()
    policy = {'schemaVersion': 'agentbridge.release-policy.v1', 'dataCompatibility': 'no-migration',
              'compatibleFrom': ['0' * 12], 'reason': 'No data format changes.'}
    path.write_text(json.dumps(policy))
    git('add', 'deploy/release-policy.json')
    git('commit', '-m', 'baseline')
    head = git('rev-parse', 'HEAD')
    profile = tmp_path / 'environment.json'
    profile.write_text(json.dumps({'schema': 'agentbridge.environment.v1', 'host': 'fixture.invalid',
                                   'root': '/home/test', 'piPilot': {'path': '/unavailable'}}))
    identity = tmp_path / 'identity'
    identity.touch(mode=0o600)
    known = tmp_path / 'known'
    known.touch()
    report = tmp_path / 'report.json'
    monkeypatch.setattr(publish, 'ROOT', repo)
    monkeypatch.setattr(publish, 'git', git)
    monkeypatch.setattr(publish, 'Publisher', lambda *_: pytest.fail('unexpected host or artifact preparation'))
    argv = ['native', '--report', str(report), 'publish', '--check-predecessor', '--host', 'fixture.invalid',
            '--remote-root', '/home/test', '--profile', str(profile), '--identity', str(identity),
            '--known-hosts', str(known)]

    def check(live, *extra):
        def ssh(target, command):
            assert target.target == 'root@fixture.invalid'
            assert command == "sed -n 's/^AGENTBRIDGE_RELEASE_ID=//p' /home/test/config/release.env"
            return live

        monkeypatch.setattr(publish.ReleaseTarget, 'ssh', ssh)
        monkeypatch.setattr(sys, 'argv', [*argv, *extra])
        code = cli.main()
        result = json.loads(report.read_text())
        assert result['exitCode'] == code
        return result

    return head, path, policy, git, check


def test_worktree_policy_applies_to_the_next_release_even_when_head_is_live(draft):
    head, path, policy, git, check = draft
    current = head[:12]
    result = check(current)
    assert result['status'] == 'blocked' and result['currentRelease'] == current
    assert result['predecessorCommit'] == head and current in result['blockers'][0]
    assert json.loads(path.read_text()) == policy
    policy['compatibleFrom'] = [current]
    path.write_text(json.dumps(policy))
    before = git('status', '--porcelain')
    result = check(current)
    assert result['status'] == 'predecessor_checked' and result['blockers'] == []
    assert result['productionActions'] is False
    assert git('rev-parse', 'HEAD') == head and git('status', '--porcelain') == before


def test_unknown_and_nonancestor_live_commits_block_a_worktree(draft):
    head, path, policy, git, check = draft
    git('switch', '-c', 'other')
    git('commit', '--allow-empty', '-m', 'different release')
    other = git('rev-parse', 'HEAD')
    git('switch', 'development')
    for current in ('f' * 12, other[:12]):
        policy['compatibleFrom'] = [current]
        path.write_text(json.dumps(policy))
        result = check(current)
        assert result['status'] == 'blocked'
        assert len(result['blockers']) == 1 and 'local Git history' in result['blockers'][0]
    # A live ancestor also works after local development advances.
    git('commit', '--allow-empty', '-m', 'local work')
    policy['compatibleFrom'] = [head[:12]]
    path.write_text(json.dumps(policy))
    assert check(head[:12])['status'] == 'predecessor_checked'


@pytest.mark.parametrize('change', [
    {'dataCompatibility': 'unknown'},
    {'dataCompatibility': 'reviewed-forward-only', 'reason': ''},
    {'dataCompatibility': 'reviewed-schema-transition', 'schemaTransitions': {'agentbridge.db': {}}},
    {'reason': ''},
])
def test_precommit_requires_a_reviewed_compatibility_declaration(draft, change):
    head, path, policy, _, check = draft
    policy.update(compatibleFrom=[head[:12]])
    policy.update(change)
    path.write_text(json.dumps(policy))
    result = check(head[:12])
    assert result['status'] == 'blocked' and 'deploy/release-policy.json' in result['blockers'][0]


def test_invalid_online_identity_and_incompatible_modes_do_not_pass(draft):
    head, _, _, _, check = draft
    assert check(head[:12] + '\n' + head[:12])['status'] == 'failed'
    for action in ('--offline', '--resume', '--rollback-pi'):
        result = check(head[:12], action)
        assert result['status'] == 'failed' and '--check-predecessor' in result['reason']


def test_ancestor_policy_accepts_live_ancestors_only_for_no_migration(draft):
    head, path, policy, git, check = draft
    policy['compatibleFrom'] = 'ancestor'
    path.write_text(json.dumps(policy))
    assert check(head[:12])['status'] == 'predecessor_checked'
    git('commit', '--allow-empty', '-m', 'advance')
    assert check(head[:12])['status'] == 'predecessor_checked'
    git('switch', '-c', 'other', head)
    git('commit', '--allow-empty', '-m', 'diverged')
    other = git('rev-parse', 'HEAD')
    git('switch', 'development')
    for bad_live in ('f' * 12, other[:12]):
        blocked = check(bad_live)
        assert blocked['status'] == 'blocked'
        assert len(blocked['blockers']) == 1 and 'local Git history' in blocked['blockers'][0]
    for mode, extra in (('reviewed-forward-only', {}),
                        ('reviewed-schema-transition', {'schemaTransitions': {'agentbridge.db': {'beforeSha256': '0' * 64, 'afterSha256': '1' * 64}}})):
        path.write_text(json.dumps({**policy, 'dataCompatibility': mode, **extra}))
        rejected = check(head[:12])
        assert rejected['status'] == 'blocked' and 'deploy/release-policy.json' in rejected['blockers'][0]
