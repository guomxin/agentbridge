"""Pure release checks. Exercise the production picker and access rules, never resolve/load a turn."""

from .business_skills import SkillRejected, _SkillDependencies
from .skill_turn import method_properties


def _access(requirements, *, granted):
    # Populate the same request-local caches used by skill_catalog. Neither
    # branch has a service, a home directory or an identity to look up.
    access = _SkillDependencies(None, None)
    database = requirements.get('database') or {}
    access._permissions = set(requirements.get('all', [])) | set(requirements.get('any', [])) if granted else set()
    access._sources = [{'source_id': 'fixture', 'capabilities': [
        {'name': cap} for cap in database.get('all', []) + database.get('any', [])
    ]}] if granted and database else []
    return access.state(requirements, 'fixture' if database else '')


def _selectable(catalog, choice):
    from agentbridge.workspace.skill_choice import _verify_catalog
    try:
        _verify_catalog(catalog, choice)
    except ValueError:
        return False
    return True


def _probe(manifest, version, profile, modes, states):
    from agentbridge.workspace.skill_choice import host_message
    from .conversation_skills import _decision, _pick
    from .conversation_turns import live_resolution

    sid = manifest['id']
    requirements = manifest['profiles'][profile]
    mode = modes[profile]['mode']
    choice = {'skill_id': sid, 'profile': profile, 'version': version}
    item = {'id': sid, 'version': version, 'assigned': True, 'status': manifest['status'],
            'name': manifest['name'], 'profiles': states}
    catalog = {'items': [item], 'has_more': False}
    # Authored business modes remain outside unified chat, even if their
    # synthetic recipient satisfies every declared business dependency.
    visible = {key: state for key, state in states.items() if modes[key]['mode'] == 'text'}
    shared = {'items': [{**item, 'profiles': visible}] if visible else [], 'has_more': False}
    methods = {(sid, key): method_properties(manifest, key) for key in visible}
    query = '请整理这两句话。'
    explicit = host_message(choice, query)

    def decide(items, message, pin=None):
        return _decision(items, message, pin, None)

    def selected(decision):
        if decision.get('status') != 'selected':
            return False
        picked = _pick(shared, methods, decision, query, None)
        return bool(picked and picked[0]['id'] == sid and picked[0]['version'] == version
                    and picked[1] == profile and picked[2] is None)

    def case(key, result):
        return {'key': key, 'status': 'untested' if result is None else 'passed' if result else 'failed'}

    rows = [case('authorized', states[profile]['available'] and _selectable(catalog, choice))]
    if mode == 'text':
        rows.append(case('explicit', selected(decide(shared, explicit)) and selected(decide(shared, query, choice))))
        if len(visible) > 1:
            unspecified = decide(shared, query, {'skill_id': sid, 'version': version})
            try:
                _pick(shared, methods, unspecified, query, None)
            except SkillRejected as exc:
                needs_mode = exc.code == 'SKILL_CONFLICT'
            else:
                needs_mode = False
            rows.append(case('ambiguous_profile', needs_mode))
    else:
        rows.append(case('explicit', None))
        rows.append(case('separate', mode == 'separate' and not _selectable(shared, choice)
                         and decide(shared, explicit)['status'] == 'stop'))
    disabled = decide(shared, host_message({'disabled': True}, query))
    rows.append(case('disabled', disabled['status'] == 'disabled'))
    claim = dict(state='running', run='fixture', deadline=10, snapshot=None)
    rows.append(case('expired_turn', live_resolution(claim, 'fixture', 9)
                     and not live_resolution(claim, 'fixture', 10)
                     and not live_resolution(claim, 'fixture', 11)))
    unrelated = '明天是星期几？'
    ordinary = decide(shared, unrelated)
    rows.append(case('unrelated', ordinary['status'] == 'ordinary'
                     and _pick(shared, methods, ordinary, unrelated, None) is None))

    duplicate = {'items': [item, {**item, 'id': 'other-fixture'}], 'has_more': False}
    # Quote the complete name. Otherwise a leading 我的 is parsed as an account qualifier.
    name = next((left + item['name'] + right for left, right in ('“”', '「」', '《》')
                 if right not in item['name']), item['name'])
    ambiguous = decide(duplicate, '使用' + name + '，' + query)
    rows.append(case('ambiguous', ambiguous.get('reason') == 'skill_ambiguous' and ambiguous['status'] == 'stop'))
    revoked = {'items': [{**item, 'assigned': False}], 'has_more': False}
    rows.append(case('unassigned', not _selectable(revoked, choice)
                     and decide(revoked, explicit).get('reason') == 'skill_unassigned'))
    outdated = {**choice, 'version': '0.0.0'}
    rows.append(case('outdated', not _selectable(catalog, outdated)
                     and decide(catalog, host_message(outdated, query)).get('reason') == 'skill_changed'))
    if any(requirements.get(k) for k in ('all', 'any', 'database')):
        denied = _access(requirements, granted=False)
        limited = {'items': [{**item, 'profiles': {**states, profile: denied}}], 'has_more': False}
        rows.append(case('no_grant', not denied['available'] and not _selectable(limited, choice)
                         and decide(limited, explicit)['status'] == 'stop'))
    return {'profile': profile, 'mode': mode, 'cases': rows}


