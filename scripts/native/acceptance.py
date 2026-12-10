"""Native read-only acceptance and isolated no-tool cold/hot warm-up."""
from __future__ import annotations
import json
import os
from pathlib import Path
import re
import shlex
import ssl
import time
import urllib.request
from common import ROOT, read, run
import lifecycle

REQUIRED_AGENTBRIDGE_HOOKS = frozenset({
    'before_prompt_build', 'before_tool_call', 'model_call_started',
    'model_call_ended', 'llm_input', 'llm_output', 'agent_end',
})
REFERENCE_REPLY_HOOKS = frozenset({
    'message_received', 'reply_dispatch', 'before_agent_reply', 'session_end',
})


def required_runtime_hooks(version):
    # Preserve inspected pre-0.4.135 predecessors. The new reply path needs
    # source capture, model-free dispatch, its fail-closed fallback and reset
    # cleanup. Later stable versions inherit these requirements.
    if version is None:
        return REQUIRED_AGENTBRIDGE_HOOKS
    match = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)', str(version))
    if not match:
        raise ValueError('Invalid AgentBridge plugin version for runtime hook verification')
    if tuple(map(int, match.groups())) >= (0, 4, 135):
        return REQUIRED_AGENTBRIDGE_HOOKS | REFERENCE_REPLY_HOOKS
    return REQUIRED_AGENTBRIDGE_HOOKS


def require_runtime_hooks(plugin):
    required = required_runtime_hooks(plugin.get('plugin', {}).get('version'))
    hooks = {entry.get('name') for entry in plugin.get('typedHooks', [])
             if isinstance(entry, dict)}
    if (plugin.get('policy', {}).get('allowConversationAccess') is not True
            or not required.issubset(hooks)):
        raise ValueError('AgentBridge native runtime hooks missing or conversation access blocked')
    return sorted(required)


def require_gateway_hooks_unblocked(host, started_at, expected_version=None):
    # These are the managed launchd process's own streams, not shared logs from
    # an isolated CLI inspection or another Gateway. Native 2026.7.1 reports
    # rejected typed-hook registrations here. Successful emission remains a
    # separate per-harness measurement; a registration is not a TTFT sample.
    from datetime import datetime
    observed_log = False
    registered = False
    for name in ('gateway.out.log', 'gateway.err.log'):
        path = Path(host['runtimeDir']) / name
        if not path.is_file():
            continue
        observed_log = True
        for line in path.read_text(errors='replace').splitlines()[-4000:]:
            try:
                item = json.loads(line)
                message, timestamp = item.get('message', ''), item['time']
            except (ValueError, KeyError, TypeError):
                parts = line.split(None, 1)
                if len(parts) != 2:
                    continue
                timestamp, message = parts
            try:
                if datetime.fromisoformat(timestamp.replace('Z', '+00:00')).timestamp() < started_at:
                    continue
            except (ValueError, TypeError):
                continue
            if not isinstance(message, str):
                continue
            if ('agentbridge-interactions' in message and 'typed hook' in message
                    and 'blocked' in message):
                raise ValueError('Current Gateway blocked AgentBridge native hook registration')
            match = re.match(r'(?:\[plugins\]\s+)?AgentBridge interaction plugin registered \(version=([^,]+),', message)
            if expected_version is not None and match and match[1] == expected_version:
                registered = True
    if not observed_log:
        raise ValueError('Current Gateway hook registration logs unavailable')
    if expected_version is not None and not registered:
        raise ValueError('No registration from current Gateway process')


def host_run(host, args, timeout=180):
    env = {**os.environ, **host['environment']}
    return json.loads(run([host['node'], host['openclaw'], *args], env=env, timeout=timeout))


