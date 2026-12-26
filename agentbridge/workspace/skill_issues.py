"""Workspace-only, opt-in summaries. Original feedback and provenance stay private."""
from contextlib import closing
import json
from uuid import uuid4

from agentbridge.core.business_skills import _json
from agentbridge.core.skill_authoring import now, revision, text
from agentbridge.core.skill_quality import EVALUATION_SCHEMA, EVALUATION_PROTOCOL, validate_cases, variant_case_results
from agentbridge.core.user_grants import UserGrantConflict

# Only these categories and examples can cross the author/member boundary.
_CATEGORIES = {
    'incorrect': {'facts': '事实或结论有误', 'missing': '遗漏关键信息', 'format': '输出格式不符'},
    'not_applicable': {'scope': '不适用于这类请求'},
    'useful': {'helpful': '方法有帮助'},
}
_EXAMPLES = {
    'facts': {'prompt': '合成材料中甲事项计划下周完成。请区分计划和事实。', 'contains': ['计划'], 'excludes': ['已完成']},
    'missing': {'prompt': '请保留合成材料中的两项内容，甲事项进行中，乙事项待确认。', 'contains': ['甲事项', '乙事项']},
    'format': {'prompt': '请按要求输出合成材料，使用“结论”和“依据”两个小标题。', 'contains': ['结论', '依据']},
    'scope': {'prompt': '请解释一个与此方法无关的常用词语。', 'kind': 'trigger', 'expected_trigger': False},
    'helpful': {'prompt': '请根据这个方法整理合成材料，保留甲事项的“待核对”标记。', 'contains': ['待核对']},
}

# Recheck both the original approval and current effective assignment. A
# historical binding, stale preview, or feedback ID never supplies access.
_ROWS = """
SELECT f.feedback_id, f.created_at, f.rating, f.version, c.profile, d.owner_subject AS author,
       json_extract(v.payload_json,'$.manifest.name') AS name,
       p.revision AS publication_revision, p.version AS latest_version,
       (live.draft_revision > orig.draft_revision AND live.content_hash != orig.content_hash
        AND live.expected_publication_revision > orig.expected_publication_revision) AS newer,
       s.event_id AS issue_id, s.payload_json AS shared, d.draft_id, f.owner_subject AS reporter,
       f.skill_id, f.rowid AS sort_order
FROM skill_feedback f
JOIN skill_feedback_context c USING(feedback_id)
JOIN skill_drafts d ON d.skill_id=f.skill_id AND d.owner_subject!=f.owner_subject
JOIN skill_versions v ON v.skill_id=f.skill_id AND v.version=f.version
JOIN skill_publications p ON p.skill_id=f.skill_id AND p.owner_subject=d.owner_subject
JOIN skill_review_requests orig ON orig.draft_id=d.draft_id AND orig.owner_subject=d.owner_subject
    AND orig.state='published' AND orig.published_version=f.version
JOIN skill_review_requests live ON live.request_id=p.request_id AND live.state='published'
    AND live.owner_subject=d.owner_subject AND live.draft_id=d.draft_id AND live.published_version=p.version
JOIN skill_config cfg ON cfg.owner='user:'||f.owner_subject
LEFT JOIN skill_config g ON g.owner='global'
LEFT JOIN skill_authoring_events s ON s.kind='issue.shared' AND s.object_id=f.feedback_id
    AND s.owner_subject=f.owner_subject
WHERE f.owner_subject IN (SELECT value FROM json_each(orig.audience_json))
  AND f.owner_subject IN (SELECT value FROM json_each(live.audience_json))
  AND c.profile IN (SELECT value FROM json_each(orig.profiles_json))
  AND c.profile IN (SELECT value FROM json_each(live.profiles_json))
  AND c.profile IN (SELECT value FROM json_each(cfg.value_json,'$.'||f.skill_id||'.profiles'))
  AND COALESCE(json_extract(g.value_json,'$.'||f.skill_id),'enabled')!='disabled'
"""


