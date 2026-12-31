"""Real central stores and plan runner; all downstream systems are simulated."""
from tests.authorization_fixtures import authorized_service, grant_permissions
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from agentbridge.adapters import taihua, smartlight
from agentbridge.core.capability import CapabilityRegistry
from agentbridge.core.central_service import CentralCapabilityService
from agentbridge.core.field_submissions import FieldSubmissionStateError
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.core.task_plan_runtime import TaskPlanRuntime
from agentbridge.core.task_plans import step_idempotency_key
from agentbridge.core.tasks import TaskHubStore, TaskNotFound
from tests import test_central_service as central_fixtures
from tests import test_taihua_adapter as taihua_fixtures
from tests import test_task_plan_runtime as runtime_fixtures


class PlanWriteBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        worker = central_fixtures.FakeWorker()
        self.service = authorized_service(
            home=Path(self.temp.name), base_url=central_fixtures.BASE_URL,
            taihua_base_url="http://taihua.example.test", worker_factory=lambda *_: worker,
        )
        self.service._worker_factories_by_system["taihua"] = lambda *_: worker
        for system in ("oa", "taihua"):
            session = self.service.sessions.get_or_create(
                user_subject="user-a", system_id=system, expected_principal_ref="Alice",
            )
            self.service.sessions.activate(session["session_id"], observed_principal_ref="Alice")
            self.service.session_states.save(session["session_id"], {"cookies": []})
        self.write = taihua_fixtures.FakeWriteAdapter()
        self.service._adapters_by_system["taihua"] = self.write
        self.tokens = McpIdentityTokenStore(self.service.db_path)
        self.origin = self.tokens.issue(user_subject="user-a", expected_principal_ref="Alice",
            ttl_seconds=300)
        self.other = self.tokens.issue(user_subject="user-a", expected_principal_ref="Alice",
            )
        self.origin = self.tokens.resolve_client(self.origin["token_id"])
        self.other = self.tokens.resolve_client(self.other["token_id"])
        self.service.set_task_plan_authority_resolver(
            lambda token, scopes: self.tokens.resolve_client(token, required_scopes=scopes))
        self.read_calls = 0

    def new_task(self, key):
        return self.service.ensure_host_task(user_subject="user-a", token_id=self.origin["token_id"],
            agent_host="test-host", host_task_key=key, endpoint_key="audit-endpoint", client_type="web",
            external_subject="user-a", conversation_ref="audit", title="离线组合任务")["task"]["taskId"]

    def read(self, name, _worker, _arguments):
        self.read_calls += 1
        collection = "done" if ".done." in name else "sent"
        return {"collection": collection, "items": [{"affair_id": collection, "title": "离线事项",
            "date": "2026-08-30", "category": "审批"}], "coverage": {
                "status": "complete", "queryApplied": True, "dateBasis": "processed_at" if collection == "done" else "initiated_at",
                "requestedRange": {"start": "2026-08-30", "end": "2026-08-30"},
                "scannedCount": 1, "matchedCount": 1, "hasMore": False, "completionReason": "test",
                "observedAt": "2026-08-31T09:00:00+08:00", "queryHash": "sha256:" + collection}}

    def start(self):
        self.task_id = self.new_task("composed")
        proposal = {"schemaVersion": "agentbridge.task-plan.proposal.v2", "goal": "汇总事项并写日志",
            "constraints": {"temporal": {"kind": "absolute_range", "start": "2026-08-30", "end": "2026-08-30"}},
            "steps": [
                {"stepKey": "done", "kind": "capability", "capabilityName": "oa.workflow.done.list"},
                {"stepKey": "sent", "kind": "capability", "capabilityName": "oa.workflow.sent.list"},
                {"stepKey": "merge", "kind": "transform", "transformName": "merge_work_items.v1",
                 "dependsOn": ["done", "sent"], "bindings": {"sources": {"mode": "many", "items": [
                     {"step": "done", "pointer": ""}, {"step": "sent", "pointer": ""}]}}},
                {"stepKey": "draft", "kind": "transform", "transformName": "work_items_to_log_draft.v2",
                 "dependsOn": ["merge"], "bindings": {"bundle": {"mode": "single", "step": "merge", "pointer": ""}}},
                {"stepKey": "write", "kind": "capability", "capabilityName": "taihua.work_log.create.prepare",
                 "dependsOn": ["draft"], "arguments": {"log_date": "2026-08-30", "hours": 1},
                 "bindings": {"content": {"mode": "single", "step": "draft", "pointer": "/draft"}}},
            ]}
        with patch.object(self.service.adapter, "invoke_capability", side_effect=self.read):
            self.waiting = self.service.prepare_task_plan(user_subject="user-a", task_id=self.task_id,
                proposal=proposal, granted_scopes=self.origin["scopes"], authority_identity=self.origin,
                idempotency_key="plan")
        self.assertEqual(self.waiting["status"], "requires_user_action", self.waiting)
        self.plan_id = self.waiting["plan"]["planId"]
        return self.waiting

    def fields(self):
        submission = self.waiting["nextAction"]["inputSubmissionId"]
        csrf = self.service.field_submissions.issue_csrf(submission)
        self.service.field_submissions.submit(submission, csrf_token=csrf, csrf_cookie=csrf,
            values={"log_date": "2026-08-30", "hours": 1, "content": "离线日志", "project": ""})

    def resume(self, response):
        return self.service.resume_interaction(user_subject="user-a", interaction_id=response["interaction"]["interactionId"])

    def authorize(self):
        self.fields()
        self.authorization = self.resume(self.waiting)
        self.assertEqual(self.authorization["status"], "requires_user_action", self.authorization)
        self.auth_id = self.authorization["nextAction"]["authorizationId"]
        csrf = self.service.write_authorizations.issue_csrf(self.auth_id)
        self.service.write_authorizations.decide(self.auth_id, decision="approve", csrf_token=csrf, csrf_cookie=csrf)

    def cancel_from_other_thread(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(self.service.cancel_task_plan, user_subject="user-a", plan_id=self.plan_id).result(timeout=5)

    def test_plan_details_allow_bound_transforms_but_recheck_source_permissions(self):
        self.start()
        self.service.require_task_result_access(user_subject="user-a", task_id=self.task_id)
        snapshot = self.service.get_host_task_snapshot(user_subject="user-a", agent_host="test-host",
            endpoint_key="audit-endpoint", task_id=self.task_id)
        self.assertEqual(snapshot["plan"]["state"], "waiting_user")
        self.assertIsNotNone(snapshot["interaction"])
        grant_permissions(self.service.user_grants, "user-a", ["taihua.work_log.create"])
        with self.assertRaises(PermissionError):
            self.service.require_task_result_access(user_subject="user-a", task_id=self.task_id)

    def test_workspace_reopens_only_the_current_work_log_card_after_host_timeout(self):
        from agentbridge.workspace.application import WorkspaceApplication
        from tests.test_workspace import FakeGateway, _create_account

        account = _create_account(self.service, user_subject="user-a", username="alice", endpoint_key="telegram:*:alice")
        app = WorkspaceApplication(service=self.service, gateway=FakeGateway())
        self.addCleanup(app.close)
        with patch.object(app, "_ensure_dispatch_worker"):
            app.send_chat_stream(account, message="合成日志", idempotency_key="initial-request").close()
        dispatch = app.store.claim_next_host_dispatch(account_id=account["account_id"], claim_owner="fixture")
        dispatch = app.store.mark_host_dispatch_accepted(dispatch["dispatch_id"], claim_token=dispatch["claim_token"],
                                                          run_id="work-log-run")
        task, _ = self.service.tasks.ensure_task(user_subject="user-a", agent_host=dispatch["agent_host"],
            origin_endpoint_id=dispatch["origin_endpoint_id"], host_task_key=dispatch["accepted_run_id"],
            active_conversation_ref=dispatch["conversation_ref"], title="合成组合任务")
        with patch.object(self, "new_task", return_value=task["task_id"]):
            self.start()
        app._finish_result_unknown(dispatch, account)
        event = app.store.list_host_dispatch_events(dispatch["dispatch_id"])[-1]["payload"]
        self.assertEqual(event["waitingTaskId"], self.task_id)

        def available():
            detail = app.open_original_task(account, event["waitingTaskId"])
            return [item["interactionId"] for item in detail["interactions"] if item["presentation"].get("url")]

        self.assertEqual(available(), [self.waiting["interaction"]["interactionId"]])
        self.fields()
        self.assertEqual(available(), [])
        authorization = self.resume(self.waiting)
        self.assertEqual(available(), [authorization["interaction"]["interactionId"]])
        self.assertEqual(self.cancel_from_other_thread()["status"], "canceled")
        self.assertEqual(available(), [])
        self.assertIsNone(self.write.created_payload)
        self.assertEqual(self.read_calls, 2)
        from agentbridge.core.workspace_sync_diagnostics import message_latency
        from agentbridge.core.tasks import TaskNotFound
        with self.assertRaises(TaskNotFound):
            app.open_original_task(account, "00000000-0000-0000-0000-000000000000")
        with self.service.tasks._connect() as db:
            report = message_latency(db)
        self.assertEqual(report["opened"], {"attempts": 5, "succeeded": 4})
        self.assertEqual(report["dispatches"], [{"host": dispatch["agent_host"], "terminal": 1,
                                                 "unknown": 1, "timeout": 0}])
        first, = [r for r in report["rows"] if r["stage"] == "first_card"]
        self.assertEqual(first["sample_count"], 1)
        self.assertNotIn(self.task_id, str(report))

    repeat_request = "把我在 2026 年 8 月 30 日的 OA 已办和已发填成 1 小时工作日志，先给我填写卡核对，不提交。"

    def workspace_log(self, *, telegram=False):
        from agentbridge.workspace.application import WorkspaceApplication
        from tests.test_workspace import FakeGateway, _create_account

        account = _create_account(self.service, user_subject="user-a", username="alice", endpoint_key="telegram:*:alice")
        app = WorkspaceApplication(service=self.service, gateway=FakeGateway())
        self.addCleanup(app.close)
        if telegram:
            from tests.test_workspace_query_projection import register
            token = self.origin["token_id"]
            register(self.service, "user-a", "openclaw", "openclaw-gateway", token)
            endpoint, _ = self.service.tasks.ensure_endpoint(user_subject="user-a", token_id=token, agent_host="openclaw",
                endpoint_key="telegram:default:501", client_type="telegram", external_subject="501", account_id="default",
                conversation_ref="agent:main:telegram:direct:501", route={"channel":"telegram","to":"501","accountId":"default"},
                capabilities=["timeline_message","trusted_interaction"])
        else:
            endpoint = {"endpoint_id": account["endpoint_id"], "conversation_ref": account["openclaw_session_key"]}

        def prepare(key):
            task, _ = self.service.tasks.ensure_task(user_subject="user-a", agent_host="openclaw",
                origin_endpoint_id=endpoint["endpoint_id"], host_task_key=key,
                active_conversation_ref=endpoint["conversation_ref"], title="合成组合任务")
            with patch.object(self, "new_task", return_value=task["task_id"]):
                self.start()
        prepare("original")
        return account, app, endpoint, prepare

    def test_read_only_original_status_does_not_offer_a_new_card(self):
        account, app, _, _ = self.workspace_log()
        with patch.object(app, "_ensure_dispatch_worker"):
            list(app.send_chat_stream(account, message="查看2026年8月30日工作日志填写卡的状态", idempotency_key="status"))
        entries = app.list_timeline(account, entry_type="chat_message")
        self.assertEqual(entries[0]["workLogRecovery"], {"state": "waiting_status"})
        self.assertIsNone(app.store.claim_next_host_dispatch(account_id=account["account_id"], claim_owner="fixture"))

    def test_runtime_inspection_recognizes_only_proven_local_work_log_replies(self):
        account, app, _, _ = self.workspace_log()
        with patch.object(app, "_ensure_dispatch_worker"):
            for key, question, answer in (
                ("local-hit", self.repeat_request, "核对当天工作日志"),
                ("local-miss", "找回2026-08-29的工作日志填写卡", "没有找到"),
            ):
                events = list(app.send_chat_stream(account, message=question, idempotency_key=key))
                self.assertEqual(events[-1]["state"], "final")
                self.assertIn(answer, events[-1]["text"])
                self.assertFalse(any(event["type"] == "accepted" for event in events))

        def mismatches(path):
            return TaskHubStore.inspect_runtime(path)["isolation"]["violations"]["host_dispatch_acceptance_mismatch"]

        self.assertEqual(mismatches(self.service.db_path), 0)
        question = " WHERE dedupe_key='message:workspace:user:local-hit'"
        answer = " WHERE dedupe_key='message:workspace:assistant:local-hit'"
        dispatch = " WHERE idempotency_key='local-hit'"
        terminal = (" WHERE event_name='host_dispatch_completed' AND dispatch_id IN "
                    "(SELECT dispatch_id FROM agent_host_dispatches" + dispatch + ")")
        wrong_endpoint = ("UPDATE user_timeline SET source_endpoint_id=(SELECT endpoint_id FROM client_endpoints "
                          "WHERE user_subject='user-a' AND client_type='telegram' LIMIT 1)")
        mutations = {
            "missing question": "DELETE FROM user_timeline" + question,
            "different question endpoint": wrong_endpoint + question,
            "unrelated question": "UPDATE user_timeline SET text='查询本人待办'" + question,
            "missing reply": "DELETE FROM user_timeline" + answer,
            "different reply endpoint": wrong_endpoint + answer,
            "different reply": "UPDATE user_timeline SET text='其他回复'" + answer,
            "sent": "UPDATE agent_host_dispatches SET request_sent_at=created_at" + dispatch,
            "attempted": "UPDATE agent_host_dispatches SET attempt_count=1" + dispatch,
            "missing terminal": "DELETE FROM agent_host_dispatch_events" + terminal,
            "wrong run": "UPDATE agent_host_dispatch_events SET payload_json=json_set(payload_json,'$.runId','local-miss')" + terminal,
            "forged payload": "UPDATE agent_host_dispatch_events SET payload_json=json_set(payload_json,'$.text','其他回复')" + terminal,
            "accepted without run": "UPDATE agent_host_dispatches SET state='accepted'" + dispatch,
            "run without time": "UPDATE agent_host_dispatches SET accepted_run_id=idempotency_key" + dispatch,
        }
        # inspect_runtime opens its own read-only connection. Corrupt one committed
        # copy at a time while retaining an independent genuine reply as a control.
        snapshot = Path(self.temp.name) / "inspection.sqlite3"
        with self.service.tasks._connect() as source:
            for label, mutation in mutations.items():
                with self.subTest(label=label):
                    with closing(sqlite3.connect(snapshot)) as copy:
                        source.backup(copy)
                        self.assertEqual(copy.execute(mutation).rowcount, 1)
                        copy.commit()
                    self.assertEqual(mismatches(snapshot), 1)

    def test_workspace_recovers_only_one_original_work_log(self):
        account, app, _, prepare = self.workspace_log()
        with patch.object(app, "_ensure_dispatch_worker"):
            for _ in range(2):
                events = list(app.send_chat_stream(account, message=self.repeat_request, idempotency_key="repeat"))
                self.assertEqual(events[-1]["state"], "final")
                self.assertNotIn(self.task_id, str(events))
        self.assertIsNone(app.store.claim_next_host_dispatch(account_id=account["account_id"], claim_owner="fixture"))

        def recovery():
            question, answer = app.list_timeline(account, entry_type="chat_message")
            self.assertNotIn("workLogRecovery", answer)
            return question.get("workLogRecovery")

        self.assertEqual(recovery(), {"state":"waiting", "taskId":self.task_id})
        self.assertEqual(self.read_calls, 2)
        self.assertIsNone(self.write.created_payload)
        with self.service.tasks._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM business_drafts").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM write_authorizations").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM task_plans").fetchone()[0], 1)
        with patch.object(self.service.field_submissions, "clock", return_value=datetime.now(timezone.utc)+timedelta(days=1)):
            self.assertEqual(recovery(), {"state":"expired"})
        with patch.object(app.store, "_view_instance_id", return_value="other-instance"):
            self.assertEqual(app.list_timeline(account, entry_type="chat_message"), [])
        self.fields()
        self.assertEqual(recovery(), {"state":"changed"})
        self.assertEqual(self.resume(self.waiting)["status"], "requires_user_action")
        self.assertEqual(recovery(), {"state":"changed"})
        self.assertIsNone(self.write.created_payload)
        prepare("second")
        with patch.object(app, "_ensure_dispatch_worker"):
            app.send_chat_stream(account, message="找回2026-08-30的工作日志填写卡", idempotency_key="again").close()
        self.assertEqual(app.list_timeline(account, entry_type="chat_message")[-2]["workLogRecovery"], {"state":"ambiguous"})

    def test_workspace_repeat_never_reopens_unknown_or_revoked_work_log(self):
        account, app, _, _ = self.workspace_log()
        with patch.object(app, "_ensure_dispatch_worker"):
            app.send_chat_stream(account, message=self.repeat_request, idempotency_key="repeat").close()

        def recovery():
            return app.list_timeline(account, entry_type="chat_message")[0]["workLogRecovery"]

        with self.service.tasks._connect() as db:
            db.execute("UPDATE agent_tasks SET status='outcome_unknown' WHERE task_id=?", (self.task_id,))
        self.assertEqual(recovery(), {"state":"unknown"})
        with self.service.tasks._connect() as db:
            db.execute("UPDATE agent_tasks SET status='waiting_user' WHERE task_id=?", (self.task_id,))
        self.tokens.revoke(self.origin["token_id"])
        self.assertEqual(recovery(), {"state":"unavailable"})
        self.assertFalse(any(card["presentation"].get("url") for card in app.task_detail(account, self.task_id)["interactions"]))
        self.assertIsNone(self.write.created_payload)

    def test_workspace_work_log_different_intent_or_date_still_dispatches(self):
        account, app, _, _ = self.workspace_log()
        with patch.object(app, "_ensure_dispatch_worker"):
            for index, text in enumerate((self.repeat_request.replace("30 日", "31 日"),
                    self.repeat_request.replace("1 小时", "2 小时"), self.repeat_request + "再提交。",
                    "找回同事2026-08-30的工作日志填写卡", "找回2026-02-30的工作日志填写卡")):
                app.send_chat_stream(account, message=text, idempotency_key=f"other-{index}").close()
                dispatch, = app.list_chat_dispatches(account)
                self.assertEqual(dispatch["state"], "queued")
                app.store.cancel_host_dispatch(dispatch["dispatchId"], user_subject=account["user_subject"])
        self.assertFalse(any("workLogRecovery" in e for e in app.list_timeline(account, entry_type="chat_message")))

    def test_private_lookup_reuses_only_the_verified_original_without_preparing(self):
        from agentbridge.workspace.work_log_recovery import telegram_original
        _, _, endpoint, prepare = self.workspace_log(telegram=True)
        token = self.origin["token_id"]
        with self.service.tasks._connect() as db:
            registration = db.execute("""SELECT registration_id,accepted_level FROM agent_host_registrations
                WHERE token_id=? AND agent_host='openclaw' AND user_subject='user-a'""", (token,)).fetchone()
        scope = dict(subject="user-a", token=token, host="openclaw", host_instance="openclaw-gateway",
                     endpoint_key=endpoint["endpoint_key"], pairing_protocol=None,
                     registration={"registrationId":registration[0], "acceptedLevel":registration[1]})
        def resolve(text):
            return telegram_original(self.service, text=text, **scope)
        for text in (self.repeat_request, "请找回我的2026年8月30日工作日志填写卡。",
                     "继续我在 2026 年 8 月 30 日那次工作日志填报，带我回到原来的待填写卡，不新建、不提交。"):
            self.assertEqual(resolve(text), {"status":"waiting", "taskId":self.task_id, "lookupOnly":False,
                             "interactionId":self.waiting["interaction"]["interactionId"], "endpointId":endpoint["endpoint_id"]})
        self.assertTrue(resolve("我这边等超时了，请核对2026年8月30日那张工作日志原卡是否还在等我填写。只查原任务状态，不重做，不提交。")["lookupOnly"])
        self.assertEqual(resolve("打开2026-08-31工作日志填写卡")["status"], "not_found")
        self.assertEqual(resolve(self.repeat_request.replace("30 日","31 日"))["status"], "new")
        self.assertEqual(resolve("仅查看已办")["status"], "ordinary")
        with self.assertRaises(PermissionError):
            telegram_original(self.service, text=self.repeat_request, **{**scope, "token":"different"})
        with self.service.tasks._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM task_plans").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM write_authorizations").fetchone()[0], 0)
        self.assertEqual(self.read_calls, 2)
        prepare("second")
        self.assertEqual(resolve(self.repeat_request)["status"], "ambiguous")
        self.assertIsNone(self.write.created_payload)

    def test_openclaw_private_repeat_requires_current_receipt(self):
        account, app, endpoint, _ = self.workspace_log(telegram=True)
        self.service.append_host_timeline_message(user_subject="user-a", token_id=self.origin["token_id"],
            agent_host="openclaw", host_instance_id="openclaw-gateway", endpoint_key=endpoint["endpoint_key"],
            client_type="telegram", external_subject="501", account_id=None, conversation_ref=endpoint["conversation_ref"],
            route={"channel":"telegram","to":"501"}, role="user", projection_v2=True,
            message_key="tg:repeat", text=self.repeat_request)

        def recovery():
            return app.list_timeline(account, entry_type="chat_message")[0].get("workLogRecovery")

        self.assertEqual(recovery(), {"state":"waiting", "taskId":self.task_id})
        self.assertEqual([card["interactionId"] for card in app.task_detail(account, self.task_id)["interactions"]
                          if card["presentation"].get("url")], [self.waiting["interaction"]["interactionId"]])
        with self.service.tasks._connect() as db:
            db.execute("UPDATE telegram_history_receipts SET text_sha='other'")
        self.assertIsNone(recovery())
        self.assertEqual(self.read_calls, 2)
        self.assertIsNone(self.write.created_payload)

    def test_cancel_retires_pending_field_card_and_prevents_submission(self):
        self.start()
        submission = self.waiting["nextAction"]["inputSubmissionId"]
        csrf = self.service.field_submissions.issue_csrf(submission)
        self.assertEqual(self.cancel_from_other_thread()["status"], "canceled")
        with self.assertRaises(FieldSubmissionStateError):
            self.service.field_submissions.submit(submission, csrf_token=csrf, csrf_cookie=csrf,
                values={"log_date": "2026-08-30", "hours": 1, "content": "test", "project": ""})
        self.assertEqual(self.service.field_submissions.get(submission)["state"], "superseded")
        observed = self.service.get_interaction(user_subject="user-a", interaction_id=self.waiting["interaction"]["interactionId"])
        self.assertEqual(observed["interaction"]["state"], "superseded")
        self.assertEqual(self.service.tasks.get_task(self.task_id, user_subject="user-a")["status"], "canceled")

    def start_atomic(self):
        self.task_id = self.new_task("atomic")
        self.waiting = self.service.invoke(user_subject="user-a", task_id=self.task_id,
            capability_name="taihua.work_log.create.prepare", arguments={
                "log_date": "2026-08-30", "hours": 1, "content": "独立日志", "project": ""})
        self.assertEqual(self.waiting["status"], "requires_user_action", self.waiting)

    def test_task_cancel_routes_plan_id_and_rejects_foreign_user(self):
        self.start()
        with self.assertRaises(TaskNotFound):
            self.service.cancel_unsubmitted_task(user_subject="user-b", task_id=self.task_id)
        result = self.service.cancel_unsubmitted_task(user_subject="user-a", task_id=self.task_id)
        self.assertEqual(result["status"], "canceled")
        self.assertEqual(self.service.task_plans.get(self.plan_id, user_subject="user-a")["state"], "canceled")

    def test_task_cancel_retires_atomic_field_card_and_is_idempotent(self):
        self.start_atomic()
        submission = self.waiting["nextAction"]["inputSubmissionId"]
        for _ in range(2):
            result = self.service.cancel_unsubmitted_task(user_subject="user-a", task_id=self.task_id)
            self.assertEqual(result["status"], "succeeded")
            self.assertFalse(result["businessWriteOccurred"])
        self.assertEqual(self.service.field_submissions.get(submission)["state"], "superseded")
        with self.assertRaises(FieldSubmissionStateError):
            self.fields()
        self.service.get_interaction(user_subject="user-a", interaction_id=self.waiting["interaction"]["interactionId"])
        self.assertEqual(self.service.tasks.get_task(self.task_id, user_subject="user-a")["status"], "canceled")
        self.assertIsNone(self.write.created_payload)

    def test_task_cancel_refuses_already_submitted_atomic_fields(self):
        self.start_atomic()
        self.fields()
        result = self.service.cancel_unsubmitted_task(user_subject="user-a", task_id=self.task_id)
        self.assertEqual(result["error"]["code"], "TASK_ACTION_ALREADY_STARTED")
        self.assertEqual(self.service.field_submissions.get(self.waiting["nextAction"]["inputSubmissionId"])["state"], "submitted")

    def test_poll_between_resource_retirement_and_task_cancel_keeps_a_terminal_result(self):
        self.start_atomic()
        cancel = self.service.tasks.cancel_task
        def observe_then_cancel(**kwargs):
            self.service.get_interaction(user_subject="user-a",
                interaction_id=self.waiting["interaction"]["interactionId"])
            return cancel(**kwargs)
        with patch.object(self.service.tasks, "cancel_task", side_effect=observe_then_cancel):
            result = self.service.cancel_unsubmitted_task(user_subject="user-a", task_id=self.task_id)
        self.assertEqual(result["status"], "succeeded")
        self.assertFalse(result["businessWriteOccurred"])
        self.assertEqual(self.service.tasks.get_task(self.task_id, user_subject="user-a")["status"], "superseded")
        self.assertIsNone(self.write.created_payload)

    def test_task_cancel_pending_atomic_authorization_but_not_approved(self):
        self.start_atomic()
        self.fields()
        authorization = self.resume(self.waiting)
        auth_id = authorization["nextAction"]["authorizationId"]
        result = self.service.cancel_unsubmitted_task(user_subject="user-a", task_id=self.task_id)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(self.service.write_authorizations.get(auth_id)["state"], "superseded")

    def test_task_cancel_does_not_revoke_approved_atomic_authorization(self):
        self.start_atomic()
        self.authorize()
        before = self.service.tasks.get_task(self.task_id, user_subject="user-a")
        self.assertEqual(before["status"], "active")  # Real post-decision observation has already run.
        result = self.service.cancel_unsubmitted_task(user_subject="user-a", task_id=self.task_id)
        self.assertEqual(result["error"]["code"], "TASK_ACTION_ALREADY_STARTED")
        self.assertEqual(self.service.write_authorizations.get(self.auth_id)["state"], "approved")
        self.assertIsNone(self.service.write_authorizations.get(self.auth_id)["commit_operation_id"])
        self.assertEqual(self.service.tasks.get_task(self.task_id, user_subject="user-a"), before)
        self.assertIsNone(self.write.created_payload)

    def test_task_cancel_recognizes_observed_submitted_fields_without_retiring_them(self):
        self.start_atomic()
        self.fields()
        self.service.get_interaction(user_subject="user-a", interaction_id=self.waiting["interaction"]["interactionId"])
        before = self.service.tasks.get_task(self.task_id, user_subject="user-a")
        self.assertEqual(before["status"], "active")
        result = self.service.cancel_unsubmitted_task(user_subject="user-a", task_id=self.task_id)
        self.assertEqual(result["error"]["code"], "TASK_ACTION_ALREADY_STARTED")
        submission = self.service.field_submissions.get(self.waiting["nextAction"]["inputSubmissionId"])
        self.assertEqual(submission["state"], "submitted")
        self.assertIsNone(submission["consume_operation_id"])
        self.assertEqual(self.service.tasks.get_task(self.task_id, user_subject="user-a"), before)
        self.assertIsNone(self.write.created_payload)

    def test_cancel_classification_keeps_other_task_statuses_non_cancelable(self):
        self.start_atomic()
        self.authorize()
        for status in ("running", "outcome_unknown", "succeeded", "failed"):
            with self.subTest(status=status):
                with self.service.tasks._connect() as connection:
                    connection.execute("UPDATE agent_tasks SET status=? WHERE task_id=?", (status, self.task_id))
                result = self.service.cancel_unsubmitted_task(user_subject="user-a", task_id=self.task_id)
                self.assertEqual(result["error"]["code"], "TASK_NOT_CANCELABLE")
                self.assertEqual(self.service.write_authorizations.get(self.auth_id)["state"], "approved")
                self.assertIsNone(self.service.write_authorizations.get(self.auth_id)["commit_operation_id"])
        self.assertIsNone(self.write.created_payload)

    def test_cancel_classification_does_not_admit_active_pending_or_missing_cards(self):
        self.start_atomic()
        submission_id = self.waiting["nextAction"]["inputSubmissionId"]
        with self.service.tasks._connect() as connection:
            connection.execute("UPDATE agent_tasks SET status='active' WHERE task_id=?", (self.task_id,))
        for interaction_id in (self.waiting["interaction"]["interactionId"], None):
            with self.subTest(interaction_id_present=interaction_id is not None):
                with self.service.tasks._connect() as connection:
                    connection.execute("UPDATE agent_tasks SET current_interaction_id=? WHERE task_id=?", (interaction_id, self.task_id))
                result = self.service.cancel_unsubmitted_task(user_subject="user-a", task_id=self.task_id)
                self.assertEqual(result["error"]["code"], "TASK_NOT_CANCELABLE")
                self.assertEqual(self.service.field_submissions.get(submission_id)["state"], "pending")
        self.assertIsNone(self.write.created_payload)

    def test_cancel_classification_rejects_wrong_task_link_and_foreign_interaction(self):
        self.start_atomic()
        self.authorize()
        other_task = self.new_task("unlinked-active-task")
        interaction_id = self.authorization["interaction"]["interactionId"]
        with self.service.tasks._connect() as connection:
            connection.execute("UPDATE agent_tasks SET status='active',current_interaction_id=? WHERE task_id=?",
                               (interaction_id, other_task))
        result = self.service.cancel_unsubmitted_task(user_subject="user-a", task_id=other_task)
        self.assertEqual(result["error"]["code"], "TASK_NOT_CANCELABLE")
        foreign = self.service.interactions.register(interaction_type="execution_authorization", user_subject="user-b",
            system_id="taihua", session_id="foreign-session", resource_id="foreign-authorization",
            title="合成外部交互", message="合成不匹配关联", display={}, resume_spec={"kind": "capability"},
            created_at=datetime.now(timezone.utc).isoformat(), expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat())
        with self.service.tasks._connect() as connection:
            connection.execute("UPDATE agent_tasks SET current_interaction_id=? WHERE task_id=?", (foreign["interaction_id"], other_task))
            connection.execute("INSERT INTO task_interactions VALUES (?,?,?,?,?,?)",
                (other_task, foreign["interaction_id"], "user-a", foreign["created_at"], "completed", foreign["created_at"]))
        result = self.service.cancel_unsubmitted_task(user_subject="user-a", task_id=other_task)
        self.assertEqual(result["error"]["code"], "TASK_NOT_CANCELABLE")
        with self.assertRaises(TaskNotFound):
            self.service.cancel_unsubmitted_task(user_subject="user-b", task_id=self.task_id)
        self.assertEqual(self.service.write_authorizations.get(self.auth_id)["state"], "approved")
        self.assertIsNone(self.service.write_authorizations.get(self.auth_id)["commit_operation_id"])
        self.assertIsNone(self.write.created_payload)

    def test_cancel_classification_preserves_an_already_consumed_authorization(self):
        self.start_atomic()
        self.authorize()
        authorization = self.service.write_authorizations.get(self.auth_id)
        self.service.write_authorizations.consume(self.auth_id,
            **{key: authorization[key] for key in ("user_subject", "system_id", "session_id", "capability_name", "capability_version")},
            commit_operation_id="synthetic-existing-commit")
        before = self.service.tasks.get_task(self.task_id, user_subject="user-a")
        self.assertEqual(before["status"], "active")
        result = self.service.cancel_unsubmitted_task(user_subject="user-a", task_id=self.task_id)
        self.assertEqual(result["error"]["code"], "TASK_ACTION_ALREADY_STARTED")
        current = self.service.write_authorizations.get(self.auth_id)
        self.assertEqual(current["state"], "consumed")
        self.assertEqual(current["commit_operation_id"], "synthetic-existing-commit")
        self.assertEqual(self.service.tasks.get_task(self.task_id, user_subject="user-a"), before)
        self.assertIsNone(self.write.created_payload)

    def test_composed_executor_uses_current_guards_in_the_authorization_transaction(self):
        self.start()
        self.authorize()
        skill_guard = self.service.guard_skill_authorization
        plan_guard = self.service.task_plans.guard_authorization_consumption
        connections = []

        def guard_skill(connection, authorization_id, user_subject):
            self.assertTrue(connection.in_transaction)
            connections.append(connection)
            skill_guard(connection, authorization_id, user_subject)

        def guard_plan(connection, **kwargs):
            self.assertIs(connection, connections[0])
            plan_guard(connection, **kwargs)

        def commit(*_, enter_commit_boundary):
            enter_commit_boundary()
            return {"status": "created", "verification": {"matched": True}}

        with patch.object(self.service, "guard_skill_authorization", side_effect=guard_skill) as skill, \
                patch.object(self.service.task_plans, "guard_authorization_consumption", side_effect=guard_plan) as plan, \
                patch("agentbridge.core.write_catalog.commit_taihua_work_log_create", side_effect=commit):
            result = self.resume(self.authorization)
        self.assertEqual(result["status"], "succeeded")
        skill.assert_called_once()
        plan.assert_called_once()
        self.assertEqual(self.service.write_authorizations.get(self.auth_id)["state"], "consumed")

    def test_cancel_before_commit_wins_against_real_authorization_consumption(self):
        self.start()
        self.authorize()
        effects = []
        def commit(*_, enter_commit_boundary):
            self.assertEqual(self.cancel_from_other_thread()["status"], "canceled")
            enter_commit_boundary()
            effects.append(True)
        with patch("agentbridge.core.write_catalog.commit_taihua_work_log_create", side_effect=commit):
            result = self.resume(self.authorization)
        self.assertEqual(result["status"], "canceled")
        self.assertEqual(effects, [])
        self.assertEqual(self.service.write_authorizations.get(self.auth_id)["state"], "superseded")

    def test_cancel_after_commit_is_refused_and_verified_result_is_preserved(self):
        self.start()
        self.authorize()
        def commit(*_, enter_commit_boundary):
            enter_commit_boundary()
            replay = self.service.task_plan_runtime.advance(self.plan_id, user_subject="user-a")
            self.assertEqual(replay["status"], "running")
            canceled = self.cancel_from_other_thread()
            self.assertEqual(canceled["error"]["code"], "PLAN_COMMIT_IN_PROGRESS")
            return {"status": "created", "verification": {"matched": True}}
        with patch("agentbridge.core.write_catalog.commit_taihua_work_log_create", side_effect=commit):
            result = self.resume(self.authorization)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(self.service.write_authorizations.get(self.auth_id)["state"], "consumed")
        self.assertEqual(self.cancel_from_other_thread()["status"], "succeeded")

    def test_revoked_origin_token_blocks_fields_before_generating_authorization(self):
        self.start()
        self.fields()
        self.tokens.revoke(self.origin["token_id"])
        result = self.resume(self.waiting)
        self.assertEqual(result["error"]["code"], "PLAN_AUTHORITY_INVALID")
        self.assertIsNone(self.write.created_payload)
        self.assertEqual(self.write.read_count, 0)

    def test_other_valid_write_token_cannot_resume_revoked_origin_authority(self):
        self.start()
        self.authorize()
        self.tokens.revoke(self.origin["token_id"])
        scopes = self.service.interaction_required_scopes(user_subject="user-a",
            interaction_id=self.authorization["interaction"]["interactionId"])
        self.tokens.resolve_client(self.other["token_id"], required_scopes=set(scopes))
        result = self.resume(self.authorization)
        self.assertEqual(result["error"]["code"], "PLAN_AUTHORITY_INVALID")
        self.assertIsNone(self.write.created_payload)
        self.assertEqual(self.service.write_authorizations.get(self.auth_id)["state"], "superseded")

    def test_origin_expiry_and_user_permission_reduction_block_authorization_resume(self):
        for condition in ("expired", "reduced"):
            with self.subTest(condition=condition):
                case = PlanWriteBoundaryTests()
                case.setUp()
                try:
                    case.start()
                    case.authorize()
                    if condition == "expired":
                        case.tokens.clock = lambda: datetime.now(timezone.utc) + timedelta(seconds=301)
                    else:
                        grant_permissions(case.service.user_grants, "user-a", ["taihua.work_log.create"])
                    result = case.resume(case.authorization)
                    self.assertEqual(result["error"]["code"], "PLAN_AUTHORITY_INVALID")
                    self.assertIsNone(case.write.created_payload)
                finally:
                    case.doCleanups()

    def test_revocation_during_adapter_precheck_is_rechecked_at_commit_boundary(self):
        self.start()
        self.authorize()
        def commit(*_, enter_commit_boundary):
            self.tokens.revoke(self.origin["token_id"])
            enter_commit_boundary()
            self.fail("revoked authority crossed the effect boundary")
        with patch("agentbridge.core.write_catalog.commit_taihua_work_log_create", side_effect=commit):
            result = self.resume(self.authorization)
        self.assertEqual(result["error"]["code"], "PLAN_AUTHORITY_INVALID")
        self.assertNotEqual(self.service.write_authorizations.get(self.auth_id)["state"], "consumed")
        self.assertIsNone(self.service.task_plans.get(self.plan_id, user_subject="user-a")["commit_operation_id"])

    def test_commit_marker_rolls_back_with_failed_authorization_transaction(self):
        self.start()
        self.authorize()
        auth = self.service.write_authorizations.get(self.auth_id)
        def guard(connection):
            self.service.task_plans.guard_authorization_consumption(connection, authorization_id=self.auth_id,
                user_subject="user-a", operation_id="rollback-operation", validate=self.service.validate_task_plan_execution)
            raise RuntimeError("injected storage failure")
        with self.assertRaisesRegex(RuntimeError, "injected storage failure"):
            self.service.write_authorizations.consume(self.auth_id, user_subject="user-a", system_id="taihua",
                session_id=auth["session_id"], capability_name=auth["capability_name"], capability_version=auth["capability_version"],
                commit_operation_id="rollback-operation", before_consume=guard)
        self.assertEqual(self.service.write_authorizations.get(self.auth_id)["state"], "approved")
        self.assertIsNone(self.service.task_plans.get(self.plan_id, user_subject="user-a")["commit_operation_id"])
        self.assertEqual(self.cancel_from_other_thread()["status"], "canceled")

    def test_unhandled_post_boundary_error_enters_unknown_and_never_replays(self):
        self.start()
        self.authorize()
        def commit(*_, enter_commit_boundary):
            enter_commit_boundary()
            raise ConnectionError("response lost")
        with patch("agentbridge.core.write_catalog.commit_taihua_work_log_create", side_effect=commit) as call:
            result = self.resume(self.authorization)
            self.assertEqual(result["status"], "outcome_unknown")
            self.assertEqual(result["error"]["code"], "RESULT_UNKNOWN")
            self.resume(self.authorization)
            self.service.recover_task_plans()
            self.assertEqual(call.call_count, 1)

    def test_restart_reconciles_committed_operation_without_replaying_write(self):
        for terminal in (False, True):
            with self.subTest(verified=terminal):
                case = PlanWriteBoundaryTests()
                case.setUp()
                try:
                    case.start()
                    case.authorize()
                    service = case.service
                    auth = service.write_authorizations.get(case.auth_id)
                    operation, _ = service.operations.create(user_subject="user-a", capability_name=auth["capability_name"],
                        capability_version=auth["capability_version"], input_summary={})
                    operation_id = operation["operation_id"]
                    service.operations.mark_running(operation_id)
                    service.write_authorizations.consume(case.auth_id, user_subject="user-a", system_id="taihua",
                        session_id=auth["session_id"], capability_name=auth["capability_name"],
                        capability_version=auth["capability_version"], commit_operation_id=operation_id,
                        before_consume=lambda conn: service.task_plans.guard_authorization_consumption(conn,
                            authorization_id=case.auth_id, user_subject="user-a", operation_id=operation_id,
                            validate=service.validate_task_plan_execution))
                    if terminal:
                        service.operations.mark_succeeded(operation_id, {"status": "created", "verification": {"matched": True}})
                    service.task_plan_runtime = TaskPlanRuntime(service=service, plans=service.task_plans, transforms=service.transforms)
                    service.recover_task_plans()
                    state = service.task_plans.get(case.plan_id, user_subject="user-a")["state"]
                    self.assertEqual(state, "succeeded" if terminal else "outcome_unknown")
                    self.assertIsNone(case.write.created_payload)
                finally:
                    case.doCleanups()

    def test_independent_identical_read_plans_get_distinct_operations(self):
        operations = []
        proposal = {"schemaVersion": "agentbridge.task-plan.proposal.v1", "goal": "查询待办",
            "steps": [{"stepKey": "read", "kind": "capability", "capabilityName": "oa.workflow.pending.list"}]}
        with patch.object(self.service.adapter, "invoke_capability", return_value={"items": []}) as read:
            for index in (1, 2):
                task_id = self.new_task(f"read-{index}")
                values = dict(user_subject="user-a", task_id=task_id, proposal=proposal,
                    granted_scopes={"oa:read"}, idempotency_key="request")
                result = self.service.prepare_task_plan(**values)
                self.assertEqual(result["status"], "succeeded")
                replay = self.service.prepare_task_plan(**values)
                self.assertEqual(replay["plan"]["planId"], result["plan"]["planId"])
                plan = self.service.task_plans.get(result["plan"]["planId"], user_subject="user-a")
                operations.append(plan["steps"][0]["operation_id"])
            self.assertEqual(read.call_count, 2)
        self.assertNotEqual(*operations)

    def test_source_version_change_while_waiting_stops_before_write(self):
        self.start()
        self.authorize()
        registry = CapabilityRegistry()
        for spec in self.service.registry.list():
            registry.register(replace(spec, version="9.0.0") if spec.name == "oa.workflow.done.list" else spec)
        self.service.registry = registry
        result = self.resume(self.authorization)
        self.assertEqual(result["error"]["code"], "PLAN_VERSION_MISMATCH")
        self.assertIsNone(self.write.created_payload)

    def test_v1_mcp_plan_also_binds_current_authority(self):
        task_id = self.new_task("v1")
        proposal = {"schemaVersion": "agentbridge.task-plan.proposal.v1", "goal": "读取待办",
            "steps": [{"stepKey": "read", "kind": "capability", "capabilityName": "oa.workflow.pending.list"}]}
        self.tokens.revoke(self.origin["token_id"])
        with patch.object(self.service.adapter, "invoke_capability") as read:
            response = self.service.prepare_task_plan(user_subject="user-a", task_id=task_id,
                proposal=proposal, granted_scopes=self.origin["scopes"], authority_identity=self.origin)
        self.assertEqual(response["error"]["code"], "PLAN_AUTHORITY_INVALID")
        read.assert_not_called()


