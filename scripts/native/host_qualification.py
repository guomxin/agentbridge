"""Check scoped Workspace observations before any release mutation."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shlex

from common import external, private_file, read
from host_observation import HOSTS, configured_model, header, inputs
from pi_qualification_inputs import pi_relevant_wheel_members
from pi_release import pinned, qualification_next_steps
from publish_progress import digest


def previous(pub, current):
    """Return only the observation hashes recorded by the confirmed live release."""
    if not re.fullmatch('[a-f0-9]{12}', current):
        raise ValueError('Invalid predecessor for Workspace observation')
    root = Path(pub.args.remote_root)
    script = """import json,sys
from pathlib import Path
root, current = Path(sys.argv[1]), sys.argv[2]
folder = root / 'releases' / current
active = root / 'current'
live = [line for line in (root / 'config/release.env').read_text().splitlines()
        if line.startswith('AGENTBRIDGE_RELEASE_ID=')]
if live != ['AGENTBRIDGE_RELEASE_ID=' + current]:
    raise ValueError('Predecessor changed during Workspace validation')
if not active.is_symlink() and not active.exists() and not folder.exists():
    # A legacy checkout can predate the releases/ layout. It has no
    # observations to reuse, so the first candidate must supply its own.
    print('null')
    sys.exit(0)
state = json.loads((folder / 'deployment.json').read_bytes())
tx = json.loads((folder / 'transaction.json').read_bytes())
if (state['status'] != 'confirmed' or state['releaseId'] != current or tx['releaseId'] != current
        or not active.is_symlink() or active.resolve(strict=True) != folder):
    raise ValueError('Expected the confirmed predecessor')