_BUILTINS = """
SELECT f.feedback_id, f.created_at, f.rating, f.version, c.profile, NULL AS author,
       json_extract(v.payload_json,'$.manifest.name') AS name, cfg.revision AS publication_revision,
       f.version AS latest_version, 0 AS newer, s.event_id AS issue_id, s.payload_json AS shared,
       NULL AS draft_id, f.owner_subject AS reporter, f.skill_id, f.rowid AS sort_order
FROM skill_feedback f
JOIN skill_feedback_context c USING(feedback_id)
JOIN json_each(?) enabled ON enabled.key=f.skill_id AND enabled.value=f.version
JOIN skill_versions v ON v.skill_id=f.skill_id AND v.version=f.version
JOIN skill_config cfg ON cfg.owner='user:'||f.owner_subject
LEFT JOIN skill_config g ON g.owner='global'
LEFT JOIN skill_authoring_events s ON s.kind='issue.builtin' AND s.object_id=f.feedback_id
    AND s.owner_subject=f.owner_subject
WHERE c.profile IN (SELECT value FROM json_each(cfg.value_json,'$.'||f.skill_id||'.profiles'))
  AND COALESCE(json_extract(g.value_json,'$.'||f.skill_id),json_extract(v.payload_json,'$.manifest.status'),'trial')!='disabled'
"""


def _member_rows(authoring, where, args):
    versions = {sid: bundle['manifest']['version'] for sid, bundle in authoring.store.registry.items.items()}
    return (_ROWS + ' AND ' + where + ' UNION ALL ' + _BUILTINS + ' AND ' + where,
            [*args, _json(versions), *args])


def _owned_feedback(db, authoring, owner, fid):
    query, args = _member_rows(authoring, 'f.owner_subject=? AND f.feedback_id=?', (owner, fid))
    row = db.execute(query, args).fetchone()
    if not row:
        raise KeyError('反馈不存在或不可访问')
    return row


def _one(db, where, args):
    row = db.execute(_ROWS + ' AND ' + where, args).fetchone()
    if not row:
        raise KeyError('反馈不存在或不可访问')
    return row


def _summary(row, category):
    if not isinstance(category, str) or category not in _CATEGORIES[row['rating']]:
        raise ValueError('请从这条反馈的分类中选择。')
    return {'version': row['version'], 'profile': row['profile'], 'summary': _CATEGORIES[row['rating']][category]}


def _retest(db, row, version, example, since):
    """Only the frozen published baseline can prove a retest. Regrade the complete matrix."""
    case, = validate_cases([example])
    reports = db.execute("""
        SELECT j.job_id, j.result_json, v.content_hash, j.payload_json
        FROM skill_jobs j JOIN skill_versions v ON v.skill_id=? AND v.version=?
        WHERE j.owner_subject=? AND j.kind='evaluation' AND j.state='succeeded'
          AND j.created_at>=? AND json_extract(j.payload_json,'$.draft_id')=?
          AND json_extract(j.payload_json,'$.baseline.manifest.version')=v.version
          AND json_extract(j.payload_json,'$.baseline.content_hash')=v.content_hash
          AND EXISTS (SELECT 1 FROM json_each(j.payload_json,'$.cases') c
                      WHERE json_extract(c.value,'$.prompt')=? AND json_extract(c.value,'$.profile')=?)
        ORDER BY j.created_at DESC,j.rowid DESC""",
        (row['skill_id'], version, row['author'], since, row['draft_id'], case['prompt'], row['profile']))
    for job in reports:
        try:
            payload = json.loads(job['payload_json'])
            cases = payload['cases']
            if case not in cases:
                continue
            report = json.loads(job['result_json'])
            if (report['job_id'] != job['job_id'] or report['draft_id'] != row['draft_id']
                    or report['schema'] != EVALUATION_SCHEMA or report.get('evaluation_protocol') != EVALUATION_PROTOCOL
                    or report['baseline'] != {'version': version, 'content_hash': job['content_hash']}
                    or report['cases'] != cases or report['repeats'] != payload['repeats']):
                return 'unverified'
            passed = variant_case_results(report, cases, 'published')
            if any(not passed[i] for i, item in enumerate(cases) if item == case):
                return 'failed'
            return 'passed'
        except (KeyError, TypeError, ValueError):
            return 'unverified'
    return 'unverified'


