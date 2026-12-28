"""Storage construction and explicit maintenance against real temporary ledgers."""
from contextlib import ExitStack
import hashlib
import inspect
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agentbridge.core.central_service import CentralCapabilityService
from agentbridge.core.oa_history_queries import OaHistoryQueryStore
from agentbridge.core.oa_history_query_service import OaHistoryQueryService
from agentbridge.core.session_secrets import AesGcmSessionStateProtector, SessionStateStore
from agentbridge.core.sessions import SessionRegistry
from agentbridge.core.tasks import TaskHubStore
from agentbridge.core.user_grants import PERMISSIONS


class CentralStorageTests(unittest.TestCase):
    def test_frozen_constructor_attributes_schema_and_restart_contract(self):
        baseline = json.loads((Path(__file__).parent / 'fixtures/central_storage_contract.json').read_text())
        self.assertEqual(str(inspect.signature(CentralCapabilityService)), baseline['constructor'])
        with TemporaryDirectory() as home:
            service = CentralCapabilityService(home=home, base_url='https://oa.example.test')
            service.user_grants.save('user-a', [next(iter(PERMISSIONS))], expected_revision=0,
                                     actor='test', reason='restart fixture')
            grant = service.user_grants.get('user-a')
            history_identity = {'user_subject': 'user-a', 'session_id': 'history-session-a',
                                'principal_ref': 'history-principal-a'}
            history_query = {'collection': 'done', 'keyword': '业务结算单', 'limit': 1,
                'temporal': {'constraint': {'kind': 'all'}, 'acceptedAt': '2026-11-09T09:00:00+08:00',
                    'timeZone': 'Asia/Shanghai', 'precision': 'day', 'bounds': 'inclusive',
                    'absoluteRange': {'start': None, 'end': None}, 'dateBasis': 'processed_at'}}
            history_rows = [{'affair_id': 'first', 'title': '业务结算单一'},
                            {'affair_id': 'second', 'title': '业务结算单二'}]
            history_created = service.oa_history_queries.create(**history_identity, query=history_query)
            history_receipt = service.oa_history_queries.advance(history_created['cursor'], **history_identity,
                expected_version=1, state='complete', state_data={'rows': history_rows, 'details_index': 2},
                scanned_delta=2, detail_delta=2, elapsed_seconds=1,
                response={'state': 'complete', 'items': history_rows[:1], 'total': 2,
                          'delivery': {'offset': 0, 'complete': False}}, next_stage='results', next_offset=1)
            history_record = service.oa_history_queries.get(history_created['record']['query_id'], **history_identity)
            for instance in (service, CentralCapabilityService(home=home, base_url='https://oa.example.test')):
                self.assertEqual(instance.user_grants.get('user-a'), grant)
                for name, type_name in baseline['stores'].items():
                    obj = getattr(instance, name)
                    self.assertEqual(f'{type(obj).__module__}.{type(obj).__name__}', type_name)
                    if hasattr(obj, 'db_path'):
                        self.assertEqual(obj.db_path, Path(home) / 'agentbridge.db')
                with sqlite3.connect(instance.db_path) as db:
                    schema = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
                # New companion ledgers are additive; preserve every frozen
                # pre-refactor object's SQL instead of regenerating the baseline.
                additions = [
                    ['index', 'agent_host_dispatch_events_created'],
                    ['index', 'business_target_completed_lookup'],
                    ['index', 'business_target_completed_watermark'],
                    ['index', 'business_target_owners'],
                    ['index', 'conversation_presentations_presented'],
                    ['index', 'conversation_renderings_presented'],
                    ['index', 'conversation_switches_created'],
                    ['index', 'conversation_switches_subject_created'],
                    ['index', 'conversation_turn_contexts_completed'],
                    ['index', 'runtime_traces_status_finished'],
                    ['index', 'service_events_account_kind_published'],
                    ['index', 'service_events_published'],
                    ['index', 'write_authorizations_commit_op'],
                    ['index', 'write_authorizations_subject_system_state'],
                    ['table', 'account_conversation_heads'],
                    ['table', 'business_target_claims'],
                    ['table', 'business_target_completed'],
                    ['table', 'conversation_delivery_pauses'],
                    ['table', 'conversation_head_choices'],
                    ['table', 'conversation_head_upgrades'],
                    ['table', 'conversation_switches'],
                    ['table', 'conversation_task_views'],
                    ['table', 'conversation_tg_watermarks'],
                    ['table', 'conversation_turn_bindings'],
                    ['table', 'service_delivery_receipts'],
                    ['table', 'service_events'],
                    ['table', 'conversation_delivery_groups'],
                    ['table', 'conversation_renderings'],
                    ['table', 'conversation_document_meta'],
                    ['table', 'conversation_project_scopes'],
                    ['table', 'conversation_fact_index'],
                    ['table', 'conversation_fact_progress'],
                    ['index', 'conversation_fact_lookup'],
                    ['table', 'conversation_task_focus'],
                    ['table', 'conversation_task_cancellations'],
                    ['index', 'conversation_cancellation_owner'],
                    ['table', 'conversation_media_origins'],
                    ['table', 'conversation_media_refs'],
                    ['table', 'conversation_media_bytes'],
                    ['table', 'conversation_media_parts'],
                    ['table', 'conversation_media_uses'],
                    ['table', 'conversation_media_consents'],
                    ['index', 'conversation_media_expiry'],
                    ['index', 'conversation_media_source'],
                    ['table', 'conversation_opinion_evidence'],
                    ['index', 'conversation_opinion_revision'],
                    ['table', 'skill_compatibility_reviews'],
                    ['index', 'skill_compatibility_edge'],
                    ['table', 'conversation_memory_settings'],
                    ['table', 'conversation_memory_projects'],
                    ['table', 'conversation_memory_links'],
                    ['table', 'conversation_memory_items'],
                    ['table', 'conversation_memory_sources'],
                    ['table', 'conversation_memory_events'],
                    ['index', 'conversation_memory_owner'],
                    ['table', 'conversation_summaries'],
                    ['table', 'conversation_summary_reads'],
                    ['table', 'conversation_dependencies'],
                    ['index', 'conversation_derived'],
                    ['table', 'conversation_documents'],
                    ['table', 'conversation_references'],
                    ['index', 'conversation_document_heads'],
                    ['table', 'conversation_context_keys'],
                    ['table', 'conversation_turn_contexts'],
                    ['table', 'conversation_presentations'],
                    ['index', 'conversation_receipt_identity'],
                    ['index', 'conversation_order'],
                    ['index', 'conversation_run'],
                    ['index', 'conversation_task_lookup'],
                    ['index', 'conversations_owner'],
                    ['table', 'conversation_business_tasks'],
                    ['table', 'conversation_choices'],
                    ['table', 'conversation_cursors'],
                    ['table', 'conversation_decisions'],
                    ['table', 'conversation_excluded_history'],
                    ['table', 'conversation_gateway_routes'],
                    ['table', 'conversation_hosts'],
                    ['table', 'conversation_intakes'],
                    ['table', 'conversation_members'],
                    ['table', 'conversation_directory'],
                    ['table', 'conversation_births'],
                    ['table', 'conversation_pages'],
                    ['table', 'conversation_bound_turns'],
                    ['table', 'conversation_templates'],
                    ['table', 'conversation_candidates'],
                    ['table', 'conversation_mirrors'],
                    ['table', 'conversation_mirror_settings'],
                    ['table', 'conversation_mirror_tasks'],
                    ['index', 'conversation_activity'],
                    ['index', 'conversation_mirror_endpoint'],
                    ['trigger', 'conversation_new'],
                    ['trigger', 'conversation_removed'],
                    ['table', 'conversation_pending'],
                    ['table', 'conversation_preferences'],
                    ['table', 'conversation_provenance'],
                    ['table', 'conversation_resumptions'],
                    ['table', 'conversation_task_turns'],
                    ['table', 'conversation_tool_calls'],
                    ['table', 'conversation_actions'],
                    ['table', 'conversation_effects'],
                    ['table', 'conversation_item_receipts'],
                    ['index', 'ca_task'],
                    ['index', 'ca_expiry'],
                    ['index', 'ce_action'],
                    ['index', 'ce_reconcile'],
                    ['index', 'cir_file'],
                    ['index', 'cir_pending'],
                    ['index', 'cir_message'],
                    ['table', 'conversation_result_versions'],
                    ['table', 'conversation_result_sources'],
                    ['index', 'crv_expiry'],
                    ['index', 'crs_revoke'],
                    ['table', 'conversation_tool_files'],
                    ['table', 'conversation_tool_links'],
                    ['table', 'conversation_tool_resume'],
                    ['table', 'conversation_tool_runs'],
                    ['table', 'conversation_tool_sources'],
                    ['table', 'conversation_tool_steps'],
                    ['index', 'conversation_tool_file_receipts'],
                    ['trigger', 'conversation_tool_cleanup'],
                    ['table', 'conversation_turns'],
                    ['table', 'conversations'],
                    ['table', 'skill_feedback_context'],
                    ['table', 'skill_regressions'],
                    ['table', 'skill_report_reviews'],
                    ['table', 'skill_pending_cases'],
                    ['table', 'business_drafts'],
                    ['table', 'business_draft_previews'],
                    ['table', 'business_draft_decisions'],
                    ['table', 'business_draft_options'],
                    ['table', 'business_draft_material_reviews'],
                    ['table', 'business_material_digests'],
                    ['index', 'business_draft_material_reviews_draft'],
                    ['trigger', 'immutable_business_draft_material_review'],
                    ['trigger', 'immutable_business_draft_preview'],
                    ['trigger', 'immutable_business_draft_decision'],
                    ['index', 'business_drafts_expiry'],
                    ['table', 'private_business_draft_contents'],
                    ['index', 'private_business_draft_contents_scope'],
                    ['index', 'private_business_draft_contents_retention'],
                    ['index', 'private_business_draft_contents_expiry'],
                    ['index', 'agent_tasks_subject_created'],
                    ['index', 'user_timeline_subject_type_created'],
                    ['table', 'oa_history_queries'],
                    ['table', 'oa_history_query_receipts'],
                    ['index', 'oa_history_queries_owner'],
                    ['index', 'oa_history_query_receipts_query'],
                    ['trigger', 'immutable_oa_history_query'],
                    ['trigger', 'immutable_oa_history_terminal_results'],
                    ['trigger', 'immutable_oa_history_cursor'],
                    ['trigger', 'immutable_oa_history_receipt'],
                    ['table', 'business_watch_changes'],
                    ['table', 'business_watch_checks'],
                    ['table', 'business_watch_control_events'],
                    ['table', 'business_watch_controls'],
                    ['table', 'business_watch_create_requests'],
                    ['table', 'business_watch_observations'],
                    ['table', 'business_watches'],
                    ['index', 'business_watch_checks_lease'],
                    ['index', 'business_watch_checks_one_running'],
                    ['index', 'business_watches_active_target'],
                    ['index', 'business_watches_due'],
                    ['index', 'business_watches_owner_created'],
                    ['table', 'oa_digest_settings'],
                    ['index', 'idx_oa_digest_settings_due'],
                    ['table', 'oa_digest_runs'],
                    ['table', 'workspace_host_instances'],
                    ['table', 'workspace_host_visibility'],
                    ['table', 'workspace_host_preferences'],
                    ['table', 'workspace_host_bindings'],
                    ['table', 'workspace_host_directory_audit'],
                    ['table', 'workspace_telegram_pilot_links'],
                    ['table', 'workspace_telegram_pilot_challenges'],
                    ['table', 'workspace_telegram_pilot_revocations'],
                    ['table', 'workspace_telegram_independent_pairs'],
                    ['table', 'workspace_query_destinations'],
                    ['table', 'workspace_query_deliveries'],
                    ['index', 'workspace_query_pending'],
                    ['table', 'workspace_text_deliveries'],
                    ['table', 'telegram_history_receipts'],
                    ['table', 'telegram_notification_consumers'],
                    ['table', 'telegram_notification_deliveries'],
                    ['index', 'telegram_notification_pending'],
                    ['table', 'telegram_interaction_closures'],
                    ['table', 'telegram_interaction_card_watches'],
                    ['table', 'telegram_media_sources'],
                    ['table', 'telegram_media_receipts'],
                    ['table', 'workspace_media_deliveries'],
                    ['table', 'artifact_report_receipt_custody'],
                    ['index', 'workspace_media_due'],
                    ['table', 'workspace_text_projection_decisions'],
                    ['index', 'workspace_text_projection_question'],
                    ['index', 'workspace_text_due'],
                    ['index', 'workspace_dispatch_request'],
                    ['table', 'pi_workspace_image_deliveries'],
                    ['index', 'pi_workspace_images_destination'],
                    ['table', 'taihua_log_reminders'],
                    ['table', 'taihua_log_checks'],
                    ['table', 'workspace_notification_reads'],
                    ['index', 'idx_taihua_log_reminders_due'],
                ]
                self.assertEqual([[r[0], r[1]] for r in schema],
                                 sorted(baseline['schemaObjects'] + additions))
                index_sql = {row[1]: ' '.join(row[3].split()) for row in schema if row[0] == 'index'}
                self.assertEqual(index_sql['conversation_activity'],
                                 'CREATE INDEX conversation_activity ON conversation_turns(conversation,epoch,created DESC)')
                self.assertEqual(index_sql['conversation_mirror_endpoint'],
                                 'CREATE INDEX conversation_mirror_endpoint ON conversation_mirrors(destination,paused)')
                self.assertEqual(index_sql['conversation_tool_file_receipts'],
                                 'CREATE UNIQUE INDEX conversation_tool_file_receipts '
                                 'ON conversation_tool_files(turn,receipt) WHERE receipt IS NOT NULL')
                self.assertEqual(index_sql['idx_taihua_log_reminders_due'],
                                 'CREATE INDEX idx_taihua_log_reminders_due ON taihua_log_reminders(next_run_at, user_subject) WHERE next_run_at IS NOT NULL')
                self.assertEqual(index_sql['agent_tasks_subject_created'],
                                 'CREATE INDEX agent_tasks_subject_created ON agent_tasks (user_subject, created_at, task_id)')
                self.assertEqual(index_sql['user_timeline_subject_type_created'],
                                 'CREATE INDEX user_timeline_subject_type_created ON user_timeline (user_subject, entry_type, created_at, entry_id)')
                self.assertEqual(index_sql['workspace_dispatch_request'],
                                 'CREATE INDEX workspace_dispatch_request ON agent_host_dispatches(user_subject, idempotency_key)')
                self.assertEqual(index_sql['pi_workspace_images_destination'],
                                 'CREATE INDEX pi_workspace_images_destination ON pi_workspace_image_deliveries(subject,instance,destination,pair_proof,state)')
                # SQLite inserts an ALTER TABLE column before the original table constraints.
                # Remove exactly the reviewed declaration, keeping every prior column and constraint in the frozen digest.
                instance_column = ", instance_id TEXT NOT NULL DEFAULT 'openclaw-default'"
                added_names = {name for _kind, name in additions}
                original_schema = []
                for object_type, name, table, sql in schema:
                    if name in added_names:
                        continue
                    if name == 'agent_host_dispatches':
                        self.assertEqual(sql.count(instance_column), 1)
                        sql = sql.replace(instance_column, '', 1)
                    original_schema.append((object_type, name, table, sql))
                self.assertEqual(hashlib.sha256(json.dumps(original_schema, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest(), baseline['schemaSha256'])
                self.assertEqual(type(instance.business_drafts).__name__, 'BusinessDraftStore')
                self.assertEqual(instance.business_drafts.db_path, Path(home) / 'agentbridge.db')
                self.assertIsInstance(instance.oa_history_queries, OaHistoryQueryStore)
                self.assertIsInstance(instance.oa_history_query_service, OaHistoryQueryService)
                self.assertIs(instance.oa_history_query_service.store, instance.oa_history_queries)
                self.assertEqual(instance.oa_history_queries.db_path, Path(home) / 'agentbridge.db')
                restored = instance.oa_history_queries.get(history_record['query_id'], **history_identity)
                self.assertEqual(restored, history_record)
                self.assertEqual(restored['query'], history_query)
                self.assertEqual(restored['state_data']['rows'], history_rows)
                # Restart restores both a cached current page and its unused
                # continuation. Cached replay requires no downstream adapter.
                self.assertEqual(instance.oa_history_query_service.next(cursor=history_receipt['replay_cursor'],
                    adapter=None, worker=None, **history_identity), history_receipt)
                continuation = instance.oa_history_queries.resolve(history_receipt['next_cursor'], **history_identity)
                self.assertIsNone(continuation['cached_response'])
                self.assertEqual((continuation['stage'], continuation['delivery_offset']), ('results', 1))
                self.assertEqual(continuation['record']['version'], history_record['version'])

    def test_injected_secret_store_release_identity_and_home_isolation(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            secrets = SessionStateStore(root / 'injected', protector=AesGcmSessionStateProtector(b'x' * 32))
            with patch.dict(os.environ, {'AGENTBRIDGE_RELEASE_ID': 'storage-test'}):
                a = CentralCapabilityService(home=root / 'a', base_url='https://oa.example.test', session_state_store=secrets)
                b = CentralCapabilityService(home=root / 'b', base_url='https://oa.example.test')
            self.assertIs(a.session_states, secrets)
            self.assertEqual(a.runtime_governance.release_id, 'storage-test')
            self.assertEqual(a.sessions.profile_root, root / 'a' / 'profiles')
            a.sessions.get_or_create(user_subject='only-a', system_id='oa')
            self.assertIsNone(b.sessions.find(user_subject='only-a', system_id='oa'))
            self.assertIs(a.skill_authoring.store, a.skills)
            self.assertIs(a.task_plan_runtime.plans, a.task_plans)

    def test_maintenance_failure_aborts_central_construction(self):
        with TemporaryDirectory() as home:
            with patch.object(TaskHubStore, '_repair_terminal_task_statuses', side_effect=RuntimeError('repair failed')):
                with self.assertRaisesRegex(RuntimeError, 'repair failed'):
                    CentralCapabilityService(home=home, base_url='https://oa.example.test')
            with sqlite3.connect(Path(home) / 'agentbridge.db') as db:
                names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({'operations', 'interactions', 'agent_tasks'} <= names)
            self.assertNotIn('task_plans', names)
            # A fresh startup can recover; a failed builder leaves no cached success.
            CentralCapabilityService(home=home, base_url='https://oa.example.test')


class StartupMaintenanceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / 'agentbridge.db'
        self.store = TaskHubStore(self.db)
        endpoint, _ = self.store.ensure_endpoint(user_subject='user-a', token_id='token-a',
            agent_host='test', endpoint_key='a', client_type='telegram',
            external_subject='a', conversation_ref='a')
        def task(key, title):
            return self.store.ensure_task(user_subject='user-a', agent_host='test', host_task_key=key,
                origin_endpoint_id=endpoint['endpoint_id'], active_conversation_ref='a', title=title)[0]
        self.certificate = task('certificate', 'Prepare and Deliver One OA Certificate Scan')
        self.store.link_artifact(task_id=self.certificate['task_id'], user_subject='user-a', artifact={
            'artifact_type': 'certificate_scan', 'source_ref': 'legacy', 'filename': 'certificate.pdf',
            'content_type': 'application/pdf', 'byte_size': 10,
            'download_url': 'https://example.test/download/legacy/file', 'expires_at': '2099-01-01T00:00:00+00:00'})
        self.orphan = task('orphan', 'Old task shell')
        self.waiting = task('waiting', 'Input task')
        self.store.link_interaction(task_id=self.waiting['task_id'], user_subject='user-a',
            interaction_record={'interaction_id': 'fields-a', 'user_subject': 'user-a'},
            interaction={'interactionId': 'fields-a', 'type': 'business_input', 'state': 'pending'})
        with self.store._connect() as db:
            db.execute("UPDATE client_endpoints SET client_type='web'")
            db.execute("UPDATE agent_tasks SET created_at='2000-01-01T00:00:00+00:00', updated_at='2000-01-01T00:00:00+00:00' WHERE task_id=?", (self.orphan['task_id'],))
            db.execute('UPDATE task_interactions SET last_state=NULL, last_observed_at=NULL')

    def snapshot(self):
        with sqlite3.connect(self.db) as db:
            return {table: db.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall() for table in
                    ('agent_tasks', 'task_interactions', 'task_events', 'task_subscriptions', 'notification_outbox')}

    def test_schema_only_open_preserves_rows_and_explicit_maintenance_is_idempotent(self):
        before = self.snapshot()
        reopened = TaskHubStore(self.db, maintain_on_startup=False)
        self.assertEqual(self.snapshot(), before)
        reopened.run_startup_maintenance()
        self.assertEqual(reopened.get_task(self.certificate['task_id'], user_subject='user-a')['status'], 'succeeded')
        self.assertEqual(reopened.get_task(self.orphan['task_id'], user_subject='user-a')['status'], 'expired')
        self.assertEqual(reopened.get_task(self.waiting['task_id'], user_subject='user-a')['status'], 'waiting_user')
        with reopened._connect() as db:
            self.assertEqual(db.execute('SELECT last_state FROM task_interactions').fetchone()[0], 'pending')
            self.assertEqual(db.execute("SELECT COUNT(*) FROM notification_outbox WHERE state='pending'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM task_subscriptions WHERE state='active'").fetchone()[0], 0)
        after = self.snapshot()
        reopened.run_startup_maintenance()
        self.assertEqual(self.snapshot(), after)

    def test_all_repairs_share_one_connection_and_rollback_on_late_failure(self):
        before = self.snapshot()
        methods = ('_backfill_task_interaction_observations', '_repair_terminal_task_statuses',
                   '_expire_orphan_task_shells', '_reconcile_pull_based_deliveries')
        connections = []
        def wrapped(name, original):
            def call(connection):
                connections.append(connection)
                result = original(connection)
                if name == methods[-1]:
                    self.assertTrue(connection.in_transaction)
                    self.assertEqual(connection.execute('SELECT status FROM agent_tasks WHERE task_id=?', (self.orphan['task_id'],)).fetchone()[0], 'expired')
                    raise RuntimeError('late maintenance failure')
                return result
            return call
        with ExitStack() as stack:
            for name in methods:
                stack.enter_context(patch.object(self.store, name, side_effect=wrapped(name, getattr(self.store, name))))
            with self.assertRaisesRegex(RuntimeError, 'late maintenance failure'):
                self.store.run_startup_maintenance()
        self.assertEqual(len(connections), 4)
        self.assertTrue(all(c is connections[0] for c in connections))
        self.assertEqual(self.snapshot(), before)
        self.store.run_startup_maintenance()
        self.assertNotEqual(self.snapshot(), before)

    def sessions(self):
        registry = SessionRegistry(self.db, self.root / 'profiles')
        for subject, state in [('active', 'active'), ('expired', 'expired')]:
            item = registry.get_or_create(user_subject=subject, system_id='oa')
            with registry._connect() as db:
                db.execute('UPDATE sessions SET state=?, last_user_activity_at=NULL, expired_at=NULL WHERE session_id=?', (state, item['session_id']))
        return registry

    def test_session_schema_only_then_backfill_without_login_events(self):
        registry = self.sessions()
        schema_only = SessionRegistry(self.db, registry.profile_root, maintain_on_startup=False)
        self.assertIsNone(schema_only.find(user_subject='active', system_id='oa')['last_user_activity_at'])
        with registry._connect() as db:
            events = db.execute('SELECT * FROM session_events').fetchall()
        schema_only.run_startup_maintenance()
        for subject, field in [('active', 'last_user_activity_at'), ('expired', 'expired_at')]:
            record = registry.find(user_subject=subject, system_id='oa')
            self.assertEqual(record[field], record['updated_at'])
        schema_only.run_startup_maintenance()
        with registry._connect() as db:
            self.assertEqual(db.execute('SELECT * FROM session_events').fetchall(), events)

    def test_session_backfills_rollback_together(self):
        registry = self.sessions()
        with registry._connect() as db:
            db.execute("CREATE TRIGGER fail_expired_backfill BEFORE UPDATE OF expired_at ON sessions WHEN OLD.state='expired' BEGIN SELECT RAISE(ABORT, 'fixture failure'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'fixture failure'):
            registry.run_startup_maintenance()
        self.assertIsNone(registry.find(user_subject='active', system_id='oa')['last_user_activity_at'])
        self.assertIsNone(registry.find(user_subject='expired', system_id='oa')['expired_at'])
