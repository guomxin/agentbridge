"""Tests for Batch 3 admin database observability endpoints and multi-source summaries."""
from __future__ import annotations

from tempfile import TemporaryDirectory
import threading
import unittest

from agentbridge.admin.application import AdminControlPlane
from agentbridge.admin.server import create_admin_http_server, validate_admin_server_config
from agentbridge.core.central_service import CentralCapabilityService
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.database.registry import CAPABILITY_LABELS
from tests.database_fixtures import configured_source
from tests.test_admin_control_plane import PASSWORD, _cookies, _free_port, _request


class AdminDatabaseObservabilityTests(unittest.TestCase):
    def test_database_audit_source_counts_and_multisource_user_summary(self) -> None:
        with TemporaryDirectory() as tmp:
            service = CentralCapabilityService(home=tmp, base_url='http://127.0.0.1:8000/seeyon')
            identities = McpIdentityTokenStore(service.db_path)
            identities.issue(user_subject='alice', expected_principal_ref='unused')
            identities.issue(user_subject='bob', expected_principal_ref='unused')
            control = AdminControlPlane(service=service, identity_store=identities)
            for role in ('admin', 'auditor'):
                control.accounts.create(username=role, password=PASSWORD, role=role, must_change_password=False)

            configured_source(tmp, 'taihua_primary', pack='taihua_logs')
            configured_source(tmp, 'equipment', pack='generic')
            control.database_grants.set('alice', ['database.schema', 'database.logs.query'], source_id='taihua_primary')
            control.database_grants.set('alice', ['database.schema'], source_id='equipment')
            control.database_grants.set('bob', ['database.logs.analyze'], source_id='taihua_primary')

            # Record synthetic audit events across both sources (including a sensitive-looking key that must not leak).
            control.database_grants.audit('alice', 'database.logs.query', 'succeeded', {
                'source_id': 'taihua_primary', 'query_id': 'q1', 'sql_sha256': 'abc', 'truncated': False, 'raw_sql': 'SECRET',
            })
            control.database_grants.audit('alice', 'database.free.read', 'rejected', {
                'source_id': 'equipment', 'code': 'DATABASE_QUERY_TIMEOUT',
            })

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

                # Unauthenticated rejected.
                self.assertEqual(_request(port, 'GET', '/api/database-audit')[0], 401)

                # Auditor and admin can read sanitized audit & stats filtered by source.
                for role in ('auditor', 'admin'):
                    status, _, payload = _request(port, 'GET', '/api/database-audit?source=equipment&limit=50', cookies=cookies[role])
                    self.assertEqual(status, 200)
                    self.assertEqual(payload['stats']['total'], 1)
                    self.assertEqual(payload['stats']['rejected'], 1)
                    self.assertEqual(payload['stats']['by_code'], {'DATABASE_QUERY_TIMEOUT': 1})
                    self.assertNotIn('raw_sql', payload['items'][0])
                    self.assertNotIn('SECRET', str(payload))

                status, _, all_audit = _request(port, 'GET', '/api/database-audit?limit=50', cookies=cookies['auditor'])
                self.assertEqual(status, 200)
                self.assertEqual(all_audit['stats']['succeeded'], 1)
                self.assertEqual(all_audit['stats']['rejected'], 1)

                # Sources include granted_user_count and template_pack_label.
                status, _, sources = _request(port, 'GET', '/api/database-sources', cookies=cookies['auditor'])
                self.assertEqual(status, 200)
                by_id = {item['source_id']: item for item in sources['items']}
                self.assertEqual(by_id['taihua_primary']['granted_user_count'], 2)
                self.assertEqual(by_id['taihua_primary']['template_pack_label'], '日志系统')
                self.assertEqual(by_id['equipment']['granted_user_count'], 1)
                self.assertEqual(by_id['equipment']['template_pack_label'], '通用只读')

                # Users include multi-source database_grants_summary.
                status, _, users = _request(port, 'GET', '/api/users', cookies=cookies['auditor'])
                self.assertEqual(status, 200)
                alice = next(u for u in users['items'] if u['user_subject'] == 'alice')
                self.assertEqual(alice['database_grants_summary']['total_capabilities'], 3)
                self.assertEqual(alice['database_grants_summary']['source_count'], 2)

                # Grant config includes single-source labels.
                status, _, cfg = _request(port, 'GET', '/api/database-grants?user=alice&source=taihua_primary', cookies=cookies['auditor'])
                self.assertEqual(status, 200)
                for item in cfg['available']:
                    self.assertEqual(item['label'], CAPABILITY_LABELS[item['name']])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


if __name__ == '__main__':
    unittest.main()