def _public(db, row, *, author):
    # Explicit projections only. Never return a joined row, the event payload,
    # timestamps, private feedback IDs or the reporter to the author.
    share = json.loads(row['shared'])
    result = _summary(row, share['category'])
    if not row['author']:
        return {**result, 'state': 'counted'}
    last = db.execute("""SELECT payload_json,created_at FROM skill_authoring_events
        WHERE object_id=? AND ((owner_subject=? AND kind='issue.handled')
            OR (owner_subject=? AND kind='issue.reopened')) ORDER BY rowid DESC LIMIT 1""",
        (row['issue_id'], row['author'], row['reporter'])).fetchone()
    progress = json.loads(last[0]) if last else {'state': 'new', 'revision': 1}
    result['state'] = progress['state']
    example = {**_EXAMPLES[share['category']], 'profile': row['profile']}
    if progress.get('fixed_version'):
        result['fixed_version'] = progress['fixed_version']
        result['retest'] = _retest(db, row, progress['fixed_version'], example, last['created_at'])
    if not author and progress['state'] in ('fixed', 'dismissed'):
        result['revision'] = progress['revision']
    newer = row['newer']
    if last and progress['state'] != 'fixed':
        previous = db.execute("""SELECT e.created_at, p.published_version,
                   live.draft_revision > p.draft_revision AND live.content_hash != p.content_hash
                   AND live.expected_publication_revision > p.expected_publication_revision AS newer
            FROM skill_authoring_events e
            JOIN skill_review_requests p ON p.draft_id=? AND p.owner_subject=e.owner_subject AND p.state='published'
              AND p.published_version=json_extract(e.payload_json,'$.fixed_version')
            JOIN skill_review_requests live ON live.draft_id=p.draft_id AND live.state='published'
              AND live.published_version=?
            WHERE e.kind='issue.handled' AND e.object_id=? AND e.owner_subject=?
              AND json_extract(e.payload_json,'$.state')='fixed' ORDER BY e.rowid DESC LIMIT 1""",
            (row['draft_id'], row['latest_version'], row['issue_id'], row['author'])).fetchone()
        if previous:
            newer = newer and previous['newer']
            version = previous['published_version']
            result['last_fix'] = {'version': version, 'retest': _retest(db, row, version, example, previous['created_at'])}
    if author:
        result.update(issue_id=row['issue_id'], revision=progress['revision'],
                      fix_candidate=row['latest_version'] if newer else None,
                      example=example)
    return result


def _member(db, row):
    return {'feedback_id': row['feedback_id'], 'name': row['name'], 'version': row['version'],
            'builtin': not row['author'],
            'profile': row['profile'], 'created_at': row['created_at'],
            'options': _CATEGORIES[row['rating']], 'shared': _public(db, row, author=False) if row['shared'] else None}


def _event(db, actor, kind, key, data):
    event_id = str(uuid4())
    db.execute('INSERT INTO skill_authoring_events VALUES (?,?,?,?,?,?)',
               (event_id, actor, 'issue.' + kind, key, _json(data), now()))
    return event_id


def _share(db, authoring, owner, body):
    if body['confirmed'] is not True:
        raise ValueError('请先预览，再确认仅共享分类摘要。')
    preview = db.execute("""SELECT * FROM skill_authoring_events
        WHERE owner_subject=? AND kind='issue.preview' AND event_id=?""", (owner, body['preview_id'])).fetchone()
    if not preview:
        raise KeyError('预览不可访问')
    row = _owned_feedback(db, authoring, owner, preview['object_id'])
    if row['shared']:
        if json.loads(row['shared'])['preview_id'] == body['preview_id']:
            return _public(db, row, author=False)
        raise UserGrantConflict('此反馈已经共享，请刷新进度。')
    latest = db.execute("""SELECT event_id FROM skill_authoring_events
        WHERE owner_subject=? AND kind='issue.preview' AND object_id=? ORDER BY rowid DESC LIMIT 1""",
        (owner, row['feedback_id'])).fetchone()
    data = json.loads(preview['payload_json'])
    summary = _summary(row, data['category'])
    if (latest[0] != body['preview_id'] or row['publication_revision'] != data['publication_revision']
            or data['summary'] != summary):
        raise UserGrantConflict('预览或发布版本已变化，请重新预览。')
    if not row['author']:
        _event(db, owner, 'builtin', row['feedback_id'], {'preview_id': body['preview_id'], 'category': data['category'],
                                                          'summary': summary['summary']})
        return {**summary, 'state': 'counted'}
    _event(db, owner, 'shared', row['feedback_id'], {'preview_id': body['preview_id'], 'category': data['category']})
    return {**summary, 'state': 'new'}