class AdapterPostBoundaryTests(unittest.TestCase):
    def test_submit_and_readback_transport_errors_are_unknown(self):
        for kind in ("taihua", "smartlight"):
            for phase in ("submit", "readback"):
                with self.subTest(kind=kind, phase=phase):
                    adapter = MagicMock()
                    if kind == "taihua":
                        fn, error = taihua.commit_taihua_work_log_create, taihua.TaihuaWorkLogOutcomeUnknown
                        plan = {"schema_version": "agentbridge.taihua_work_log_create_plan.v1",
                            "exact_input": {"log_date": "2026-09-05", "hours": 1, "content": "audit"}}
                        adapter.work_logs_for_date.side_effect = [[], ConnectionError("readback")]
                        adapter.create_work_log.return_value = {"id": "fake"}
                        if phase == "submit":
                            adapter.create_work_log.side_effect = ConnectionError("submit")
                    else:
                        fn, error = smartlight.commit_smartlight_alarm_remark_update, smartlight.SmartlightAlarmRemarkOutcomeUnknown
                        plan = {"schema_version": "agentbridge.smartlight_alarm_remark_update_plan.v1",
                            "exact_input": {"alarm_id": "fake", "remark": "new"},
                            "exact_payload": {"hitchAlarmId": "fake", "rtuId": "rtu", "remark": "new"},
                            "target": {"alarmId": "fake", "rtuId": "rtu"}, "preconditions": {"previous_remark": "old"}}
                        adapter.alarm_remark_snapshot.side_effect = [
                            {"alarmId": "fake", "rtuId": "rtu", "remark": "old"}, ConnectionError("readback")]
                        if phase == "submit":
                            adapter.save_alarm_remark.side_effect = ConnectionError("submit")
                    boundary = MagicMock()
                    with self.assertRaises(error):
                        fn(adapter, object(), plan, enter_commit_boundary=boundary)
                    boundary.assert_called_once()


