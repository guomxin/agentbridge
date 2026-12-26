"""Workspace-only authoring views. Keep the public host tool's action schema unchanged."""
from contextlib import closing
from hashlib import sha256

from agentbridge.core.skill_actions import parse_skill_action
from agentbridge.core.skill_authoring import _skill_assignments, revision, text
from agentbridge.core.skill_release_simulation import release_preview


def _fields(data, required, optional=()):
    if not set(required) <= data.keys() or data.keys() - set(required) - set(optional):
        raise ValueError('草稿操作参数无效')


def _recipients(db, owner, draft, data):
    query = text(data.get('query', ''), '成员检索', 100, empty=True).lower()
    limit = data.get('limit', 50)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('分页数量需为 1 至 100')
    scope = sha256(str((owner, draft['draft_id'], draft['revision'], query)).encode()).hexdigest()
    cursor = data.get('cursor')
    if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 321 or not cursor.startswith(scope + ':')):
        raise ValueError('请从当前成员检索的第一页开始')
    boundary = cursor[len(scope)+1:] if cursor else ''
    previous = _skill_assignments(db, draft['skill_id'])
    selected = sorted(previous) if previous else [owner]
    names = {owner: '本人'}
    rows = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_accounts'").fetchone():
        # Unique, immutable subject is the seek key, even if a display name changes.
        rows = db.execute("""SELECT user_subject, username FROM workspace_accounts
            WHERE state='active' AND user_subject>? AND user_subject!=?
            AND (instr(lower(username),?) OR instr(lower(user_subject),?))
            ORDER BY user_subject LIMIT ?""", (boundary, owner, query, query, limit+1)).fetchall()
        names.update(db.execute("""SELECT user_subject, username FROM workspace_accounts
            WHERE user_subject IN (""" + ','.join('?' for _ in selected) + ')', selected))
    items = [{'subject': r[0], 'name': r[1]} for r in rows[:limit]]
    if not cursor and (not query or query in owner.lower() or query in '本人'):
        items.insert(0, {'subject': owner, 'name': '本人'})
    return {'items': items, 'selected': [{'subject': s, 'name': names.get(s, s)} for s in selected],
            'has_more': len(rows) > limit, 'next_cursor': scope + ':' + rows[limit-1][0] if len(rows)>limit else None}


def _revisions(db, draft, data):
    target, before = data.get('target_revision'), data.get('before')
    args = [draft['draft_id'], revision(before) if before is not None else draft['revision']+1]
    clause = ''
    if target is not None:
        clause = ' AND revision=?'
        args.append(revision(target))
    rows = db.execute("""SELECT revision,content_hash,created_at FROM skill_draft_revisions
        WHERE draft_id=? AND revision<?""" + clause + ' ORDER BY revision DESC LIMIT 101', args).fetchall()
    return {'items': [dict(r) for r in rows[:100]], 'has_more': len(rows)>100}


def dispatch(authoring, owner, action, data):
    if not isinstance(data, dict) or not isinstance(action, str):
        raise ValueError('草稿操作无效')
    if action == 'submit':
        params = dict(data)
        expected = text(params.pop('expected_preview', None), '请先预览申请范围', 64)
        if not params.get('audience') or not params.get('profiles'):
            raise ValueError('请明确选择成员和发布模式')
        request = parse_skill_action(action, params)
        return authoring._submit(owner, _expected_preview=expected, **request.arguments)
    if action == 'save' and 'candidate_job_id' in data:
        params = dict(data)
        job = text(params.pop('candidate_job_id'), '候选任务', 128)
        request = parse_skill_action(action, params)
        return authoring._save(owner, _adopt_job_id=job, **request.arguments)
    if action == 'jobs' and 'job_id' not in data:
        _fields(data, (), ('query', 'pending', 'cursor', 'limit'))
        return authoring.workbench.jobs_page(owner, **data)
    if action not in ('recipients', 'revision_page', 'revision_preview', 'release_preview') or (
            action == 'recipients' and not data):
        return authoring.dispatch(owner, action, data)
    required = ('draft_id', 'expected_revision')
    _fields(data, required, {'recipients': ('query','limit','cursor'), 'revision_page': ('before','target_revision'),
                             'revision_preview': ('target_revision',), 'release_preview': ('audience','profiles')}[action])
    with closing(authoring.store.connect()) as db:
        db.execute('BEGIN')
        draft = authoring._owned(db, owner, text(data['draft_id'], '草稿', 128), revision(data['expected_revision']))
        if action == 'recipients':
            return _recipients(db, owner, draft, data)
        if action == 'revision_page':
            return _revisions(db, draft, data)
        if action == 'revision_preview':
            _, bundle = authoring._bundle(db, draft['draft_id'], revision(data.get('target_revision')))
            return {'bundle': bundle}
        _, bundle = authoring._bundle(db, draft['draft_id'], draft['revision'])
        profiles, audience = data.get('profiles'), data.get('audience')
        if (not isinstance(profiles, list) or not profiles
                or any(not isinstance(p, str) or p not in bundle['manifest']['profiles'] for p in profiles)
                or len(profiles) != len(set(profiles))):
            raise ValueError('申请模式无效')
        if (not isinstance(audience, list) or not 1 <= len(audience) <= 100
                or any(not isinstance(s, str) or not s or len(s)>256 for s in audience)
                or len(audience) != len(set(audience))):
            raise ValueError('请明确选择 1 至 100 名成员')
        publication = db.execute('SELECT revision FROM skill_publications WHERE skill_id=?',
                                 (draft['skill_id'],)).fetchone()
        return release_preview(authoring.service, db, draft, bundle, profiles, audience,
                               _skill_assignments(db, draft['skill_id']), publication[0] if publication else 0)
