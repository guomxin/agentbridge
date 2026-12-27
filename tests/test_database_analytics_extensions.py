"""Tests for Batch 2 filters, analytics extensions, comments fallback, schema catalog, and free SQL."""
from __future__ import annotations

from datetime import date
import json
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from pglast import parse_sql

from agentbridge.database.content import add_evidence, compile_query
from agentbridge.database.evidence import prepare_evidence_page, response_chars, source_reference
from agentbridge.database.independent import CAPABILITIES, DatabaseRejected, IndependentDatabase, validate_sql
from agentbridge.database.registry import TAIHUA_SEMANTIC_CATALOG
from tests.database_fixtures import configured_source

WINDOW = {'start_date': '2026-10-01', 'end_date_exclusive': '2026-11-01'}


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


def _parse_pg(sql: str) -> None:
    tree = parse_sql(sql.replace('%s', 'NULL'))
    assert len(tree) == 1


class DatabaseAnalyticsExtensionTests(unittest.TestCase):
    def test_new_filters_compile_and_keep_query_analyze_parity(self):
        args = {
            **WINDOW,
            'user_ids': [1, '2', 2],
            'project_ids': [10, 20],
            'project_scope': 'assigned',
            'log_types': ['DAILY', 'WEEKLY'],
            'keyword': '发布',
            'exclude_keywords': ['草稿', '作废'],
            'has_comments': True,
        }
        q_plan = compile_query('database.logs.query', args)
        a_plan = compile_query('database.logs.analyze', args)
        _parse_pg(q_plan.statement)
        _parse_pg(a_plan.statement)
        self.assertEqual(q_plan.params, a_plan.params)
        self.assertIn('l.user_id = ANY(%s)', q_plan.statement)
        self.assertIn('l.project_id = ANY(%s)', q_plan.statement)
        self.assertIn('l.project_id IS NOT NULL', q_plan.statement)
        self.assertIn('l.type_code = ANY(%s)', q_plan.statement)
        self.assertIn('NOT (strpos(lower(l.content),lower(%s))>0)', q_plan.statement)
        self.assertIn('EXISTS (SELECT 1 FROM analysis.work_log_comments mc WHERE mc.work_log_id = l.id)', q_plan.statement)

        # Unassigned project scope works explicitly while project_id=None remains backward-compatible no-op.
        unassigned = compile_query('database.logs.query', {**WINDOW, 'project_scope': 'unassigned'})
        _parse_pg(unassigned.statement)
        self.assertIn('l.project_id IS NULL', unassigned.statement)

        # Conflicting or invalid filter combinations are rejected.
        for bad in (
            {'user_id': 1, 'user_ids': [2]},
            {'project_id': 1, 'project_ids': [2]},
            {'project_id': 1, 'project_scope': 'unassigned'},
            {'project_ids': [1], 'project_scope': 'unassigned'},
            {'log_type': 'DAILY', 'log_types': ['DAILY']},
            {'log_types': []},
            {'log_types': ['MONTHLY']},
            {'exclude_keywords': []},
            {'exclude_keywords': ['  ']},
            {'has_comments': 'yes'},
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, 'INVALID_DATABASE_ARGUMENTS'):
                compile_query('database.logs.query', {**WINDOW, **bad})

        # has_comments is not allowed on database.comments.analyze.
        with self.assertRaisesRegex(ValueError, 'INVALID_DATABASE_ARGUMENTS'):
            compile_query('database.comments.analyze', {**WINDOW, 'has_comments': True})

    def test_week_grouping_and_generic_sorting_top_n(self):
        plan = compile_query('database.logs.analyze', {
            **WINDOW,
            'group_by': 'week',
            'sort_by': 'registered_hours',
            'sort_order': 'desc',
            'top_n': 5,
        })
        _parse_pg(plan.statement)
        self.assertIn("date_trunc('week',l.log_date)::date", plan.statement)
        self.assertIn('ORDER BY registered_hours DESC, 1 ASC NULLS LAST LIMIT %s', plan.statement)
        self.assertEqual(plan.limit, 5)
        self.assertEqual(plan.params[-1], 5)

        for bad in (
            {'group_by': 'none', 'top_n': 5},
            {'group_by': 'project_hours_top10', 'sort_by': 'log_count'},
            {'group_by': 'project_hours_top10', 'top_n': 5},
            {'group_by': 'department', 'sort_by': 'hours_delta'},
            {'group_by': 'department', 'top_n': 201},
            {'group_by': 'department', 'sort_order': 'sideways'},
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, 'INVALID_DATABASE_ARGUMENTS'):
                compile_query('database.logs.analyze', {**WINDOW, **bad})

    def test_person_coverage_sql_and_semantics(self):
        # Unscoped person_coverage is rejected.
        with self.assertRaisesRegex(ValueError, 'INVALID_DATABASE_ARGUMENTS'):
            compile_query('database.logs.analyze', {**WINDOW, 'group_by': 'person_coverage'})
        with self.assertRaisesRegex(ValueError, 'INVALID_DATABASE_ARGUMENTS'):
            compile_query('database.logs.analyze', {
                **WINDOW,
                'department_id': 1,
                'group_by': 'person_coverage',
                'baseline_start_date': '2026-09-01',
                'baseline_end_date_exclusive': '2026-10-01',
            })

        plan = compile_query('database.logs.analyze', {
            **WINDOW,
            'department_ids': [1, 2],
            'include_descendants': True,
            'group_by': 'person_coverage',
        })
        _parse_pg(plan.statement)
        self.assertIn('scoped_users AS', plan.statement)
        self.assertIn('user_over_24h AS', plan.statement)
        self.assertIn('user_last_log AS', plan.statement)
        self.assertIn('u.status AS user_status', plan.statement)
        self.assertIn('ORDER BY has_logs ASC, registered_hours ASC, group_id ASC', plan.statement)
        # Never silently filters unknown u.status.
        self.assertNotIn('u.status = true', plan.statement.lower())
        self.assertNotIn('u.status=true', plan.statement.lower())

        # Execute with SQLite approximation to verify rows for zero-hour, >24h, and missing user.
        db = sqlite3.connect(':memory:')
        db.row_factory = sqlite3.Row
        db.executescript("""
            ATTACH ':memory:' AS analysis;
            CREATE TABLE analysis.departments (id INTEGER PRIMARY KEY, name TEXT, parent_id INTEGER);
            CREATE TABLE analysis.users (id INTEGER PRIMARY KEY, username TEXT, fullname TEXT, dept_id INTEGER, status INTEGER);
            CREATE TABLE analysis.work_logs (id INTEGER PRIMARY KEY, user_id INTEGER, log_date TEXT, type_code TEXT, project_id INTEGER, hours NUMERIC, content TEXT);
            INSERT INTO analysis.departments VALUES (1, '研发部', NULL), (2, '测试组', 1);
            INSERT INTO analysis.users VALUES (10, 'alice', 'Alice', 1, 1), (11, 'bob', 'Bob', 2, 0), (12, 'carol', 'Carol', 1, 1);
            INSERT INTO analysis.work_logs VALUES
                (1, 10, '2026-10-05', 'DAILY', 1, 15, '任务A'),
                (2, 10, '2026-10-05', 'DAILY', 1, 12, '任务B'),
                (3, 12, '2026-10-06', 'DAILY', NULL, 0, '零工时记录'),
                (4, 11, '2026-08-01', 'DAILY', NULL, 8, '历史记录');
        """)
        simple_plan = compile_query('database.logs.analyze', {
            **WINDOW,
            'user_ids': [10, 11, 12],
            'group_by': 'person_coverage',
        })
        _parse_pg(simple_plan.statement)
        # Adapt PG syntax to SQLite for behavioral verification.
        sql = simple_plan.statement.replace('%s', '?')
        sql = sql.replace('= ANY(?)', 'IN (SELECT value FROM json_each(?))')
        sql = sql.replace('count(DISTINCT (fl.user_id,fl.log_date)) FILTER (WHERE fl.id IS NOT NULL)',
                          'count(DISTINCT CASE WHEN fl.id IS NOT NULL THEN json_array(fl.user_id,fl.log_date) END)')
        params = [json.dumps(p) if isinstance(p, list) else (p.isoformat() if isinstance(p, date) else p) for p in simple_plan.params]
        rows = {r['group_id']: dict(r) for r in db.execute(sql, params).fetchall()}
        db.close()

        self.assertEqual(set(rows), {10, 11, 12})
        self.assertEqual((rows[11]['has_logs'], rows[11]['log_count'], rows[11]['last_log_date'], rows[11]['user_status']), (0, 0, '2026-08-01', 0))
        self.assertEqual((rows[10]['registered_hours'], rows[10]['over_24h_days'], rows[10]['logged_person_days']), (27, 1, 1))
        self.assertEqual((rows[12]['zero_hour_logs'], rows[12]['has_logs']), (1, 1))

    def test_generalized_dual_window_comparison(self):
        # Without baseline_end_date_exclusive, legacy 7-day rule stays enforced.
        with self.assertRaisesRegex(ValueError, 'INVALID_DATABASE_ARGUMENTS'):
            compile_query('database.logs.analyze', {
                'start_date': '2026-10-01',
                'end_date_exclusive': '2026-11-01',
                'baseline_start_date': '2026-09-01',
            })
        # baseline_end_date_exclusive without baseline_start_date is rejected.
        with self.assertRaisesRegex(ValueError, 'INVALID_DATABASE_ARGUMENTS'):
            compile_query('database.logs.analyze', {
                **WINDOW,
                'baseline_end_date_exclusive': '2026-10-01',
            })
        # Overall monthly comparison.
        overall = compile_query('database.logs.analyze', {
            'start_date': '2026-10-01',
            'end_date_exclusive': '2026-11-01',
            'baseline_start_date': '2026-09-01',
            'baseline_end_date_exclusive': '2026-10-01',
        })
        _parse_pg(overall.statement)
        self.assertIn('baseline_end_date_exclusive', overall.statement)

        # Grouped comparison by department with hours_delta sorting and top_n.
        grouped = compile_query('database.logs.analyze', {
            'start_date': '2026-10-01',
            'end_date_exclusive': '2026-11-01',
            'baseline_start_date': '2026-09-01',
            'baseline_end_date_exclusive': '2026-10-01',
            'group_by': 'department',
            'sort_by': 'hours_delta',
            'sort_order': 'desc',
            'top_n': 10,
        })
        _parse_pg(grouped.statement)
        self.assertIn('FULL OUTER JOIN', grouped.statement)
        self.assertIn('(b.group_id IS NULL) = (c.group_id IS NULL)', grouped.statement)
        self.assertIn('COALESCE(b.group_id, 0) = COALESCE(c.group_id, 0)', grouped.statement)
        self.assertIn('ORDER BY hours_delta DESC, group_id ASC NULLS LAST LIMIT %s', grouped.statement)

        # Invalid group_by for generalized comparison.
        for bad_group in ('day', 'week', 'month', 'project_hours_top10', 'person_coverage'):
            with self.subTest(bad_group=bad_group), self.assertRaisesRegex(ValueError, 'INVALID_DATABASE_ARGUMENTS'):
                compile_query('database.logs.analyze', {
                    'start_date': '2026-10-01',
                    'end_date_exclusive': '2026-11-01',
                    'baseline_start_date': '2026-09-01',
                    'baseline_end_date_exclusive': '2026-10-01',
                    'group_by': bad_group,
                })

    def test_comment_anchor_and_long_comment_fallback(self):
        ref = source_reference(
            'taihua_primary',
            {'id': 99, 'work_log_id': 42, 'fullname': '张三', 'log_date': '2026-10-01', 'log_content': '日志原文'},
            base_url='https://workspace.example',
        )
        self.assertTrue(ref['source_url'].endswith('#comment-99'))

        plan = compile_query('database.comments.analyze', {**WINDOW, 'max_chars': 4000})
        long_log = '关联日志背景。' * 600
        long_comment = '这是一条很长的评论内容。' * 300
        row = {
            'id': 99,
            'work_log_id': 42,
            'created_at': '2026-10-02 10:00:00',
            'log_date': '2026-10-01',
            'fullname': '张三',
            'commenter': '李四',
            'content': long_comment,
            'log_content': long_log,
        }
        result = add_evidence(
            {'source_id': 'taihua_primary', 'rows': [row], 'truncated': False},
            plan,
            1,
        )
        paged = prepare_evidence_page(result, plan, {'max_chars': 4000}, base_url='https://workspace.example')
        self.assertLessEqual(response_chars(paged), 4000)
        self.assertTrue(paged['rows'][0]['source_url'].endswith('#comment-99'))
        self.assertTrue(paged['rows'][0].get('log_context_truncated'))

    def test_schema_semantic_catalog_and_freshness(self):
        with tempfile.TemporaryDirectory() as home:
            configured_source(home)
            runtime = IndependentDatabase(home)
            runtime.grants.set('reader', ['database.schema'], source_id='taihua_primary')
            conn = MagicMock()
            conn.execute.return_value.fetchone.return_value = {
                'min_log_date': '2017-01-05', 'max_log_date': '2026-10-31', 'total_logs': 428826,
            }
            cur = conn.cursor.return_value.__enter__.return_value
            cur.description = [
                SimpleNamespace(name='table_schema'),
                SimpleNamespace(name='table_name'),
                SimpleNamespace(name='column_name'),
                SimpleNamespace(name='data_type'),
                SimpleNamespace(name='column_comment'),
            ]
            cur.fetchmany.side_effect = [
                [{'table_schema': 'analysis', 'table_name': 'work_logs', 'column_name': 'id', 'data_type': 'bigint', 'column_comment': '日志主键'}],
                [],
            ]
            with patch('agentbridge.database.sources.connect') as connect, patch('agentbridge.database.sources.check_role'):
                connect.return_value.__enter__.return_value = conn
                res = runtime.execute('reader', 'database.schema', {'include_freshness': True})
            self.assertEqual(res['semantic_catalog'], TAIHUA_SEMANTIC_CATALOG)
            self.assertEqual(res['freshness']['total_logs'], 428826)
            self.assertEqual(res['rows'][0]['column_comment'], '日志主键')

    def test_validate_sql_new_safe_functions_and_strpos_still_denied(self):
        for sql in (
            "SELECT to_char(log_date, 'YYYY-MM') FROM analysis.work_logs",
            "SELECT concat_ws('-', username, fullname) FROM analysis.users",
            "SELECT string_agg(name, ',') FROM analysis.projects",
            "SELECT replace(left(content, 20), 'a', 'b'), split_part(content, ' ', 1) FROM analysis.work_logs",
            "SELECT coalesce(hours, 0), greatest(hours, 0), least(hours, 24) FROM analysis.work_logs",
        ):
            with self.subTest(sql=sql):
                self.assertTrue(validate_sql(sql))
        with self.assertRaisesRegex(DatabaseRejected, 'DATABASE_FUNCTION_DENIED'):
            validate_sql("SELECT id FROM analysis.work_logs WHERE strpos(content, 'x') > 0")

    def test_discovery_payloads_stay_under_transport_limit(self):
        with tempfile.TemporaryDirectory() as home:
            configured_source(home)
            runtime = IndependentDatabase(home)
            runtime.grants.set('reader', list(CAPABILITIES), source_id='taihua_primary')
            for cap in (*CAPABILITIES, 'database.report.download'):
                detail = runtime.discover('reader', 'taihua_primary', cap)
                self.assertLess(response_chars(detail), 14000, cap)


if __name__ == '__main__':
    unittest.main()