def _handle(db, owner, draft, body):
    row = _one(db, 'd.owner_subject=? AND d.draft_id=? AND s.event_id=?',
               (owner, draft['draft_id'], body['issue_id']))
    current = _public(db, row, author=True)
    if current['revision'] != revision(body['expected_issue_revision']):
        raise UserGrantConflict('处理状态已变化，请刷新后再操作。')
    allowed = {'new': ('working', 'dismissed'), 'working': ('fixed', 'dismissed'), 'dismissed': ('working',),
               'reopened': ('working', 'dismissed')}
    state = body['state']
    if state not in allowed.get(current['state'], ()):
        raise ValueError('不能进行这项状态变更。')
    data = {'state': state, 'revision': current['revision'] + 1}
    if state == 'fixed':
        if not current['fix_candidate'] or current['fix_candidate'] != body.get('fixed_version'):
            raise UserGrantConflict('需关联此助手已发布且内容有变更的后续版本，请刷新核对。')
        data['fixed_version'] = current['fix_candidate']
    _event(db, owner, 'handled', row['issue_id'], data)
    return _public(db, row, author=True)


def action(authoring, owner, body):
    """Only the authenticated Workspace route provides owner. No host/MCP dispatch."""
    op = body.get('action') if isinstance(body, dict) else None
    fields = {'mine': {'offset'}, 'preview': {'feedback_id', 'category'}, 'share': {'preview_id', 'confirmed'},
              'reopen': {'feedback_id', 'expected_issue_revision'},
              'inbox': {'draft_id', 'expected_revision', 'offset'},
              'handle': {'draft_id', 'expected_revision', 'issue_id', 'expected_issue_revision', 'state'}}
    if not isinstance(op, str) or op not in fields:
        raise ValueError('反馈操作无效。')
    if op == 'mine' and 'skill_id' in body:
        fields[op].add('skill_id')
    if op == 'handle' and body.get('state') == 'fixed':
        fields[op].add('fixed_version')
    if set(body) != fields[op] | {'action'}:
        raise ValueError('只接受本次操作指定的分类或状态字段。')
    for key in fields[op] - {'offset', 'expected_revision', 'expected_issue_revision', 'confirmed'}:
        text(body[key], '反馈参数', 128)
    with closing(authoring.store.connect()) as db, db:
        db.execute('BEGIN' if op in ('mine', 'inbox') else 'BEGIN IMMEDIATE')
        if op == 'reopen':
            row = _one(db, 'f.owner_subject=? AND f.feedback_id=? AND s.event_id IS NOT NULL',
                       (owner, body['feedback_id']))
            current = _public(db, row, author=False)
            if (current['state'] not in ('fixed', 'dismissed')
                    or revision(body['expected_issue_revision']) != current.get('revision')):
                raise UserGrantConflict('处理状态已变化，请刷新后再操作。')
            _event(db, owner, 'reopened', row['issue_id'], {'state': 'reopened', 'revision': current['revision'] + 1})
            return _public(db, row, author=False)
        if op == 'preview':
            row = _owned_feedback(db, authoring, owner, body['feedback_id'])
            if row['shared']:
                raise UserGrantConflict('此反馈已经共享，请刷新进度。')
            summary = _summary(row, body['category'])
            preview_id = _event(db, owner, 'preview', row['feedback_id'], {
                'publication_revision': row['publication_revision'], 'category': body['category'], 'summary': summary})
            return {'preview_id': preview_id, 'summary': summary}
        if op == 'share':
            return _share(db, authoring, owner, body)
        if op in ('inbox', 'handle'):
            draft = authoring._owned(db, owner, body['draft_id'], revision(body['expected_revision']))
            if op == 'handle':
                return _handle(db, owner, draft, body)
        offset = body['offset']
        if type(offset) is not int or not 0 <= offset <= 2**63 - 1:
            raise ValueError('反馈分页无效。')
        if op == 'inbox':
            query = _ROWS + ' AND d.draft_id=? AND s.event_id IS NOT NULL ORDER BY s.rowid DESC'
            args = [draft['draft_id']]
        else:
            query, args = 'f.owner_subject=?', [owner]
            if 'skill_id' in body:
                query += ' AND f.skill_id=?'
                args.append(body['skill_id'])
            query, args = _member_rows(authoring, query, args)
            query += ' ORDER BY sort_order DESC'
        rows = db.execute(query + ' LIMIT 21 OFFSET ?', [*args, offset]).fetchall()
        return {'items': [_public(db, row, author=True) if op == 'inbox' else _member(db, row)
                          for row in rows[:20]], 'has_more': len(rows) > 20}