def smoke(host, check='Release', label=None):
    config = read(host['configPath'])
    env = {**os.environ, **host['environment']}
    def resolve(value):
        def replace(match):
            if not env.get(match[1]):
                raise ValueError('Missing MCP environment reference')
            return env[match[1]]
        return re.sub(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}', replace, value)
    server = config.get('mcp', {}).get('servers', {}).get('agentbridge')
    selected = None
    if server:
        if label:
            raise ValueError('Identity selection requires plugin configuration')
        resolved = {'url': resolve(server['url']), 'timeout': server.get('timeout', 60),
                    'headers': {'Authorization': resolve(server['headers']['Authorization'])}}
    else:
        plugin = config['plugins']['entries']['agentbridge-interactions']['config']
        bindings = [b for b in plugin['identityBindings'] if env.get(b.get('tokenEnv'))
                    and (label is None or b.get('label', '').lower() == label.lower())]
        if not bindings or (label and len(bindings) != 1):
            raise ValueError('Identity binding did not resolve uniquely')
        binding = bindings[0]
        selected = binding.get('label')
        resolved = {'url': resolve(plugin['mcpUrl']), 'timeout': plugin.get('mcpTimeoutSeconds', 60),
                    'headers': {'Authorization': 'Bearer ' + env[binding['tokenEnv']]}}
    if not resolved['url'].startswith('https://') or not resolved['headers']['Authorization'].startswith('Bearer '):
        raise ValueError('Authenticated HTTPS MCP endpoint required')
    args = [host['node'], ROOT / 'scripts/agentbridge-mcp-smoke.mjs', '--check', check, '--server-name', 'agentbridge']
    if selected:
        args += ['--identity-label', selected]
    result = json.loads(run(args, env=env, input=json.dumps(resolved), timeout=180))
    if result.get('status') != 'succeeded':
        raise ValueError('MCP smoke failed')
    return result


def warmup(host):
    pending = Path(host['runtimeDir']) / 'warmup.pending.json'
    if not pending.exists():
        return {'status': 'skipped', 'reason': 'no_pending_warmup'}
    before = lifecycle.observe(host)
    fingerprint = lifecycle.fingerprint(host)
    baseline = read(Path(host['runtimeDir']) / 'gateway-baseline.json')
    if (lifecycle.decision(fingerprint, baseline, before)['required']
            or read(pending).get('fingerprint') != fingerprint):
        raise ValueError('Pending warmup inputs are not verified')
    for label, timeout in [('cold', 420), ('hot', 90)]:
        started = time.monotonic()
        result = host_run(host, ['agent', '--agent', 'main', '--session-key',
            'agent:main:agentbridge-release-warmup', '--message',
            f'AgentBridge deployment warm-up {label}. Do not call any tool. Reply exactly READY.',
            '--thinking', 'off', '--timeout', str(timeout), '--json'], timeout + 15)
        reply = result.get('result', {}).get('meta', {}).get('finalAssistantVisibleText')
        if result.get('status') != 'ok' or result.get('summary') != 'completed' or reply != 'READY':
            raise ValueError('Warmup failed; pending evidence retained')
        if label == 'hot' and time.monotonic() - started > 180:
            raise ValueError('Hot path exceeded maximum duration')
    if lifecycle.observe(host) != before or lifecycle.fingerprint(host) != fingerprint:
        raise ValueError('Gateway changed during warmup')
    pending.unlink()
    return {'status': 'succeeded'}


