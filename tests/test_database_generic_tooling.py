"""Tests for Batch 5: generic source inventory, free SQL dry_run, max_concurrency, semantic_notes, timestamps."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from agentbridge.database.independent import DatabaseRejected, IndependentDatabase, acquire_source_slot
from agentbridge.database.reports import Reports
from agentbridge.database.sources import Sources, validate
from scripts import explore_database_readonly as explorer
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


class DatabaseGenericToolingTests(unittest.TestCase):
    def test_inventory_source_supports_generic_pack_and_outputs_draft(self):
        cfg = {
            'source_id': 'devices_db',
            'template_pack': 'generic',
            'allowed_relations': ['public.devices'],
            'semantic_notes': ['设备状态需结合现场核实。'],
        }
        conn = MagicMock()

        def exec_sql(query, *_args):
            text = str(query)
            if 'information_schema.columns' in text:
                return MagicMock(fetchall=lambda: [
                    {'table_schema': 'public', 'table_name': 'devices', 'column_name': 'id', 'data_type': 'bigint', 'is_nullable': 'NO', 'column_comment': '设备主键'},
                    {'table_schema': 'public', 'table_name': 'devices', 'column_name': 'installed_at', 'data_type': 'date', 'is_nullable': 'YES', 'column_comment': '安装日期'},
                ])
            if 'count(*) AS n' in text:
                return MagicMock(fetchone=lambda: {'n': 10})
            if 'null_0' in text:
                return MagicMock(fetchone=lambda: {'null_0': 0, 'null_1': 2})
            if 'duplicate_or_null_ids' in text:
                return MagicMock(fetchone=lambda: {'duplicate_or_null_ids': 0})
            if 'min_value' in text:
                return MagicMock(fetchone=lambda: {'min_value': '2024-01-01', 'max_value': '2026-10-01'})
            return MagicMock(fetchone=lambda: {})

        conn.execute.side_effect = exec_sql
        report = explorer.inventory_source(conn, cfg)
        self.assertEqual(report['source_id'], 'devices_db')
        self.assertEqual(report['template_pack'], 'generic')
        draft_rel = report['semantic_catalog_draft']['relations']['public.devices']
        self.assertEqual(draft_rel['row_count'], 10)
        self.assertEqual(draft_rel['primary_key_candidates'], ['id'])
        self.assertEqual(draft_rel['time_columns'], ['installed_at'])
        self.assertEqual(draft_rel['columns'][0]['comment'], '设备主键')
        self.assertEqual(draft_rel['columns'][1]['null_rate'], 0.2)
        self.assertEqual(report['semantic_catalog_draft']['caveats'], ['设备状态需结合现场核实。'])

        # Verify CLI --output writes JSON cleanly.
        with tempfile.TemporaryDirectory() as home:
            configured_source(home, 'devices_db', pack='generic')
            out_file = Path(home) / 'inventory.json'
            with patch('scripts.explore_database_readonly.connect') as connect, \
                 patch('scripts.explore_database_readonly.check_role'), \
                 patch('sys.argv', ['explore', '--home', home, '--source-id', 'devices_db', '--output', str(out_file)]):
                connect.return_value.__enter__.return_value = conn
                self.assertEqual(explorer.main(), 0)
            written = json.loads(out_file.read_text(encoding='utf-8'))
            self.assertEqual(written['source_id'], 'devices_db')

    def test_free_sql_dry_run_explains_without_analyze_and_blocked_in_export(self):
        with tempfile.TemporaryDirectory() as home:
            configured_source(home, 'eq', pack='generic')
            runtime = IndependentDatabase(home)
            runtime.grants.set('reader', ['database.free.read', 'database.report.export'], source_id='eq')

            # Disallowed relation still rejected on dry_run.
            with self.assertRaisesRegex(DatabaseRejected, 'DATABASE_RELATION_DENIED'):
                runtime.execute('reader', 'database.free.read', {
                    'sql': 'SELECT * FROM pg_catalog.pg_roles',
                    'dry_run': True,
                }, 'eq')

            # Export rejects dry_run=True.
            with self.assertRaisesRegex(DatabaseRejected, 'INVALID_DATABASE_ARGUMENTS'):
                Reports(runtime).export('reader', 'eq', {
                    'query_capability': 'database.free.read',
                    'query_arguments': {'sql': 'SELECT * FROM public.devices', 'dry_run': True},
                    'request_key': 'dry-run-export',
                })

            explain_json = [{
                'Plan': {
                    'Node Type': 'Seq Scan',
                    'Schema': 'public',
                    'Relation Name': 'devices',
                    'Startup Cost': 0.0,
                    'Total Cost': 12.5,
                    'Plan Rows': 100,
                    'Plan Width': 64,
                },
            }]
            conn = MagicMock()
            conn.execute.return_value.fetchone.return_value = {'QUERY PLAN': explain_json}
            with patch('agentbridge.database.sources.connect') as connect, patch('agentbridge.database.sources.check_role'):
                connect.return_value.__enter__.return_value = conn
                res = runtime.execute('reader', 'database.free.read', {
                    'sql': 'SELECT * FROM public.devices',
                    'dry_run': True,
                }, 'eq')
            executed_sql = conn.execute.call_args_list[-1].args[0]
            self.assertTrue(executed_sql.startswith('EXPLAIN (FORMAT JSON) '))
            self.assertNotIn('ANALYZE', executed_sql)
            self.assertTrue(res['dry_run'])
            self.assertEqual(res['rows'], [])
            self.assertEqual(res['explain_summary']['node_type'], 'Seq Scan')
            self.assertEqual(res['explain_summary']['relations_scanned'], ['public.devices'])
            self.assertEqual(res['explain_summary']['total_cost'], 12.5)

    def test_max_concurrency_semantic_notes_and_timestamps(self):
        with tempfile.TemporaryDirectory() as home:
            record = configured_source(home, 'eq', pack='generic')
            store = Sources(home)
            base_cfg = {k: v for k, v in record['active'].items() if k != 'credential_ref'}

            # Validation rejects invalid max_concurrency / semantic_notes.
            for bad in (
                {'max_concurrency': 0},
                {'max_concurrency': 5},
                {'max_concurrency': True},
                {'semantic_notes': 'not-a-list'},
                {'semantic_notes': ['x' * 301]},
                {'semantic_notes': ['a'] * 11},
            ):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    validate({**base_cfg, **bad})

            # Valid save with password records credential_updated_at; preflight records checked_at.
            updated_cfg = {**base_cfg, 'max_concurrency': 1, 'semantic_notes': ['仅含在役设备']}
            saved = store.write('eq', 'save', revision=1, actor='admin', reason='tune', config=updated_cfg, password='new-password')
            self.assertIn('credential_updated_at', saved)
            with patch('agentbridge.database.sources.preflight', return_value=[]):
                checked = store.write('eq', 'preflight', revision=2, actor='admin', reason='verify')
            self.assertIn('checked_at', checked['preflight'])
            store.write('eq', 'enable', revision=3, actor='admin', reason='enable')

            # Dynamic per-source concurrency limit of 1.
            s1 = acquire_source_slot('eq', 1)
            self.assertIsNotNone(s1)
            try:
                self.assertIsNone(acquire_source_slot('eq', 1))
            finally:
                s1.release()

            # semantic_notes surface in catalog().
            runtime = IndependentDatabase(home)
            runtime.grants.set('reader', ['database.schema'], source_id='eq')
            cat = runtime.catalog('reader', 'eq')
            self.assertIn('仅含在役设备', cat['notes'])


if __name__ == '__main__':
    unittest.main()
