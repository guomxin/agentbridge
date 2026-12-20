"""Tests for Batch 6: source configuration revision history, restore_draft, and report stats/cleanup."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from agentbridge.admin.application import AdminControlPlane
from agentbridge.admin.server import create_admin_http_server, validate_admin_server_config
from agentbridge.core.central_service import CentralCapabilityService
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.core.sqlite_pool import sqlite_connection
from agentbridge.database.independent import IndependentDatabase
from agentbridge.database.reports import Reports
from agentbridge.database.sources import SourceConflict, Sources
from tests.database_fixtures import configured_source
from tests.test_admin_control_plane import PASSWORD, _cookies, _free_port, _request


class DatabaseGovernanceTests(unittest.TestCase):
    def test_source_revisions_and_restore_draft_preserve_active_and_require_preflight(self) -> None:
        with TemporaryDirectory() as tmp:
            record = configured_source(tmp, 'eq', pack='generic')
            store = Sources(tmp)
            cfg1 = {k: v for k, v in record['active'].items() if k != 'credential_ref'}
            store.secrets.save(record['active']['credential_ref'], {'password': 'pw-1'})

            # Save v2 with different name and timeout, preflight v3, enable v4.
            cfg2 = {**cfg1, 'name': 'Updated Eq', 'statement_timeout_ms': 15000}
            store.write('eq', 'save', revision=1, actor='admin', reason='edit v2', config=cfg2)
            with patch('agentbridge.database.sources.preflight', return_value=[]):
                store.write('eq', 'preflight', revision=2, actor='admin', reason='check v2')
            store.write('eq', 'enable', revision=3, actor='admin', reason='enable v2')

            # Save v5 with another change.
            cfg3 = {**cfg2, 'name': 'Broken Draft', 'statement_timeout_ms': 20000}
            store.write('eq', 'save', revision=4, actor='admin', reason='edit v3', config=cfg3)

            revs = store.revisions('eq', limit=10)
            self.assertEqual([r['revision'] for r in revs], [5, 4, 3, 2])
            for rev in revs:
                self.assertNotIn('credential_ref', str(rev))

            # Reject unknown target revision and stale expected revision.
            with self.assertRaises(ValueError):
                store.write('eq', 'restore_draft', revision=5, actor='admin', reason='bad', target_revision=999)
            with self.assertRaises(SourceConflict):
                store.write('eq', 'restore_draft', revision=4, actor='admin', reason='stale', target_revision=2)

            # Restore v2 into draft: active remains v4 ('Updated Eq'), preflight reset to pending.
            restored = store.write('eq', 'restore_draft', revision=5, actor='admin', reason='rollback draft', target_revision=2)
            self.assertEqual(restored['draft']['name'], 'Updated Eq')
            self.assertEqual(restored['draft']['statement_timeout_ms'], 15000)
            self.assertEqual(restored['active']['name'], 'Updated Eq')
            self.assertEqual(restored['preflight']['status'], 'pending')

            # Cannot enable restored draft without re-preflighting.
            with self.assertRaises(ValueError):
                store.write('eq', 'enable', revision=6, actor='admin', reason='skip check')

    def test_report_stats_and_cleanup_counts_without_exposing_payloads(self) -> None:
        with TemporaryDirectory() as tmp:
            configured_source(tmp, 'eq', pack='generic')
            runtime = IndependentDatabase(tmp)
            reports = Reports(runtime)
            now = datetime.now(timezone.utc)
            future = (now + timedelta(hours=12)).isoformat()
            past = (now - timedelta(hours=2)).isoformat()

            with sqlite_connection(reports.path, timeout=30, row_factory=None) as c:
                c.execute('INSERT INTO reports VALUES (?,?,?,?,?,?,?)', ('a' * 32, 'u1', 'eq', 'k1', 'f1', 'ready', future))
                c.execute('INSERT INTO reports VALUES (?,?,?,?,?,?,?)', ('b' * 32, 'u1', 'eq', 'k2', 'f2', 'ready', past))
                c.execute('INSERT INTO reports VALUES (?,?,?,?,?,?,?)', ('c' * 32, 'u2', 'eq', 'k3', 'f3', 'failed', future))
            reports.payloads.save('a' * 32, {'secret': 'must-not-appear'})
            reports.payloads.save('b' * 32, {'secret': 'expired-payload'})
            orphan = reports.payloads.root / 'orphan_file.bin'
            orphan.write_bytes(b'old-orphan')
            old_ts = time.time() - 7200
            os.utime(orphan, (old_ts, old_ts))

            stats_before = reports.stats()
            self.assertEqual(stats_before['total_rows'], 3)
            self.assertEqual(stats_before['active_ready'], 1)
            self.assertEqual(stats_before['expired_ready'], 1)
            self.assertEqual(stats_before['failed'], 1)
            self.assertEqual(stats_before['payload_files'], 3)
            self.assertGreater(stats_before['payload_bytes'], 0)
            self.assertNotIn('must-not-appear', str(stats_before))

            summary = reports.cleanup()
            self.assertEqual(summary['cleaned_reports'], 2)
            self.assertEqual(summary['removed_orphans'], 1)
            self.assertEqual(summary['skipped_active'], 0)

            stats_after = reports.stats()
            self.assertEqual(stats_after['active_ready'], 1)
            self.assertEqual(stats_after['expired_ready'], 0)
            self.assertEqual(stats_after['payload_files'], 1)

    def test_admin_http_revisions_and_report_cleanup(self) -> None:
        with TemporaryDirectory() as tmp:
            service = CentralCapabilityService(home=tmp, base_url='http://127.0.0.1:8000/seeyon')
            identities = McpIdentityTokenStore(service.db_path)
            control = AdminControlPlane(service=service, identity_store=identities)
            for role in ('admin', 'auditor'):
                control.accounts.create(username=role, password=PASSWORD, role=role, must_change_password=False)

            record = configured_source(tmp, 'eq', pack='generic')
            store = Sources(tmp)
            cfg = {k: v for k, v in record['active'].items() if k != 'credential_ref'}
            store.secrets.save(record['active']['credential_ref'], {'password': 'pw-1'})
            store.write('eq', 'save', revision=1, actor='admin', reason='v2', config={**cfg, 'name': 'V2'})
            store.write('eq', 'save', revision=2, actor='admin', reason='v3', config={**cfg, 'name': 'V3'})

            port = _free_port()
            origin = f'http://127.0.0.1:{port}'
            server = create_admin_http_server(
                control_plane=control,
                config=validate_admin_server_config(
                    host='127.0.0.1', port=port, public_base_url=origin, tls_cert=None, tls_key=None,
                ),
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                cookies = {}
                for role in ('admin', 'auditor'):
                    status, headers, _ = _request(
                        port, 'POST', '/api/login', origin=origin,
                        body={'username': role, 'password': PASSWORD},
                    )
                    self.assertEqual(status, 200)
                    cookies[role] = _cookies(headers)

                # Unauth rejected.
                self.assertEqual(_request(port, 'GET', '/api/database-sources/revisions?source=eq')[0], 401)
                self.assertEqual(_request(port, 'GET', '/api/database-reports')[0], 401)

                # Auditor can read revisions and report stats, cannot restore or cleanup.
                status, _, revs = _request(port, 'GET', '/api/database-sources/revisions?source=eq', cookies=cookies['auditor'])
                self.assertEqual(status, 200)
                self.assertEqual(len(revs['items']), 2)
                self.assertEqual(_request(port, 'GET', '/api/database-reports', cookies=cookies['auditor'])[0], 200)
                self.assertEqual(
                    _request(
                        port, 'POST', '/api/database-reports/cleanup',
                        origin=origin, cookies=cookies['auditor'],
                        csrf=cookies['auditor']['agentbridge_admin_csrf'],
                        body={'reason': 'should fail'},
                    )[0],
                    403,
                )

                # Admin can restore draft and cleanup reports with audit logging.
                status, _, restored = _request(
                    port, 'POST', '/api/database-sources',
                    origin=origin, cookies=cookies['admin'],
                    csrf=cookies['admin']['agentbridge_admin_csrf'],
                    body={
                        'source_id': 'eq', 'action': 'restore_draft',
                        'expected_revision': 3, 'target_revision': 2, 'reason': 'restore v2',
                    },
                )
                self.assertEqual(status, 200)
                self.assertEqual(restored['draft']['name'], 'V2')
                self.assertEqual(restored['preflight']['status'], 'pending')

                status, _, cleanup = _request(
                    port, 'POST', '/api/database-reports/cleanup',
                    origin=origin, cookies=cookies['admin'],
                    csrf=cookies['admin']['agentbridge_admin_csrf'],
                    body={'reason': 'manual cleanup'},
                )
                self.assertEqual(status, 200)
                self.assertIn('cleanup', cleanup)
                self.assertIn('stats', cleanup)
                self.assertTrue(any(a['action'] == 'database.reports.cleanup' for a in control.audit.list()))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


if __name__ == '__main__':
    unittest.main()
