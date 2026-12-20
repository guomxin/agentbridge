"""Human-readable, authenticated source links and transport-sized evidence pages."""
import hashlib
import json
from urllib.parse import quote

from agentbridge.core.conversation_controls import enabled
from agentbridge.core.session_secrets import SessionSecretError, _default_protector
from agentbridge.database.content import plain_text, CONTENT_MODES, COMMENT_MODES, LOSSLESS


def response_chars(value):
    return len(json.dumps(value, ensure_ascii=False, default=str, indent=2).encode('utf-16-le')) // 2




def text_revision(content):
    return hashlib.sha256(plain_text(content).encode('utf-8')).hexdigest()


def source_reference(source_id, row, base_url=''):
    log_id = row.get('work_log_id', row['id'])
    revision = text_revision(row.get('content', ''))
    log_revision = text_revision(row.get('log_content', '')) if 'work_log_id' in row else revision
    path = f'/database/logs/{quote(source_id, safe="")}/{log_id}'
    anchor = f"#comment-{row['id']}" if 'work_log_id' in row else ''
    # The authenticated viewer always checks the associated log. Fragment
    # continuity, in contrast, checks the body of the individual comment.
    return {'source_url': base_url.rstrip('/') + path + '?revision=' + log_revision + anchor if base_url else None,
            'source_label': f"{row.get('fullname') or row.get('username') or '未署名'} · {row.get('log_date', '')} 日志",
            **({'log_revision_hash': log_revision} if anchor else {}),
            'source_revision_hash': revision}


def _context(plan, source, comment, revision, offset):
    return json.dumps(['database.comment-fragment.v1', plan.comment_scope, source, int(comment), revision, offset]).encode()


def verify_comment_scope(plan, source, arguments):
    """Check the exact authorization, filters and next offset before contacting the source."""
    from agentbridge.database.independent import DatabaseRejected

    if not plan.comments or 'expected_revision' not in arguments:
        return None
    if not enabled('comment-continuation'):
        raise DatabaseRejected('DATABASE_COMMENT_CONTINUATION_DISABLED')
    context = _context(plan, source, arguments['comment_id'], arguments['expected_revision'],
                       arguments.get('text_offset', 0))
    try:
        return _default_protector().unprotect(bytes.fromhex(arguments['comment_scope']), context=context)
    except (SessionSecretError, KeyError, ValueError):
        raise DatabaseRejected('DATABASE_COMMENT_SCOPE_CHANGED') from None


def _identity(row, departments, *, lossless):
    # Log content has a separate revision. Reparenting a comment, replacing
    # its author or changing the actual department tree invalidates the chain.
    keys = ('id', 'work_log_id', 'created_at', 'commenter_id', 'log_date', 'user_id')
    values = [departments, *(str(row.get(k)) for k in keys)]
    if lossless:
        values.extend([str(row.get('project_id')), row['log_revision_hash']])
    return hashlib.sha256(json.dumps(values).encode()).digest()