print(json.dumps(tx.get('hostWorkspace')))
"""
    result = pub.ssh(shlex.join(['python3', '-I', '-B', '-', str(root), current]), input=script)
    records = json.loads(result)
    if records is not None and (not isinstance(records, dict) or set(records) - set(HOSTS)
                                or any(not isinstance(row, dict) for row in records.values())):
        raise ValueError('Unexpected predecessor Workspace records')
    return records


def wheel_contents(artifact):
    # Use the same installed content and mode comparison as Pi. ZIP timestamps
    # and Admin-only assets do not change Workspace behavior.
    return digest({k: [mode, directory, data.hex()] for k, (mode, directory, data)
                   in pi_relevant_wheel_members(artifact['wheel']).items()})


def check_receipt(ref, host, spec, commit, wheel_hash, seen):
    from tests.support.host_release_echo import verify_captures

    proof = pinned(ref)
    expected = header(host, spec, commit, wheel_hash)
    if (set(proof) != set(expected) | {'accounts', 'observedAt'}
            or not isinstance(proof['observedAt'], str) or not proof['observedAt']
            or proof['syntheticModel'] is not False or proof['businessToolsUsed'] is not False
            or any(proof[key] != value for key, value in expected.items())):
        raise ValueError('Workspace evidence differs from the selected host, candidate or model')
    verify_captures(Path(ref['path']).expanduser().parent, proof['accounts'])
    identifiers = {(field, row[field]) for row in proof['accounts']
                   for field in ('markerSha256', 'runSha256', 'dispatchSha256')}
    if identifiers & seen:
        raise ValueError('Each host must supply its own independent observations')
    seen.update(identifiers)
    return {'qualificationCommit': commit, 'wheelSha256': wheel_hash, 'receiptSha256': ref['sha256']}


def _tool_routes_from_unit(unit_bytes):
    if not unit_bytes:
        return None
    text = unit_bytes.decode('utf-8') if isinstance(unit_bytes, (bytes, bytearray)) else str(unit_bytes)
    raw = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith('Environment='):
            continue
        rhs = stripped.split('=', 1)[1].strip()
        try:
            tokens = shlex.split(rhs)
        except ValueError:
            continue
        for token in tokens:
            if token.startswith('AGENTBRIDGE_CONVERSATION_TOOL_ROUTES='):
                raw = token.split('=', 1)[1]
    if raw is None:
        return None
    parsed = json.loads(raw)
    if isinstance(parsed, dict) and isinstance(parsed.get('routes'), list):
        return parsed['routes']
    if isinstance(parsed, list):
        return parsed
    raise ValueError('Invalid AGENTBRIDGE_CONVERSATION_TOOL_ROUTES JSON in agentbridge.service')


def check_configured_models(pub, plan, mac):
    """Fail closed before deployment if host configs and central tool routes disagree on models."""
    enabled = set((plan.get('hostScope') or {}).get('enabled') or ())
    expected = {}
    if 'openclaw' in enabled and isinstance(mac, dict) and mac.get('configPath'):
        model = configured_model('openclaw', mac)
        expected['openclaw'] = model
        cfg = read(mac['configPath'])
        plugin_cfg = (cfg.get('plugins', {}).get('entries', {})
                      .get('agentbridge-interactions', {}).get('config', {}))
        runtime_model = plugin_cfg.get('conversationRuntimeModel') if isinstance(plugin_cfg, dict) else None
        if isinstance(runtime_model, str) and runtime_model.strip() and runtime_model.strip() != model:
            plan['blockers'].append('openclaw conversationRuntimeModel differs from agents.defaults.model')
            plan.setdefault('nextActions', []).append({
                'component': 'openclaw', 'action': 'align_openclaw_runtime_model',
            })
    if 'nanobot' in enabled and getattr(pub, 'nanobot', None):
        expected['nanobot'] = configured_model('nanobot', pub.nanobot)
    if 'pi' in enabled and isinstance(getattr(pub, 'pi', None), dict) and pub.pi.get('modelConfigFile'):
        pi_model = read(private_file(pub.pi['modelConfigFile']))
        if isinstance(pi_model, dict) and pi_model.get('provider') and pi_model.get('id'):
            expected['pi'] = f"{pi_model['provider']}/{pi_model['id']}"
    for host, provider in (("openclaw", "openai"), ("nanobot", "openai-codex")):
        if host in expected and not re.fullmatch(provider + r"/[A-Za-z0-9][A-Za-z0-9._-]{0,95}", str(expected[host])):
            plan['blockers'].append(f'{host} shared model provider or identifier is unsupported')
    unit_bytes = (getattr(pub, 'units', None) or {}).get('agentbridge.service')
    try:
        routes = _tool_routes_from_unit(unit_bytes)
    except (ValueError, UnicodeDecodeError):
        plan['blockers'].append('agentbridge.service has invalid AGENTBRIDGE_CONVERSATION_TOOL_ROUTES')
        return
    if not routes:
        return
    mismatched = set()
    for item in routes:
        if not isinstance(item, dict):
            continue
        host = item.get('host')
        if host in expected and item.get('model') != expected[host]:
            mismatched.add(host)
    for host in sorted(mismatched):
        plan['blockers'].append(f'{host} AGENTBRIDGE_CONVERSATION_TOOL_ROUTES model differs from configured host model')
        plan.setdefault('nextActions', []).append({
            'component': host, 'action': 'align_conversation_tool_routes',
        })


def review(pub, plan, artifact, mac):
    """Preserve the original attribution on reuse. Legacy releases have no client proofs."""
    check_configured_models(pub, plan, mac)
    scope = plan['hostScope']
    previous_checks = previous(pub, plan['currentRelease'])
    refs = read(external(pub.args.profile)).get('acceptance', {}).get('hostObservations', {})
    if not isinstance(refs, dict) or set(refs) - set(HOSTS):
        raise ValueError('Unexpected acceptance.hostObservations keys')
    wheel = wheel_contents(artifact)
    records, results, seen = {}, {}, set()
    if 'pi' in scope['enabled']:
        pi = plan['piPilot']['compatibility']
        # Pi compares against its last qualified Mac installation. A different
        # central predecessor may independently require a fresh observation.
        if pi['approved'] and pi['reusedQualification'] and not plan['piPilot']['remote']['scopePresent']:
            pi['approved'] = False
            plan['blockers'].append('Pi local installation and central ownership disagree')
            plan.setdefault('nextActions', []).append({'component': 'pi', 'action': 'check_central_ownership'})
        elif pi['approved'] and pi['reusedQualification'] and 'pi' in scope['affected']:
            pi['approved'] = False
            plan['blockers'].append('Pi needs qualification for the affected candidate')
            plan.setdefault('nextActions', []).extend(qualification_next_steps(pub, pub.pi, artifact))
        if pi['approved']:
            results['pi'] = {'status': 'reused' if pi['reusedQualification'] else 'verified',
                             'qualificationCommit': pi['qualificationCommit']}
        else:
            results['pi'] = {'status': 'required'}
    for host in HOSTS:
        if host not in scope['enabled']:
            continue
        ref = refs.get(host)
        if previous_checks is None and pub.args.resume and not ref:
            # Resume must not invent a new admission condition for an already
            # confirmed old transaction, or label it a successful browser run.
            results[host] = {'status': 'legacy_resume'}
            continue
        spec = mac if host == 'openclaw' else pub.nanobot
        prior = (previous_checks or {}).get(host)
        reason = None
        try:
            fingerprint = {'inputsSha256': inputs(host, spec), 'wheelContentsSha256': wheel}
            if not prior:
                reason = 'no_baseline'
            elif host in scope['affected']:
                reason = 'affected'
            elif any(prior.get(k) != v for k, v in fingerprint.items()):
                reason = 'inputs_changed'
            elif host == 'nanobot' and not plan['nanoBotPilot']['remote']['scopePresent']:
                reason = 'new_scope'
            if (not reason and prior.get('receiptSha256') and isinstance(ref, dict)
                    and prior['receiptSha256'] == ref.get('sha256')):
                receipt = check_receipt(ref, host, spec, prior['qualificationCommit'], prior['wheelSha256'], seen)
            else:
                receipt = check_receipt(ref, host, spec, pub.commit, artifact['sha256'], seen)
        except (ValueError, KeyError, OSError, TypeError, AttributeError):
            results[host] = {'status': 'required', 'reason': reason or 'evidence_invalid'}
            plan['blockers'].append(host + ' needs verified Workspace observations')
            plan.setdefault('nextActions', []).append({
                'component': host, 'action': 'provide_workspace_observation',
                'entrypoint': 'scripts/native/host_observation.py',
                'profileKey': 'acceptance.hostObservations.' + host,
                'requiredInputs': ['workspace_first', 'workspace_second', 'real_model'],
            })
            continue
        records[host] = {**fingerprint, **receipt}
        results[host] = {'status': 'verified' if receipt['qualificationCommit'] == pub.commit else 'reused',
                         'qualificationCommit': receipt['qualificationCommit']}
    plan['hostObservations'] = results
    return records
