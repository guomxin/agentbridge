"""Read-only evidence/source acceptance under existing database grants."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys


def verify_comment(row, query, read):
    """Verify normalized fragments with the existing comments grant alone."""
    revision = row['source_revision_hash']
    assert row['source_url'].endswith(
        f"/{row['work_log_id']}?revision={row['log_revision_hash']}#comment-{row['id']}"
    )
    filters = {k: v for k, v in query.items() if k != 'after'}
    filters.update(comment_id=row['id'], log_id=row['work_log_id'], expected_revision=revision,
                   comment_scope=row['comment_scope'])
    digest = hashlib.sha256()
    offset = 0
    # A compact, complete row omits blank paragraphs. Request the exact
    # normalized slice at offset zero to verify its text revision too.
    page = row if 'text_offset' in row else None
    while True:
        if page is None:
            result = read({**filters, 'text_offset': offset})
            assert not result['has_more'] and len(result['rows']) == 1
            page = result['rows'][0]
        assert all(page[key] == row[key] for key in ('id', 'work_log_id', 'source_revision_hash'))
        assert page['text_offset'] == offset
        text = ''.join(part['text'] for part in page['passages'])
        digest.update(text.encode('utf-8'))
        offset += len(text)
        if page['next_text_offset'] is None:
            assert offset == page['total_text_chars'] and digest.hexdigest() == revision
            return
        assert text and offset == page['next_text_offset'] < page['total_text_chars']
        filters['comment_scope'] = page['comment_scope']
        page = None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--home', type=Path, required=True)
    parser.add_argument('--subject', required=True)
    parser.add_argument('--source-id', required=True)
    parser.add_argument('--date', required=True)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--candidate', type=Path)
    parser.add_argument('--max-chars', type=int, default=12000)
    parser.add_argument('--capability', choices=['database.logs.query', 'database.logs.content_analyze',
                                                 'database.comments.analyze'], default='database.logs.content_analyze')
    parser.add_argument('--department-id')
    parser.add_argument('--log-type', choices=['DAILY','WEEKLY'])
    args = parser.parse_args()
    if args.candidate:
        for name in ('content', 'evidence', 'independent'):
            key = 'agentbridge.database.' + name
            spec = importlib.util.spec_from_file_location(key, args.candidate / (name + '.py'))
            module = importlib.util.module_from_spec(spec)
            sys.modules[key] = module
            spec.loader.exec_module(module)
    from agentbridge.database.independent import IndependentDatabase
    from datetime import date, timedelta
    runtime = IndependentDatabase(args.home, original_base_url=args.base_url)
    from agentbridge.database.evidence import response_chars
    discovery = runtime.discover(args.subject)
    assert response_chars(discovery) < 14000
    detail = runtime.discover(args.subject, args.source_id, args.capability)
    assert response_chars(detail) < 14000
    comments = args.capability == 'database.comments.analyze'
    chars = []
    def read(arguments):
        result = runtime.execute(args.subject, args.capability, arguments, args.source_id)
        chars.append(response_chars({'status':'succeeded', **result}))
        assert chars[-1] <= args.max_chars
        assert len(result['analysis']['coverage_manifest']) == len(result['rows'])
        return result
    query = {'start_date': args.date, 'end_date_exclusive': str(date.fromisoformat(args.date)+timedelta(days=1)),
             'page_size': 200, 'max_chars': args.max_chars}
    if args.department_id:
        query.update(department_id=args.department_id, include_descendants=True)
    if args.log_type:
        query['log_type'] = args.log_type
    seen, pages, sources, fragmented = set(), 0, 0, 0
    while True:
        result = read(query)
        for row in result['rows']:
            assert row['id'] not in seen
            seen.add(row['id'])
            assert row['source_url'].startswith(args.base_url+'/database/logs/')
            if comments:
                verify_comment(row, query, read)
                fragmented += int(not row.get('content_complete', True))
                sources += 1
                continue
            original = runtime.read_original(args.subject, args.source_id, str(row['id']))
            assert original['revision'] == row['source_revision_hash'], 'Content changed during acceptance'
            paragraphs = {p['number']:p['text'].strip() for p in original['paragraphs'] if p['text'].strip()}
            if row.get('content_complete', True):
                assert [p['text'] for p in row['passages']] == list(paragraphs.values())
            else:
                while row['next_text_offset'] is not None:
                    row = read({'log_id':str(row['id']), 'max_chars':args.max_chars,
                        'text_offset':row['next_text_offset'], 'expected_revision':row['source_revision_hash']})['rows'][0]
            sources += 1
        pages += 1
        if not result['has_more']: break
        query['after'] = result['next_cursor']
        assert pages < 500
    assert len(seen) == result['total_matching'], 'Dataset changed during acceptance'
    verified = ({'comments':len(seen), 'comment_revisions_verified':sources, 'fragmented_comments':fragmented}
                if comments else {'logs':len(seen), 'originals_verified':sources})
    print(json.dumps({'status':'passed', 'capability':args.capability, 'budget':args.max_chars,
                      'discovery_chars':response_chars(discovery), 'schema_chars':response_chars(detail),
                      **verified, 'pages':pages, 'max_response_chars':max(chars),
                      'authorization':'existing_subject_grants', 'business_writes':0}))


if __name__ == '__main__':
    main()
