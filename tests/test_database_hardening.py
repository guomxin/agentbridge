"""Tests for Batch 1 database registry, connection reuse, error classification, and hardening."""
from __future__ import annotations

from datetime import datetime, timezone
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import psycopg
from psycopg import errors as pg_errors

from agentbridge.core import sqlite_pool
from agentbridge.database import registry
from agentbridge.database import sources as sources_mod
from agentbridge.database.independent import DatabaseRejected, IndependentDatabase, rejection_result
from agentbridge.database.reports import Reports
from agentbridge.database.sources import Sources, classify_pg_error, close_all_pg_connections, evict_source_connections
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


class DatabaseHardeningTests(unittest.TestCase):
    def tearDown(self):
        close_all_pg_connections()

    def test_registry_is_single_source_of_truth(self):
        self.assertEqual(len(registry.CAPABILITIES), 8)
        self.assertEqual(set(registry.CAPABILITIES), set(registry.CAPABILITY_LABELS))
        self.assertEqual(
            registry.EXPORTABLE_CAPABILITIES,
            frozenset({
                'database.free.read',
                'database.logs.query',
                'database.logs.analyze',
                'database.comments.analyze',
                'database.directory',
            }),
        )
        self.assertEqual(len(registry.capabilities_for_pack('generic')), 3)
        self.assertEqual(len(registry.capabilities_for_pack('taihua_logs')), 8)
        self.assertTrue(registry.is_advanced_capability('database.free.read'))
        self.assertFalse(registry.is_advanced_capability('database.logs.query'))
        self.assertEqual(registry.pack_display_name('taihua_logs'), '日志系统')
        self.assertEqual(registry.pack_display_name('generic'), '通用只读')
        self.assertEqual(registry.pack_notes('generic'), registry.GENERIC_NOTES)
        self.assertEqual(registry.pack_notes('taihua_logs'), registry.TAIHUA_NOTES)

    def test_classify_pg_error_and_preflight_code(self):
        self.assertEqual(classify_pg_error(pg_errors.QueryCanceled('timeout')), 'DATABASE_QUERY_TIMEOUT')
        self.assertEqual(classify_pg_error(psycopg.OperationalError('down')), 'DATABASE_SOURCE_UNAVAILABLE')
        self.assertEqual(classify_pg_error(psycopg.InterfaceError('closed')), 'DATABASE_SOURCE_UNAVAILABLE')
        self.assertEqual(classify_pg_error(pg_errors.UndefinedTable('missing')), 'DATABASE_SCHEMA_CHANGED')
        self.assertEqual(classify_pg_error(pg_errors.UndefinedColumn('missing')), 'DATABASE_SCHEMA_CHANGED')
        self.assertEqual(classify_pg_error(pg_errors.InsufficientPrivilege('denied')), 'DATABASE_ROLE_REJECTED')
        self.assertEqual(classify_pg_error(psycopg.ProgrammingError('syntax')), 'DATABASE_QUERY_FAILED')

        for code in (
            'DATABASE_SOURCE_UNAVAILABLE',
            'DATABASE_QUERY_TIMEOUT',
            'DATABASE_SCHEMA_CHANGED',
            'DATABASE_ROLE_REJECTED',
        ):
            res = rejection_result(DatabaseRejected(code))
            self.assertEqual(res['code'], code)
            self.assertFalse(res['recovery']['retry_same_request'])

        with tempfile.TemporaryDirectory() as home:
            configured_source(home, 'eq', pack='generic')
            store = Sources(home)
            with patch('agentbridge.database.sources.preflight', side_effect=psycopg.OperationalError('unreachable')):
                updated = store.write('eq', 'preflight', revision=1, actor='admin', reason='test')
            self.assertEqual(updated['preflight']['status'], 'failed')
            self.assertEqual(updated['preflight']['code'], 'DATABASE_SOURCE_UNAVAILABLE')

    def test_pg_pool_reuses_discards_broken_and_evicts_on_write(self):
        with tempfile.TemporaryDirectory() as home:
            record = configured_source(home, 'eq', pack='generic')
            store = Sources(home)
            cfg = record['active']
            store.secrets.save(cfg['credential_ref'], {'password': 'fixture-only'})

            created = []

            def fake_connect(**_kwargs):
                conn = MagicMock()
                conn.closed = False
                conn.broken = False
                created.append(conn)
                return conn

            with patch.object(sources_mod, '_ORIGINAL_PSYCOPG_CONNECT', fake_connect), \
                 patch.object(psycopg, 'connect', fake_connect):
                with sources_mod.connect(store, cfg) as c1:
                    raw1 = c1._conn
                with sources_mod.connect(store, cfg) as c2:
                    raw2 = c2._conn
                self.assertIs(raw1, raw2)
                self.assertEqual(len(created), 1)
                raw1.rollback.assert_called()

                # Broken connection is closed and not reused.
                with sources_mod.connect(store, cfg) as c3:
                    c3._conn.broken = True
                raw1.close.assert_called_once()

                with sources_mod.connect(store, cfg) as c4:
                    raw4 = c4._conn
                self.assertIsNot(raw1, raw4)
                self.assertEqual(len(created), 2)

            # Evict on source state change closes pooled connection.
            sources_mod.set_cached_hierarchy(home, 'eq', 1, True)
            self.assertTrue(sources_mod.get_cached_hierarchy(home, 'eq', 1))
            store.write('eq', 'disable', revision=1, actor='admin', reason='evict test')
            raw4.close.assert_called_once()
            self.assertIsNone(sources_mod.get_cached_hierarchy(home, 'eq', 1))
            self.assertEqual(evict_source_connections(home, 'eq'), 0)

    def test_timeout_cancels_connection_and_throttles_unchanged_checks(self):
        with tempfile.TemporaryDirectory() as home:
            configured_source(home)
            runtime = IndependentDatabase(home)
            runtime.grants.set('reader', ['database.logs.content_analyze'], source_id='taihua_primary')
            args = {'start_date': '2026-09-01', 'end_date_exclusive': '2026-09-02', 'page_size': 40}

            # 1) Deadline timeout calls conn.cancel().
            conn_timeout = MagicMock()
            conn_timeout.execute.side_effect = lambda sql, *a: MagicMock(
                fetchone=lambda: {'total_matching': 1} if 'total_matching' in sql else _healthy_role()
            )
            cur_timeout = conn_timeout.cursor.return_value.__enter__.return_value
            cur_timeout.description = [MagicMock(name=n) for n in ('id', 'log_date', 'content')]
            cur_timeout.fetchmany.return_value = [{'id': 1, 'log_date': '2026-09-01', 'content': 'a'}]
            with patch('agentbridge.database.sources.connect') as connect, \
                 patch('agentbridge.database.sources.check_role'), \
                 patch('time.monotonic', side_effect=[0.0, 0.0, 100.0]):
                connect.return_value.__enter__.return_value = conn_timeout
                with self.assertRaisesRegex(DatabaseRejected, 'DATABASE_QUERY_TIMEOUT'):
                    runtime.execute('reader', 'database.logs.content_analyze', args)
            conn_timeout.cancel.assert_called_once()

            # 2) 40-row text_page throttles unchanged() well below 40 calls.
            conn = MagicMock()
            conn.execute.side_effect = lambda sql, *a: MagicMock(
                fetchone=lambda: {'total_matching': 40} if 'total_matching' in sql else _healthy_role()
            )
            cur = conn.cursor.return_value.__enter__.return_value
            cur.description = [MagicMock(name=n) for n in ('id', 'log_date', 'content')]
            for i, col in enumerate(('id', 'log_date', 'content')):
                cur.description[i].name = col
            batches = [[{'id': i, 'log_date': '2026-09-01', 'content': f'line {i}'}] for i in range(1, 41)] + [[]]
            cur.fetchmany.side_effect = batches
            with patch('agentbridge.database.sources.connect') as connect, \
                 patch('agentbridge.database.sources.check_role'), \
                 patch.object(runtime, 'unchanged', wraps=runtime.unchanged) as unchanged:
                connect.return_value.__enter__.return_value = conn
                result = runtime.execute('reader', 'database.logs.content_analyze', args)
            self.assertEqual(cur.fetchmany.call_count, 41)
            self.assertGreaterEqual(result['returned'], 15)
            # Calls: fetch 1, 16, 32 + 1 final check = 4 (vs 41 previously).
            self.assertLessEqual(unchanged.call_count, 10)
            self.assertGreaterEqual(unchanged.call_count, 3)

    def test_reports_uses_sqlite_pool_and_aborts_export_on_byte_limit(self):
        with tempfile.TemporaryDirectory() as home:
            record = configured_source(home, 'eq', pack='generic')
            runtime = IndependentDatabase(home)
            runtime.grants.set('a', ['database.free.read', 'database.report.export'], source_id='eq')
            # Tighten export_bytes on active record to trigger early abort.
            store = Sources(home)
            cfg = {k: v for k, v in record['active'].items() if k != 'credential_ref'}
            cfg['export_bytes'] = 1024
            store.write('eq', 'save', revision=1, actor='admin', reason='tighten', config=cfg)
            with patch('agentbridge.database.sources.preflight', return_value=[]):
                store.write('eq', 'preflight', revision=2, actor='admin', reason='check')
            store.write('eq', 'enable', revision=3, actor='admin', reason='enable')

            with patch('agentbridge.database.reports.sqlite_connection', wraps=sqlite_pool.sqlite_connection) as pooled:
                reports = Reports(runtime)
                self.assertGreaterEqual(pooled.call_count, 1)

                args = {
                    'query_capability': 'database.free.read',
                    'query_arguments': {'sql': 'SELECT name FROM public.devices'},
                    'request_key': 'big-export',
                }
                big_rows = [{'name': 'x' * 300} for _ in range(10)]
                query = {
                    'columns': ['name'],
                    'rows': big_rows,
                    'queried_at': datetime.now(timezone.utc).isoformat(),
                    'sql_sha256': 'fp',
                }
                with patch.object(runtime, '_execute', return_value=query):
                    with self.assertRaisesRegex(DatabaseRejected, 'DATABASE_EXPORT_LIMIT_EXCEEDED'):
                        reports.export('a', 'eq', args)


if __name__ == '__main__':
    unittest.main()