class PlanVersionAndMigrationTests(unittest.TestCase):
    def setUp(self):
        self.case = runtime_fixtures.TaskPlanRuntimeTests()
        self.case.setUp()
        self.addCleanup(self.case.tearDown)

    def test_changed_version_is_rejected_before_execution_and_on_recovery(self):
        case = self.case
        plan = case.create_plan(include_sink=False)
        registry = CapabilityRegistry()
        for spec in case.service.registry.list():
            registry.register(replace(spec, version="2.0.0") if spec.name == "source.items" else spec)
        case.service.registry = registry
        case.runtime.recover()
        self.assertEqual(case.plans.get(plan["plan_id"], user_subject="user-1")["terminal_reason"], "PLAN_VERSION_MISMATCH")
        self.assertEqual(case.service.source_calls, 0)

    def test_legacy_inflight_operation_key_is_preserved_after_migration(self):
        case = self.case
        plan = case.create_plan(include_sink=False)
        with case.plans._connect() as connection:
            connection.execute("UPDATE task_plans SET operation_key_prefix = NULL WHERE plan_id = ?", (plan["plan_id"],))
        plan = case.plans.get(plan["plan_id"], user_subject="user-1")
        step = case.plans.begin_next_step(plan["plan_id"], user_subject="user-1")
        expected_key = f"task-plan:{plan['plan_hash']}:{step['step_key']}:attempt:1"
        self.assertEqual(step_idempotency_key(plan, step), expected_key)
        old = case.service.invoke(user_subject="user-1", capability_name="source.items", arguments={}, idempotency_key=expected_key)
        runtime = TaskPlanRuntime(service=case.service, plans=case.plans, transforms=case.transforms)
        runtime.recover()
        stored = case.plans.get(plan["plan_id"], user_subject="user-1")
        self.assertEqual(stored["state"], "succeeded")
        self.assertEqual(stored["steps"][0]["operation_id"], old["operationId"])
        self.assertEqual(case.service.source_calls, 1)

    def test_unavailable_frozen_transform_stops_before_any_business_read(self):
        case = self.case
        plan = case.create_plan(include_sink=False)
        name = plan["steps"][1]["transform_name"]
        case.transforms._specs.pop(name)
        response = case.runtime.start(plan["plan_id"], user_subject="user-1")
        self.assertEqual(response["error"]["code"], "PLAN_VERSION_MISMATCH")
        self.assertEqual(case.service.source_calls, 0)
