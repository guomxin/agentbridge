"""Collect isolated, tool-free Workspace echoes for a fixed OpenClaw or NanoBot release."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
import time

from common import ROOT, external, private_file, read, run, save, timestamp
from pi_release import file_digest
from publish_progress import digest

if __name__ == '__main__':
    sys.path.insert(0, str(ROOT))

HOSTS = ('openclaw', 'nanobot')


class ObservationFailure(RuntimeError):
    """Safe to display. Only fixed stage and reason codes reach this exception."""


class _Progress:
    """Private diagnostics only. Never use these events as a release receipt."""

    def __init__(self, directory):
        self.path = directory / 'observation-progress.json'
        self.started = time.monotonic_ns()
        self.stage = None
        self.events = []

    def _record(self, status, **details):
        self.events.append({'stage': self.stage, 'status': status,
                            'elapsedMs': (time.monotonic_ns() - self.started) // 1_000_000, **details})
        record = {'schema': 'agentbridge.nanobot-workspace-progress.v1', 'events': self.events}
        save(self.path, record)
        if read(private_file(self.path)) != record:
            raise ValueError('Incomplete Workspace diagnostic record')

    def begin(self, stage):
        if stage not in ('account_preparation', 'page_echo', 'backend_match', 'persistence'):
            raise ValueError('Invalid observation stage')
        if self.stage:
            self._record('passed')
        self.stage = stage
        self._record('started')

    def checked(self, slot):
        if slot not in ('first', 'second'):
            raise ValueError('Invalid account slot')
        self._record('checked', slot=slot)

    def finish(self):
        self._record('passed')
        self.stage = 'collection_end'
        self._record('passed')

    def failure(self, error):
        kind = ('timeout' if isinstance(error, TimeoutError) else
                'missing' if isinstance(error, FileNotFoundError) else
                'io_error' if isinstance(error, OSError) else
                'mismatch' if isinstance(error, ValueError) else 'unconfirmed')
        stage = self.stage
        try:
            self._record('failed', reason=kind)
            self.stage = 'collection_end'
            self._record('failed', failedStage=stage, reason=kind)
        except Exception:
            kind = 'diagnostics_unavailable'
        return ObservationFailure(f'Isolated NanoBot Workspace observation failed ({stage}, {kind}).')


def inputs(host, spec):
    """Include the runtime and model settings, excluding observations and renewable OAuth tokens."""
    if host == 'openclaw':
        import lifecycle
        from tests.support.openclaw_release_workspace import runtime_inputs
        _, provider, agent = runtime_inputs(spec)
        return digest([spec['profileSha256'], lifecycle.fingerprint(spec), str(agent),
                       str(provider), file_digest(provider / 'package.json'),
                       file_digest(provider / 'node_modules/@openai/codex/bin/codex.js')])
    if host != 'nanobot' or spec['schema'] != 'agentbridge.nanobot-mac-pilot.v1':
        raise ValueError('Unexpected Workspace host profile')
    config = {k: v for k, v in spec.items() if k not in {'contractReceipt', 'routeTransition', 'displayNameChange'}}
    return digest([config, file_digest(private_file(spec['modelConfigFile'])),
                   *[file_digest(spec[key]) for key in ('enginePython', 'coordinatorPython') if key in spec]])


def configured_model(host, spec):
    if host == 'openclaw':
        from tests.support.openclaw_release_workspace import configured_model as selected
        return selected(spec)
    return read(private_file(spec['modelConfigFile']))['agents']['defaults']['model']


def header(host, spec, commit, wheel_hash):
    return {'schema': 'agentbridge.host-workspace-observation.v1', 'host': host, 'commit': commit,
            'wheelSha256': wheel_hash, 'inputsSha256': inputs(host, spec), 'model': configured_model(host, spec),
            'client': 'chrome_extension', 'syntheticModel': False, 'businessToolsUsed': False}


def candidate():
    from publish import candidate_artifact
    artifact, _ = candidate_artifact(require_receipt=True)
    if run(['git', 'status', '--porcelain=v1', '--untracked-files=all']):
        raise ValueError('Observe a clean fixed release candidate')
    commit = run(['git', 'rev-parse', 'HEAD'])
    if read(artifact['manifest'])['commit'] != commit or file_digest(artifact['wheel']) != artifact['sha256']:
        raise ValueError('Workspace observation requires the original candidate and wheel')
    return commit, Path(artifact['wheel']), artifact['sha256']


def profile(host, path):
    import lifecycle
    import nanobot_release
    from publish import environment
    path = private_file(path)
    env = read(path)
    units = environment(path, env['host'], env['root'])
    mac = env['macHost']['profile']
    if host == 'openclaw':
        return lifecycle.settings(mac)
    return nanobot_release.checked_profile(env['nanoBotPilot']['path'], path, mac, units, env['root'])


def collect(options):
    if options.host != 'nanobot':
        return _collect(options)
    directory = external(options.directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    progress = _Progress(directory)
    try:
        progress.begin('account_preparation')
        result = _collect(options, progress=progress)
        progress.finish()
        return result
    except Exception as exc:
        # Only this new observation directory is ever touched. A failed read
        # back must not leave an apparently usable credential for later reuse.
        if progress.stage in ('persistence', 'collection_end'):
            try:
                (directory / 'observation.json').unlink(missing_ok=True)
            except OSError as cleanup:
                exc = cleanup
        raise progress.failure(exc) from None


def _collect(options, *, progress=None):
    from tests.support.host_release_echo import observe, verify_captures
    if options.host == 'openclaw':
        from tests.support.openclaw_release_workspace import workspace
    else:
        from tests.support.nanobot_release_workspace import workspace
    options.commit, options.wheel, options.wheel_sha256 = candidate()
    spec = profile(options.host, options.profile)
    original = header(options.host, spec, options.commit, options.wheel_sha256)
    if progress:
        directory = progress.path.parent
    else:
        directory = external(options.directory)
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    with TemporaryDirectory(prefix='workspace-echo-') as temp:
        with workspace(Path(temp).resolve(), spec, options) as (app, accounts, model):
            if model != original['model']:
                raise ValueError('Workspace fixture selected an unexpected model')
            extra = {'progress': progress} if progress is not None else {}
            rows = observe(app, accounts, options.host, directory, options.timeout, **extra)
    # Both host adapters make final assertions on context exit. Never write
    # an observation before those checks, or if the release changed mid-run.
    if (candidate() != (options.commit, options.wheel, options.wheel_sha256)
            or header(options.host, profile(options.host, options.profile), options.commit, options.wheel_sha256) != original):
        raise ValueError('Release or runtime changed during observation')
    verify_captures(directory, rows)
    if progress is not None:
        progress.begin('persistence')
    receipt = directory / 'observation.json'
    expected = {**original, 'observedAt': timestamp(), 'accounts': rows}
    save(receipt, expected)
    if not os.path.lexists(receipt):
        raise FileNotFoundError('Missing Workspace observation')
    if read(private_file(receipt)) != expected:
        raise ValueError('Workspace observation read-back mismatch')
    return {'path': str(receipt), 'sha256': file_digest(receipt)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', choices=HOSTS, required=True)
    parser.add_argument('--profile', required=True, help='Reviewed environment profile used by publish --prepare')
    parser.add_argument('--directory', required=True, help='New private output directory outside the checkout')
    parser.add_argument('--timeout', type=int, default=600, help='Seconds to wait for both Chrome captures')
    options = parser.parse_args()
    if options.timeout <= 0:
        parser.error('Expected a positive timeout')
    os.umask(0o077)
    # Never give an isolated test server the production session key or business state.
    with TemporaryDirectory(prefix='host-observation-') as tmp:
        key = Path(tmp) / 'session.key'
        key.write_bytes(secrets.token_bytes(32))
        os.environ.update(AGENTBRIDGE_SESSION_KEY_FILE=str(key), AGENTBRIDGE_HOME=str(Path(tmp) / 'central'))
        reference = collect(options)
    print(json.dumps({options.host: reference}))


if __name__ == '__main__':
    try:
        main()
    except ObservationFailure as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        # Child errors can contain private model or Gateway configuration.
        raise SystemExit('Isolated Workspace observation failed (' + type(exc).__name__ + ').') from None
