"""Tests for Batch 4: original viewer comments, enriched directory, and expanded CSV exports."""
from __future__ import annotations

import base64
import csv
from datetime import datetime, timezone
import io
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from agentbridge.database.independent import DatabaseRejected, IndependentDatabase
from agentbridge.database.reports import Reports
from tests.database_fixtures import configured_source


def _healthy_role():
    return {
        'readonly': True,
        'repeatable': True,
        'default_readonly': True,
        'privileged': False,
        'writable': False,
        'sequence_update': False,
        'sequence_usage': False,
        'temp': False,
    }


class DatabaseClosureTests(unittest.TestCase):
    def test_original_viewer_comments_permission_gated_and_sanitized(self):
        with tempfile.TemporaryDirectory() as home:
            configured_source(home)
            runtime = IndependentDatabase(home)
            runtime.grants.set('reader', ['database.logs.query'], source_id='taihua_primary')

            conn = MagicMock()
            cursor = conn.cursor.return_value.__enter__.return_value
            cursor.description = [
                SimpleNamespace(name=n)
                for n in ('id', 'log_date', 'type_code', 'fullname', 'current_department', 'project', 'hours', 'content')
            ]
            row = {
                'id': 42,
                'log_date': '2026-10-01',
                'type_code': 'DAILY',
                'fullname': '张三',
                'current_department': '研发部',
                'project': '核心平台',
                'hours': 6.5,
                'content': '<p>完成联调</p>',
            }

            # Without database.comments.analyze: comments are NOT fetched or returned.
            cursor.fetchmany.side_effect = [[row], []]
            with patch('agentbridge.database.sources.connect') as connect, patch('agentbridge.database.sources.check_role'):
                connect.return_value.__enter__.return_value = conn
                res_no_comments = runtime.read_original('reader', 'taihua_primary', '42')
            self.assertFalse(res_no_comments['comments_visible'])
            self.assertEqual(res_no_comments['comments'], [])
            self.assertEqual(res_no_comments['project'], '核心平台')
            self.assertEqual(res_no_comments['hours'], 6.5)
            # No comment query executed when permission missing.
            self.assertFalse(any('work_log_comments' in str(c.args[0]) for c in conn.execute.call_args_list if c.args))

            # With database.comments.analyze: comments fetched in same transaction and HTML sanitized.
            runtime.grants.set('reader', ['database.logs.query', 'database.comments.analyze'], source_id='taihua_primary')
            comment_rows = [{
                'id': 99,
                'created_at': '2026-10-02 09:30:00',
                'commenter_id': 7,
                'commenter_username': 'lisi',
                'commenter': '李四',
                'content': '<p>请补充回归结果</p><script>alert(1)</script>',
            }]
            conn.execute.side_effect = lambda sql, *a: MagicMock(
                fetchall=lambda: comment_rows if 'work_log_comments' in sql else [],
                fetchone=lambda: {'total_matching': 1} if 'total_matching' in sql else _healthy_role(),
            )
            cursor.fetchmany.side_effect = [[row], []]
            with patch('agentbridge.database.sources.connect') as connect, patch('agentbridge.database.sources.check_role'):
                connect.return_value.__enter__.return_value = conn
                res_with_comments = runtime.read_original('reader', 'taihua_primary', '42')
            self.assertTrue(res_with_comments['comments_visible'])
            self.assertEqual(len(res_with_comments['comments']), 1)
            self.assertEqual(res_with_comments['comments'][0]['id'], '99')
            self.assertEqual(res_with_comments['comments'][0]['author'], '李四')
            self.assertNotIn('alert(1)', res_with_comments['comments'][0]['text'])
            self.assertIn('请补充回归结果', res_with_comments['comments'][0]['text'])

    def test_directory_users_dept_filter_and_departments_parent_name(self):
        with tempfile.TemporaryDirectory() as home:
            configured_source(home)
            runtime = IndependentDatabase(home)
            runtime.grants.set('reader', ['database.directory'], source_id='taihua_primary')

            # Invalid combinations rejected.
            for bad in (
                {'entity': 'projects', 'dept_id': 1},
                {'entity': 'departments', 'dept_id': 1},
                {'entity': 'users', 'include_descendants': True},
                {'entity': 'departments', 'include_descendants': True},
            ):
                with self.subTest(bad=bad), self.assertRaisesRegex(DatabaseRejected, 'INVALID_DATABASE_ARGUMENTS'):
                    runtime.execute('reader', 'database.directory', bad)

            # Users filtered by dept_id with include_descendants=True.
            conn = MagicMock()
            def exec_user(sql, *a):
                if 'information_schema.columns' in sql:
                    return MagicMock(fetchone=lambda: {'available': True})
                if 'selected_departments' in sql:
                    return MagicMock(fetchall=lambda: [{'id': 10, 'name': '研发部'}, {'id': 11, 'name': '测试组'}])
                if 'FROM analysis.departments WHERE id = ANY' in sql:
                    return MagicMock(fetchall=lambda: [{'id': 10}])
                return MagicMock(fetchone=lambda: _healthy_role())
            conn.execute.side_effect = exec_user
            cur = conn.cursor.return_value.__enter__.return_value
            cur.description = [
                SimpleNamespace(name=n) for n in ('id', 'username', 'fullname', 'dept_id', 'department_name', 'status')
            ]
            cur.fetchmany.side_effect = [
                [{'id': 1, 'username': 'alice', 'fullname': 'Alice', 'dept_id': 11, 'department_name': '测试组', 'status': True}],
                [],
            ]
            with patch('agentbridge.database.sources.connect') as connect, patch('agentbridge.database.sources.check_role'):
                connect.return_value.__enter__.return_value = conn
                res = runtime.execute('reader', 'database.directory', {
                    'entity': 'users', 'dept_id': '10', 'include_descendants': True,
                })
            self.assertEqual(res['rows'][0]['department_name'], '测试组')
            self.assertEqual(res['resolved_department_scope']['root_ids'], ['10'])
            self.assertIn('WITH RECURSIVE selected_departments', cur.execute.call_args.args[0])

            # Departments include parent_name when parent_id exists.
            conn2 = MagicMock()
            conn2.execute.side_effect = lambda sql, *a: MagicMock(
                fetchone=lambda: {'available': True} if 'information_schema.columns' in sql else _healthy_role()
            )
            cur2 = conn2.cursor.return_value.__enter__.return_value
            cur2.description = [
                SimpleNamespace(name=n) for n in ('id', 'name', 'parent_id', 'parent_name', 'status')
            ]
            cur2.fetchmany.side_effect = [
                [{'id': 11, 'name': '测试组', 'parent_id': 10, 'parent_name': '研发部', 'status': True}],
                [],
            ]
            with patch('agentbridge.database.sources.connect') as connect, patch('agentbridge.database.sources.check_role'):
                connect.return_value.__enter__.return_value = conn2
                dept_res = runtime.execute('reader', 'database.directory', {'entity': 'departments', 'keyword': '测试'})
            self.assertEqual(dept_res['rows'][0]['parent_name'], '研发部')
            self.assertIn('pd.name AS parent_name', cur2.execute.call_args.args[0])

    def test_expanded_csv_exports_for_directory_and_comments(self):
        with tempfile.TemporaryDirectory() as home:
            configured_source(home)
            runtime = IndependentDatabase(home)
            runtime.grants.set(
                'reader',
                ['database.directory', 'database.comments.analyze', 'database.report.export'],
                source_id='taihua_primary',
            )
            reports = Reports(runtime)

            # Reject pagination key after_id on export.
            with self.assertRaisesRegex(DatabaseRejected, 'DATABASE_EXPORT_FILTERS_ONLY'):
                reports.export('reader', 'taihua_primary', {
                    'query_capability': 'database.directory',
                    'query_arguments': {'entity': 'users', 'after_id': '10'},
                    'request_key': 'bad-dir-export',
                })

            for cap, qargs, sample_cols, sample_rows in (
                ('database.directory', {'entity': 'users', 'keyword': 'alice'}, ['id', 'username', 'department_name'], [{'id': '1', 'username': 'alice', 'department_name': '研发部'}]),
                ('database.comments.analyze', {'start_date': '2026-10-01', 'end_date_exclusive': '2026-10-02'}, ['id', 'commenter', 'content'], [{'id': '99', 'commenter': '李四', 'content': '请跟进'}]),
            ):
                with self.subTest(cap=cap):
                    fake_result = {
                        'columns': sample_cols,
                        'rows': sample_rows,
                        'queried_at': datetime.now(timezone.utc).isoformat(),
                        'sql_sha256': 'fp-' + cap,
                    }
                    with patch.object(runtime, '_execute', return_value=fake_result):
                        exported = reports.export('reader', 'taihua_primary', {
                            'query_capability': cap,
                            'query_arguments': qargs,
                            'request_key': 'exp-' + cap,
                        })
                    dl = reports.download('reader', 'taihua_primary', {'report_id': exported['report_id']})
                    text = base64.b64decode(dl['file']['content_base64']).decode('utf-8-sig')
                    parsed = list(csv.DictReader(io.StringIO(text)))
                    self.assertEqual(len(parsed), 1)
                    self.assertEqual(parsed[0][sample_cols[1]], sample_rows[0][sample_cols[1]])


if __name__ == '__main__':
    unittest.main()