def simulate(service, bundle, profiles, owner, audience, assignments, publication_revision):
    """Bind deterministic checks to exactly the candidate, modes and target version under review."""
    from .conversation_skills import preview
    reasons = []
    if any(user != owner for user in audience):
        reasons.append('shared')
    if publication_revision and set(audience) - set(assignments):
        reasons.append('expanded')
    manifest = bundle['manifest']
    if any(not method_properties(manifest, key)['text_only'] for key in profiles):
        reasons.append('business')
    if not reasons:
        return None
    version = f'1.0.{publication_revision}'
    try:
        modes = preview(service, bundle, profiles)
        states = {key: _access(manifest['profiles'][key], granted=True) for key in profiles}
        rows = [_probe(manifest, version, profile, modes, states) for profile in profiles]
    except (ValueError, KeyError, TypeError, PermissionError) as exc:
        raise ValueError('无法完成助手选择与权限模拟，请核对名称、模式及依赖后重新申请。') from exc
    return {'schema': 'agentbridge.skill-release-simulation.v1', 'version': version,
            'content_hash': bundle['content_hash'], 'reasons': reasons, 'profiles': rows,
            'blocked': any(c['status'] == 'failed' for row in rows for c in row['cases'])}


def _recipient_impact(service, bundle, profiles, audience, version):
    """Run the shared selector without mutating a turn, invoking a host or exposing private catalogs."""
    from unicodedata import normalize
    from agentbridge.workspace.skill_choice import host_message
    from .conversation_skills import _catalog, _decision, _pick, preview

    manifest = bundle['manifest']
    sid = manifest['id']
    modes = preview(service, bundle, profiles)
    status = service.skills.config('global')['value'].get(sid, manifest['status'])
    visible = {key: {'available': True, 'needs_source': False, 'sources': [], 'conversation_mode': 'text'}
               for key in sorted(profiles) if modes[key]['mode'] == 'text' and status != 'disabled'}
    choices = {key: {'skill_id': sid, 'version': version, 'profile': key} for key in visible}
    commands = {key: host_message(choice, '请整理这两句话。') for key, choice in choices.items()}
    item = {'id': sid, 'version': version, 'name': manifest['name'], 'status': status,
            'assigned': True, 'profiles': visible}
    name = next((left + item['name'] + right for left, right in ('“”', '「」', '《》')
                 if right not in item['name']), item['name'])
    weekly = '请写周报，联调已完成。'

    def auto(catalog, methods):
        return _pick(catalog, methods, _decision(catalog, weekly, None, None), weekly, None)

    impact = {'recipients': len(audience), 'name_conflicts': 0, 'mode_required': 0, 'weekly_conflicts': 0,
              'weekly_lost': 0, 'weekly_selected': 0, 'commands': commands,
              'separate': sorted(set(profiles)-visible.keys()), 'model_prediction': 'not_run'}
    proposed = {(sid, key): method_properties(manifest, key) for key in visible}
    weekly_candidate = visible and auto({'items': [item]}, proposed)
    # Both probes concern only exact names/IDs and weekly text matching.
    # Do not inspect unrelated recipients' database grants or source labels.
    literal = normalize('NFKC', manifest['name'].strip())
    entries = {key: row for key, row in service.skills.all_items().items()
               if literal in (key, normalize('NFKC', row['manifest']['name'].strip()))
               or '周报' in row['manifest']['name']}
    for subject in audience:
        before, methods = _catalog(service, subject, entries=entries)
        others = [row for row in before['items'] if row['id'] != sid]
        after = {**before, 'items': others + ([item] if visible else [])}
        updated = {**methods, **proposed}
        old_pick, new_pick = auto(before, methods), auto(after, updated)
        if old_pick and not new_pick:
            impact['weekly_lost'] += 1
        if weekly_candidate:
            impact['weekly_conflicts' if not new_pick else 'weekly_selected'] += 1
        if visible:
            named = '使用' + name + '，请整理这两句话。'
            result = _decision(after, named, None, None)
            if result.get('reason') == 'skill_ambiguous':
                impact['name_conflicts'] += 1
            elif result['status'] == 'selected':
                try:
                    _pick(after, updated, result, named, None)
                except SkillRejected as exc:
                    if exc.code != 'SKILL_CONFLICT':
                        raise ValueError('按名称选择未通过，请检查名称和模式。') from exc
                    impact['mode_required'] += 1
        for key, command in commands.items():
            result = _decision(after, command, None, None)
            if result['status'] != 'selected' or not _selectable(after, choices[key]):
                raise ValueError('按编号选择未通过，请检查名称和模式。')
            picked = _pick(after, updated, result, command, None)
            if not picked or picked[0]['id'] != sid or picked[1] != key or picked[0]['version'] != version:
                raise ValueError('按编号选择未通过，请检查名称和模式。')
    return impact


def release_preview(service, db, draft, bundle, profiles, audience, assignments, publication_revision):
    """Return only publication scope, mode changes and aggregate routing counts to the author."""
    from hashlib import sha256
    from .business_skills import _json

    owner = draft['owner_subject']
    recipients = set(audience)
    additional = recipients - assignments.keys() - {owner}
    if additional:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_accounts'").fetchone():
            raise ValueError('请选择可用的工作台成员')
        known = db.execute("SELECT DISTINCT user_subject FROM workspace_accounts WHERE state='active' AND user_subject IN ("
                           + ','.join('?' for _ in additional) + ')', sorted(additional))
        if set(r[0] for r in known) != additional:
            raise ValueError('请选择可用的工作台成员')
    version = f'1.0.{publication_revision}'
    existing = {subject: value['profiles'] for subject, value in assignments.items()}
    preview = {'before': existing, 'audience': sorted(recipients), 'profiles': sorted(profiles),
               'added': sorted(recipients - existing.keys()), 'removed': sorted(existing.keys() - recipients),
               'version': version, 'impact': _recipient_impact(service, bundle, profiles, audience, version)}
    preview['preview_id'] = sha256(_json([owner, draft['draft_id'], draft['revision'], bundle['content_hash'],
                                         assignments, preview]).encode()).hexdigest()
    return preview