def runtime(host):
    lifecycle.require_agentbridge_conversation_hooks(read(host['configPath']))
    observed = lifecycle.observe(host)
    gateway = host_run(host, ['gateway', 'status', '--require-rpc', '--json'])
    plugin = host_run(host, ['plugins', 'inspect', 'agentbridge-interactions', '--runtime', '--json'])
    expected = read(ROOT / 'integrations/openclaw-agentbridge/package.json')['version']
    if (not gateway.get('rpc', {}).get('ok')
            or gateway.get('cli', {}).get('version') != '2026.7.1'
            or gateway.get('gateway', {}).get('version') != '2026.7.1'
            or gateway.get('pluginVersionDrift', {}).get('drifts')
            or plugin.get('plugin', {}).get('status') != 'loaded'
            or plugin.get('plugin', {}).get('version') != expected):
        raise ValueError('Gateway RPC/version/plugin mismatch')
    verified_hooks = require_runtime_hooks(plugin)
    source = plugin.get('plugin', {}).get('source')
    if host.get('pluginRuntimeDir') and isinstance(source, str) and source.strip():
        if not Path(source).resolve().is_relative_to(Path(host['pluginRuntimeDir']).resolve()):
            raise ValueError('Loaded OpenClaw plugin source is outside managed pluginRuntimeDir')
    # CLI plugin inspection alone is insufficient: require current Gateway registration.
    from datetime import datetime
    # observe pins ps to the C locale; parse numeric fields without depending on
    # the caller's Python LC_TIME, and reuse the same process observation.
    _, month, day, clock, year = observed['started'].split()
    month_number = ('Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split().index(month) + 1)
    started_at = datetime(int(year), month_number, int(day),
                          *map(int, clock.split(':'))).timestamp()
    require_gateway_hooks_unblocked(host, started_at, expected_version=expected)
    if lifecycle.observe(host) != observed:
        raise ValueError('No registration from current Gateway process')
    return {'rpc': 'ok', 'version': '2026.7.1', 'pluginVersion': expected,
            'nativeHooks': verified_hooks,
            'hookEvidence': 'runtime-inspection-and-current-gateway-log'}


def identity_sessions(host, labels):
    if len(labels) < 2 or len(set(x.lower() for x in labels)) != len(labels):
        raise ValueError('At least two distinct identity labels required')
    sessions = {}
    for label in labels:
        result = smoke(host, 'SessionStatus', label)
        if result.get('sessionStatus') != 'active' or not result.get('userSubject') or not result.get('sessionId'):
            raise ValueError('Identity session is not active')
        sessions[label] = (result.get('systemId'), result['userSubject'], result['sessionId'])
    if len({identity[1] for identity in sessions.values()}) != len(labels):
        raise ValueError('Identity subjects overlap')
    return sessions


def acceptance(publisher, host, labels=(), endpoints=()):
    root = publisher.args.remote_root
    context = ssl.create_default_context(cafile=host['caCertificate'])
    for port in (8782, 8783):
        with urllib.request.urlopen(f'https://{publisher.args.host}:{port}/readyz', context=context, timeout=15) as response:
            if json.load(response).get('status') != 'ready':
                raise ValueError('Remote TLS/readiness failed')
    release = smoke(host)
    command = '\n'.join(['set -euo pipefail',
        'systemctl is-active --quiet agentbridge',
        'test "$(systemctl show agentbridge -p MainPID --value)" -gt 0',
        'test "$(sed -n \'s/^AGENTBRIDGE_RELEASE_ID=//p\' ' + shlex.quote(root + '/config/release.env') + ')" = ' + shlex.quote(publisher.release),
        'systemctl is-active --quiet agentbridge-backup.timer',
        'test "$(systemctl show agentbridge-backup.service -p Result --value)" = success',
        "journalctl -q -u agentbridge --since '-30 minutes' --priority=err --no-pager | wc -l"])
    recent_errors = int(publisher.ssh('bash -s', input=command))
    forward_probe = ('import json,urllib.request; '
                     'r=json.load(urllib.request.urlopen("http://127.0.0.1:'
                     + str(host['tunnel']['remotePort']) + '/readyz",timeout=5)); '
                     'assert r.get("ready") is True and not r.get("failing")')
    publisher.ssh(shlex.join([root + '/current/venv/bin/python', '-I', '-c', forward_probe]))
    verified_runtime = runtime(host)
    if Path(host['runtimeDir'], 'warmup.pending.json').exists():
        raise ValueError('Warmup still pending')
    if labels:
        baselines = identity_sessions(host, labels)
        time.sleep(1)
        if identity_sessions(host, labels) != baselines:
            raise ValueError('Identity changed during stability check')
        if not endpoints:
            raise ValueError('Explicit expected omnichannel endpoints required')
        args = [root + '/current/venv/bin/python', '-P', '-m', 'agentbridge.cli.main', '--home', root + '/data', 'diagnostics', 'omnichannel']
        for endpoint in endpoints:
            if not re.fullmatch(r'[A-Za-z0-9_.@-]+=[A-Za-z0-9_.-]+', endpoint):
                raise ValueError('Invalid endpoint expectation')
            args += ['--expect-endpoint', endpoint]
        if json.loads(publisher.ssh(shlex.join(args))).get('status') != 'succeeded':
            raise ValueError('Omnichannel isolation failed')
    return {'status': 'succeeded', 'businessWrites': 0, 'recentErrorCount': recent_errors,
            'gateway': verified_runtime, 'releaseSmoke': release['status'], 'identities': len(labels)}
