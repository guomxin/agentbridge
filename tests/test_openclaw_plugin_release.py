"""Tests for managed OpenClaw plugin current symlink releases."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

NATIVE = Path(__file__).resolve().parents[1] / 'scripts/native'
sys.path.insert(0, str(NATIVE))
import acceptance
import common
import lifecycle
import openclaw_plugin
import publish


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()


def _write_plugin(repo: Path, version: str, lib_body: str = 'export const ok = true;\n') -> str:
    pkg = repo / 'integrations/openclaw-agentbridge'
    (pkg / 'lib').mkdir(parents=True, exist_ok=True)
    (pkg / 'test').mkdir(parents=True, exist_ok=True)
    (pkg / 'index.js').write_text(f"export const version = '{version}';\n")
    (pkg / 'package.json').write_text(json.dumps({'name': 'agentbridge-interactions', 'version': version}))
    (pkg / 'openclaw.plugin.json').write_text('{"id":"agentbridge-interactions"}\n')
    (pkg / 'README.md').write_text('# plugin\n')
    (pkg / 'lib/helper.js').write_text(lib_body)
    (pkg / 'test/plugin.test.js').write_text('// excluded from runtime digest and staged archive\n')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-qm', f'plugin {version}')
    return _git(repo, 'rev-parse', 'HEAD')


@pytest.fixture
def plugin_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / 'repo'
    repo.mkdir()
    _git(repo, 'init', '-q', '-b', 'main')
    _git(repo, 'config', 'user.name', 'fixture')
    _git(repo, 'config', 'user.email', 'fixture@example.test')
    commit = _write_plugin(repo, '0.4.142')
    return repo, commit


def test_fixed_archive_requires_one_matching_runtime_even_for_same_version(tmp_path, plugin_repo, monkeypatch):
    repo, commit = plugin_repo
    monkeypatch.setattr(openclaw_plugin, 'ROOT', repo)
    archive = openclaw_plugin.stage_archive(commit, tmp_path / 'archives')['path']
    other = tmp_path / 'other'
    other.mkdir()
    (other / 'openclaw.plugin.json').write_text('{"id":"other"}')
    paths = [str(other)]
    config = {'plugins': {'load': {'paths': paths}}}
    with pytest.raises(ValueError, match='Fixed OpenClaw'):
        openclaw_plugin.verify_fixed_archive(config)
    paths.append(archive)
    openclaw_plugin.verify_fixed_archive(config)
    paths.append(archive)
    with pytest.raises(ValueError, match='Fixed OpenClaw'):
        openclaw_plugin.verify_fixed_archive(config)
    paths.pop()
    (repo / openclaw_plugin.PACKAGE_DIR / 'lib/helper.js').write_text('changed')
    with pytest.raises(ValueError, match='Fixed OpenClaw'):
        openclaw_plugin.verify_fixed_archive(config)


def test_stage_switch_needs_update_and_prune(tmp_path: Path, plugin_repo: tuple[Path, str]):
    repo, commit1 = plugin_repo
    plugin_dir = tmp_path / 'plugin-runtime'
    assert openclaw_plugin.needs_update(plugin_dir, root=repo) is True

    staged1 = openclaw_plugin.stage_archive(commit1, plugin_dir, root=repo)
    assert staged1['release'] == commit1[:12]
    assert not (Path(staged1['path']) / 'test').exists()
    assert (Path(staged1['path']) / 'lib/helper.js').is_file()

    # Modifying test/ only must not alter runtime digest or trigger update.
    switched1 = openclaw_plugin.switch_current(plugin_dir, staged1['path'], commit=commit1)
    assert switched1['release'] == commit1[:12]
    assert switched1['previous'] is None
    assert (plugin_dir / 'current').resolve() == Path(staged1['path']).resolve()
    assert json.loads((plugin_dir / 'plugin-release.json').read_text())['candidate'] == commit1
    assert openclaw_plugin.needs_update(plugin_dir, root=repo) is False

    (repo / 'integrations/openclaw-agentbridge/test/plugin.test.js').write_text('// test change only\n')
    assert openclaw_plugin.needs_update(plugin_dir, root=repo) is False

    # Dirty runtime file change triggers needs_update and fails stage_archive closed until committed.
    (repo / 'integrations/openclaw-agentbridge/lib/helper.js').write_text('export const ok = 2;\n')
    assert openclaw_plugin.needs_update(plugin_dir, root=repo) is True
    with pytest.raises(ValueError, match='differs from candidate workspace'):
        openclaw_plugin.stage_archive(commit1, plugin_dir, root=repo)

    # Stage each committed release as candidate HEAD advances, then prune preserving keep + protected.
    commits = [commit1]
    for idx in range(2, 8):
        _git(repo, 'add', '.')
        commit = _write_plugin(repo, f'0.4.{141 + idx}', f'export const ok = {idx};\n')
        commits.append(commit)
        staged = openclaw_plugin.stage_archive(commit, plugin_dir, root=repo)
        os.utime(Path(staged['path']), (1000 + idx, 1000 + idx))
    os.utime(plugin_dir / 'releases' / commit1[:12], (500, 500))

    latest_commit = commits[-1]
    switched_last = openclaw_plugin.switch_current(
        plugin_dir, plugin_dir / 'releases' / latest_commit[:12], commit=latest_commit
    )
    removed = openclaw_plugin.prune_old_releases(
        plugin_dir, keep=3, protect=(switched_last['release'], commit1[:12])
    )
    remaining = {p.name for p in (plugin_dir / 'releases').iterdir()}
    assert commit1[:12] in remaining
    assert latest_commit[:12] in remaining
    assert len(remaining) == 4
    assert len(removed) == 3


def test_validate_host_config_and_lifecycle_settings(tmp_path: Path, monkeypatch):
    plugin_dir = tmp_path / 'managed-plugin'
    host_cfg = tmp_path / 'openclaw.json'
    env_file = tmp_path / 'openclaw.env'
    ca = tmp_path / 'ca.pem'
    state = tmp_path / 'state'
    rt = tmp_path / 'runtime'
    state.mkdir()
    rt.mkdir()
    ca.write_text('CA')
    env_file.write_text('TOKEN=1\n')
    env_file.chmod(0o600)

    def write_host_cfg(paths):
        host_cfg.write_text(json.dumps({
            'diagnostics': {'stuckSessionWarnMs': 30000, 'stuckSessionAbortMs': 120000},
            'plugins': {
                'load': {'paths': paths},
                'entries': {'agentbridge-interactions': {'hooks': {'allowConversationAccess': True}}},
            },
        }))
        host_cfg.chmod(0o600)

    profile = tmp_path / 'mac-host.json'
    profile.write_text(json.dumps({
        'schema': 'agentbridge.mac-host.v1',
        'node': '/usr/bin/true',
        'openclaw': '/usr/bin/true',
        'stateDir': str(state),
        'configPath': str(host_cfg),
        'envFile': str(env_file),
        'runtimeDir': str(rt),
        'caCertificate': str(ca),
        'pluginRuntimeDir': str(plugin_dir),
        'tunnel': {'host': '10.10.50.213', 'user': 'guomao', 'identityFile': str(env_file), 'knownHostsFile': str(ca)},
    }))
    profile.chmod(0o600)

    monkeypatch.setattr(lifecycle, 'run', lambda *_: 'OpenClaw 2026.7.1')
    write_host_cfg(['/some/other/path'])
    with pytest.raises(ValueError, match='current link'):
        lifecycle.settings(str(profile))

    write_host_cfg([str(plugin_dir / 'current')])
    loaded = lifecycle.settings(str(profile))
    assert loaded['pluginRuntimeDir'] == str(plugin_dir.resolve())


def test_acceptance_runtime_rejects_unmanaged_plugin_source(tmp_path: Path, monkeypatch):
    plugin_dir = tmp_path / 'managed-plugin'
    (plugin_dir / 'releases/abc123456789').mkdir(parents=True)
    host_cfg = tmp_path / 'openclaw.json'
    host_cfg.write_text(json.dumps({'plugins': {'entries': {'agentbridge-interactions': {'hooks': {'allowConversationAccess': True}}}}}))
    rt = tmp_path / 'runtime'
    rt.mkdir()
    (rt / 'gateway.out.log').write_text(
        '2026-12-10T00:00:00Z AgentBridge interaction plugin registered (version=0.4.142, hooks=11)\n'
    )
    host = {
        'configPath': str(host_cfg),
        'runtimeDir': str(rt),
        'pluginRuntimeDir': str(plugin_dir),
    }
    monkeypatch.setattr(lifecycle, 'observe', lambda _: {'pid': 1, 'started': 'Thu Dec 10 00:00:00 2026'})
    monkeypatch.setattr(acceptance, 'read', lambda p: json.loads(Path(p).read_text()) if 'openclaw.json' in str(p) else {'version': '0.4.142'})

    def fake_host_run(_host, args):
        if args[0] == 'gateway':
            return {'rpc': {'ok': True}, 'cli': {'version': '2026.7.1'}, 'gateway': {'version': '2026.7.1'}, 'pluginVersionDrift': {}}
        return {
            'plugin': {'status': 'loaded', 'version': '0.4.142', 'source': source_path},
            'policy': {'allowConversationAccess': True},
            'typedHooks': [{'name': h} for h in acceptance.required_runtime_hooks('0.4.142')],
        }

    monkeypatch.setattr(acceptance, 'host_run', fake_host_run)
    source_path = str(tmp_path / 'other-dir/index.js')
    with pytest.raises(ValueError, match='outside managed pluginRuntimeDir'):
        acceptance.runtime(host)

    source_path = str(plugin_dir / 'releases/abc123456789/index.js')
    res = acceptance.runtime(host)
    assert res['pluginVersion'] == '0.4.142'


def test_publish_execute_stages_switches_restarts_and_prunes_openclaw_plugin(tmp_path: Path, monkeypatch, plugin_repo: tuple[Path, str]):
    repo, commit1 = plugin_repo
    plugin_dir = tmp_path / 'plugin-runtime'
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
    rt = tmp_path / 'gateway-runtime'
    rt.mkdir()
    host = {'runtimeDir': str(rt), 'pluginRuntimeDir': str(plugin_dir)}

    publisher = object.__new__(publish.Publisher)
    publisher.args = argparse.Namespace(
        offline=False, reuse_validation=True, resume=False,
        host_profile='private', authorization='private', identity_label=[], expect_endpoint=[],
        profile=str(tmp_path / 'env.json'), host='example.invalid', remote_root='/home/test',
        github_identity=None, github_known_hosts=None,
    )
    Path(publisher.args.profile).write_text('{"schema":"agentbridge.environment.v1"}')
    publisher._profile_sha = common.sha(Path(publisher.args.profile).read_bytes())
    publisher.commit, publisher.release = commit1, commit1[:12]
    publisher.units = {'unit': b'x'}

    monkeypatch.setattr(openclaw_plugin, 'ROOT', repo)
    monkeypatch.setattr(publisher, 'plan', lambda: {
        'currentRelease': '0' * 12, 'mcpAppRequired': False, 'blockers': [],
        'remoteUrl': 'https://github.com/guomxin/agentbridge.git',
    })
    monkeypatch.setattr(lifecycle, 'settings', lambda _: host)
    monkeypatch.setattr(lifecycle, 'authorize', lambda *_: None)
    monkeypatch.setattr(lifecycle, 'fingerprint', lambda _: 'same')
    monkeypatch.setattr(lifecycle, 'observe', lambda _: {'pid': 1, 'started': 'x'})
    monkeypatch.setattr(lifecycle, 'decision', lambda *_: {'required': False})
    restarts = []
    monkeypatch.setattr(lifecycle, 'manage', lambda *args: restarts.append(args))
    monkeypatch.setattr(acceptance, 'warmup', lambda *_: None)
    monkeypatch.setattr(acceptance, 'acceptance', lambda *_: {'status': 'succeeded'})
    monkeypatch.setattr(publish, 'git', lambda *_: publisher.commit)
    monkeypatch.setattr(publish, 'candidate_artifact', lambda **_: (artifact, 'reused'))
    monkeypatch.setattr(publisher, 'deploy', lambda *_: None)
    monkeypatch.setattr(publish, 'run', lambda argv, **kw: publisher.commit if 'ls-remote' in argv else '')

    result = publisher.execute()
    assert result['pushed'] is True
    assert result['openclawPlugin']['release'] == commit1[:12]
    assert (plugin_dir / 'current').resolve() == (plugin_dir / 'releases' / commit1[:12]).resolve()
    assert len(restarts) == 1

    # Repeating with unchanged plugin contents must retain current without restart.
    restarts.clear()
    second = publisher.execute()
    assert 'openclawPlugin' not in second
    assert restarts == []