def prepare_evidence_page(result, plan, arguments, base_url=''):
    """Trim by serialized character budget; retain complete pagination metadata."""
    from agentbridge.database.independent import DatabaseRejected

    rows = result['rows']
    lossless = plan.evidence_format == LOSSLESS
    if lossless:
        result['evidence_format'] = LOSSLESS
    if plan.comments and 'comment_id' in arguments:
        if (not rows and 'expected_revision' in arguments) or (rows and (
                len(rows) != 1 or int(rows[0]['id']) != int(arguments['comment_id'])
                or ('log_id' in arguments and int(rows[0]['work_log_id']) != int(arguments['log_id'])))):
            raise DatabaseRejected('DATABASE_CONTENT_CHANGED')
    full_scope = result.get('resolved_department_scope')
    scope_fingerprint = hashlib.sha256(json.dumps(full_scope, sort_keys=True).encode()).hexdigest() if full_scope else None
    if not arguments.get('include_diagnostics', False):
        for key in ('executed_sql', 'columns', 'query_scope', 'notes'):
            result.pop(key, None)
        if full_scope and len(full_scope.get('departments', [])) > 20:
            result['resolved_department_scope'] = {k:v for k,v in full_scope.items() if k!='departments'}
            result['resolved_department_scope'].update(department_count=len(full_scope['departments']),
                fingerprint=scope_fingerprint, members_included=False,
                roots=[d for d in full_scope['departments'] if d['id'] in full_scope['root_ids']],
                detail_note='完整成员清单省略；可用目录逐级查看（独立请求非冻结快照），或按需 include_diagnostics=true。')
    expected_identity = verify_comment_scope(plan, result['source_id'], arguments)
    protector = _default_protector() if plan.comments and enabled('comment-continuation') else None
    def issue(row, offset):
        if protector is not None:
            context = _context(plan, result['source_id'], row['id'], row['source_revision_hash'], offset)
            identity = _identity(row, scope_fingerprint, lossless=lossless)
            row['comment_scope'] = protector.protect(identity, context=context).hex()

    selector = 'comment_id=该行 id（非 work_log_id）、该行最新的 comment_scope' if plan.comments else 'log_id=该行 id'
    result['analysis'] = {'status':'evidence_ready', 'mode':plan.mode or 'read', 'performed_by':'calling_agent',
        'instructions':[(COMMENT_MODES if plan.comments else CONTENT_MODES).get(plan.mode, '返回原始正文证据；需要业务归纳时按当前适用的业务助手执行。'),
                        f'记录按 next_cursor 读至 has_more=false。长正文保留来源、日期、模式和筛选，移除 after，传 {selector}、text_offset=next_text_offset、expected_revision=source_revision_hash 续读至 next_text_offset=null，连续合并后才算全文。']}
    if plan.comments:
        result['analysis']['instructions'].append('source_revision_hash 对应评论正文。链接按 log_revision_hash 核对关联日志并定位评论。收到不等于完成。')
    texts = {str(row['id']): plain_text(row.get('content', '')) for row in rows}
    for row in rows:
        row.update(source_reference(result['source_id'], row, base_url))
        if arguments.get('expected_revision') and arguments['expected_revision'] != row['source_revision_hash']:
            raise DatabaseRejected('DATABASE_CONTENT_CHANGED')
        if expected_identity is not None and _identity(row, scope_fingerprint, lossless=lossless) != expected_identity:
            raise DatabaseRejected('DATABASE_COMMENT_SCOPE_CHANGED')
        # A compact, complete row may be re-read verbatim at offset zero.
        issue(row, 0)
        if lossless and plan.comments:
            # Preserve the parent revision for scope checks, never its body.
            for key in ('log_content', 'log_plain_text', 'log_matches'):
                row.pop(key, None)
        if plan.evidence_format == 'compact':
            # Paragraphs carry the text once; raw/full text remains in the source viewer.
            if not row.get('passages'):
                row['passages'] = [{'evidence_id':row['evidence_id']+f':paragraph:{i}', 'text':line.strip()}
                                   for i,line in enumerate(texts[str(row['id'])].split('\n'),1) if line.strip()]
            row.pop('content', None)
            row.pop('plain_text', None)
            row.pop('matches', None)
            if plan.comments:
                row.pop('log_content', None)  # log_plain_text remains for comment context.
    def manifest():
        if 'analysis' in result:
            result['analysis']['coverage_manifest'] = [
                {'evidence_id': row['evidence_id'],
                 'paragraph_count': len(row.get('passages', [])),
                 'content_complete': row.get('content_complete', True)} for row in rows]
    def size():
        manifest()
        return response_chars(result) + 64  # Reserve the MCP success envelope.
    def fragment(row, offset, length):
        text = texts[str(row['id'])]
        end = min(len(text), offset + length)
        passages = []
        number = text.count('\n', 0, offset) + 1
        lines = text[offset:end].split('\n')
        for i, line in enumerate(lines, number):
            # Keep blank lines and boundary whitespace for byte-exact comment
            # reassembly. Log fragments retain their original paragraph shape.
            if (lossless or plan.comments) and i < number + len(lines) - 1:
                line += '\n'
            if line and (lossless or plan.comments or line.strip()):
                passages.append({'evidence_id': row['evidence_id'] + f':paragraph:{i}', 'text': line})
        row['passages'] = passages
        row.pop('content', None)
        row.pop('plain_text', None)
        row.pop('matches', None)
        row['text_offset'] = offset
        row['next_text_offset'] = end if end < len(text) else None
        if plan.comments and end < len(text):
            if protector is None:
                raise DatabaseRejected('DATABASE_COMMENT_CONTINUATION_DISABLED')
            issue(row, end)
        row['content_complete'] = offset == 0 and end == len(text)
        row['total_text_chars'] = len(text)
    if lossless and 'text_offset' not in arguments:
        for row in rows:
            fragment(row, 0, len(texts[str(row['id'])]))
    if 'text_offset' in arguments and rows:
        offset = arguments['text_offset']
        if offset > len(texts[str(rows[0]['id'])]):
            raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS')
        fragment(rows[0], offset, 2000)
    def metadata():
        result['returned'] = len(rows)
        if rows and result['has_more']:
            last = rows[-1]
            cursor = {'date': str(last[plan.cursor_column]), 'id': str(last['id']), 'scope': plan.scope}
            if plan.include_descendants:
                cursor['department_scope'] = scope_fingerprint
            result['next_cursor'] = cursor
        result['content_complete'] = all(row.get('content_complete', True) for row in rows)
        if arguments.get('include_diagnostics', False):
            result['columns'] = list(rows[0]) if rows else result.get('columns', [])
    metadata()
    while len(rows) > 1 and size() > plan.max_chars:
        rows.pop()
        result['has_more'] = result['truncated'] = True
        metadata()
    if rows and size() > plan.max_chars and plan.comments:
        # Full-format rows can contain the associated log twice. Even after
        # shrinking the context, the raw duplicate would defeat the budget.
        if rows[0].pop('log_content', None) or rows[0].get('log_matches'):
            rows[0].pop('log_matches', None)
            rows[0]['log_context_truncated'] = True
        context_text = rows[0].get('log_plain_text')
        if isinstance(context_text, str) and context_text:
            ctx_len = len(context_text) // 2
            while ctx_len >= 0:
                rows[0]['log_plain_text'] = context_text[:ctx_len] if ctx_len >= 200 else ''
                rows[0]['log_context_truncated'] = True
                if size() <= plan.max_chars or ctx_len < 200:
                    break
                ctx_len //= 2
    if rows and size() > plan.max_chars:
        length = min(2000, len(texts[str(rows[0]['id'])]))
        while length > 0:
            fragment(rows[0], arguments.get('text_offset', 0), length)
            metadata()
            if size() <= plan.max_chars:
                break
            length //= 2
    if size() > plan.max_chars:
        needed = size()
        can_retry = needed <= 14000 or arguments.get('include_diagnostics', False)
        raise DatabaseRejected('DATABASE_EVIDENCE_TOO_LARGE', recovery={
            'action':'adjust_transport' if can_retry else 'capacity_limit', 'retry_same_request':False,
            'requested_max_chars':plan.max_chars, 'minimum_current_response_chars':needed,
            'arguments_patch':{'max_chars':min(14000,max(12000,needed)), 'include_diagnostics':False} if can_retry else {},
            'preserve_filters':True,
            'instruction':'保留来源、能力、筛选与游标，合并 arguments_patch 后重试；不反复缩小 page_size，不改业务范围，不切自由 SQL。' if can_retry else
                          '最小响应仍超上限，本次没有完成读取；需改进传输或由用户明确调整需求，不自动缩小范围。'})
    return result
