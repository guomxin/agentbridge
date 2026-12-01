"""The first Web mirror uses the registered consumer before TG discovery runs."""
from datetime import timedelta
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentbridge.core import actionable_results as actions, workspace_query_delivery as queries
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.workspace.telegram_pilot_links import TelegramPilotLinks
from tests.support.nanobot_telegram_setup import INSTANCE
from tests.test_nanobot_telegram_pairing import pair_fixture  # noqa: F401
from tests.test_nanobot_workspace_chat_mirror import mirror  # noqa: F401
from tests.test_pi_workspace import pi  # noqa: F401
from tests.test_workspace_query_projection import register


@pytest.fixture(params=["nanobot", "pi"])
def first_mirror(request):
    host = request.param
    if host == "nanobot":
        service, links, accounts, subject, other, _, _ = request.getfixturevalue("mirror")
        instance, bot, sender, account = INSTANCE, "8001", "501", accounts[subject]
        # The existing OpenClaw pair is inherited, without an independent grant
        # or a deployment-label shortcut on the personal host credential.
        assert links.begin(account, instance, bot)["source"] == "existing"
    else:
        fixture = request.getfixturevalue("pi")
        service = fixture.service
        subject, other, instance, bot, sender = "user-a", "user-b", "pi-office", "8801", "501"
        account = fixture.accounts["a"]["account_id"]
        links = TelegramPilotLinks(service)
        challenge = links.begin(account, instance, bot)
        confirmation = links.present(subject, instance, bot, sender, challenge["code"])
        links.confirm(account, instance, bot, challenge["challenge_id"], confirmation)
        fixture.spec["adapterVersion"] = queries.VERSIONS[host]
        fixture.route_file.write_text(json.dumps(fixture.manifest))
        service.workspace.hosts.set_default(account, instance,
            expected_revision=service.workspace.hosts.choices(account)["revision"])

    with service.tasks._connect() as db:
        db.execute("UPDATE workspace_host_instances SET adapter_version=? WHERE instance_id=?",
                   (queries.VERSIONS[host], instance))
        web = db.execute("SELECT e.* FROM workspace_host_bindings b JOIN client_endpoints e USING(endpoint_id) "
                         "WHERE b.account_id=? AND b.instance_id=?", (account, instance)).fetchone()
    identities = McpIdentityTokenStore(service.db_path)
    token = identities.issue(user_subject=subject, expected_principal_ref=subject)["token_id"]
    assert token != web["token_id"]
    register(service, subject, host, instance, token)

    def ask(key):
        return service.workspace.accept_chat_request(account_id=account, user_subject=subject,
            message="查询本人的 OA 待办", idempotency_key=key, attachments=[], tasks=service.tasks,
            attachment_store=service.timeline_attachments, media_base_url="https://fixture.invalid",
            instance_id=instance)[0]

    def answer(dispatch, *, with_result=False):
        claimed = service.workspace.claim_next_host_dispatch(account_id=account, claim_owner="fixture")
        assert claimed["dispatch_id"] == dispatch["dispatch_id"]
        run = uuid4().hex
        service.workspace.mark_host_dispatch_accepted(dispatch["dispatch_id"], claim_token=claimed["claim_token"], run_id=run)
        if with_result:
            task, _ = service.tasks.ensure_task(user_subject=subject, agent_host=host, host_task_key=run,
                origin_endpoint_id=web["endpoint_id"], active_conversation_ref=dispatch["conversation_ref"], title="合成查询")
            op, _ = service.operations.create(user_subject=subject, capability_name="oa.workflow.pending.list",
                                              capability_version="1", input_summary={})
            completed = service.operations.mark_succeeded(op["operation_id"], {
                "items": [{"affair_id": "synthetic-01", "title": "合成待办", "category": "协同"}],
                "coverage": {"status": "complete"}})
            service.tasks.link_operation(task_id=task["task_id"], user_subject=subject, operation=completed)
        service.tasks.append_workspace_response(user_subject=subject, source_endpoint_id=web["endpoint_id"],
            message_key="workspace:assistant:" + run, text="本次查询已完成。")

    return SimpleNamespace(service=service, links=links, subject=subject, other=other, host=host,
        instance=instance, bot=bot, sender=sender, account=account, web=dict(web), token=token,
        identities=identities, ask=ask, answer=answer, key=f"telegram:{bot}:{sender}")


def endpoint(db, f):
    return db.execute("SELECT * FROM client_endpoints WHERE agent_host=? AND endpoint_key=?", (f.host, f.key)).fetchone()


def question(db, dispatch):
    return db.execute("SELECT entry_id FROM user_timeline WHERE dedupe_key=?", ("message:" + dispatch["message_key"],)).fetchone()[0]


def receive(f):
    scope = dict(user_subject=f.subject, agent_host=f.host, host_instance_id=f.instance, endpoint_key=f.key)
    for _ in range(10):
        items = f.service.claim_host_notifications(**scope, include_workspace_chat=True,
            query_token_id=f.token, limit=1)["notifications"]
        if not items or items[0]["deliveryMode"] != "status":
            return items
        # Synthetic task setup also creates ordinary task-status notifications.
        f.service.acknowledge_host_notification(**scope, delivery_id=items[0]["deliveryId"],
            attempt_count=items[0]["attemptCount"], succeeded=True)
    raise AssertionError("Unexpected number of task-status notifications")


def test_first_question_answer_and_card_use_distinct_registered_token_before_discovery(first_mirror):
    f = first_mirror
    with f.service.tasks._connect() as db:
        assert endpoint(db, f) is None
    dispatch = f.ask("first")
    f.answer(dispatch, with_result=True)
    with f.service.tasks._connect() as db:
        target = endpoint(db, f)
        assert target["token_id"] == f.token != f.web["token_id"]
        pin = db.execute("SELECT * FROM workspace_query_destinations WHERE question_id=?", (question(db, dispatch),)).fetchone()
        assert pin["selection"] == "paired" and pin["token_id"] == f.token
        assert pin["source"] == f.web["endpoint_id"] and pin["endpoint_id"] == target["endpoint_id"]
        assert [row[0] for row in db.execute("SELECT kind FROM workspace_text_deliveries ORDER BY kind")] == ["assistant", "user"]
        assert {row[0] for row in db.execute("SELECT state FROM notification_outbox WHERE payload_type='timeline_message'")} == {"superseded"}
    modes = []
    for receipt in range(1, 4):
        item, = receive(f)
        modes.append(item["deliveryMode"])
        args = dict(subject=f.subject, host=f.host, instance=f.instance, token_id=f.token, endpoint_key=f.key,
                    pairing_ref=item["pairingRef"], delivery_id=item["deliveryId"], attempt_count=item["attemptCount"])
        issued = queries.handle(f.service, action="issue", **args)
        assert issued["available"]
        assert queries.handle(f.service, action="begin", **args) == {"allowed": True}
        assert queries.handle(f.service, action="ack", outcome="sent", receipt=receipt, **args) == {"recorded": True}
    assert modes == ["workspace_text_v2", "workspace_text_v2", queries.MODE]
    assert not receive(f)
    assert f.ask("first")["dispatch_id"] == dispatch["dispatch_id"]
    assert not receive(f)


@pytest.mark.parametrize("invalid", ["missing", "other_subject", "other_instance", "other_host", "foreign_token", "revoked",
                                    "expired", "old_version", "unknown_version", "unapproved", "no_evidence", "unpaired"])
def test_first_mirror_refuses_unproven_consumer_or_pair(first_mirror, invalid):
    f = first_mirror
    with f.service.tasks._connect() as db:
        if invalid == "missing":
            db.execute("DELETE FROM agent_host_registrations")
        elif invalid == "other_subject":
            db.execute("UPDATE agent_host_registrations SET user_subject=?", (f.other,))
        elif invalid == "other_instance":
            db.execute("UPDATE agent_host_registrations SET host_instance_id='unrelated-instance'")
        elif invalid == "other_host":
            db.execute("UPDATE agent_host_registrations SET agent_host='openclaw'")
        elif invalid == "foreign_token":
            db.execute("UPDATE mcp_identity_tokens SET user_subject=? WHERE token_id=?", (f.other, f.token))
        elif invalid == "revoked":
            db.execute("UPDATE mcp_identity_tokens SET state='revoked' WHERE token_id=?", (f.token,))
        elif invalid == "expired":
            db.execute("UPDATE mcp_identity_tokens SET expires_at=? WHERE token_id=?",
                       ((actions._now() - timedelta(seconds=1)).isoformat(), f.token))
        elif invalid == "old_version":
            version = queries.SUPPORTED_VERSIONS[f.host][-2]
            db.execute("INSERT OR REPLACE INTO agent_host_compatibility VALUES (?,?,'L3','synthetic-contract','test','now')", (f.host, version))
            db.execute("UPDATE agent_host_registrations SET host_version=?", (version,))
        elif invalid == "unknown_version":
            db.execute("UPDATE workspace_host_instances SET adapter_version='99.0.0' WHERE instance_id=?", (f.instance,))
        elif invalid == "unapproved":
            db.execute("UPDATE agent_host_registrations SET compatibility_status='pending'")
        elif invalid == "no_evidence":
            db.execute("UPDATE agent_host_compatibility SET evidence_digest=''")
        elif invalid == "unpaired":
            db.execute("DELETE FROM workspace_telegram_pilot_links")
            db.execute("UPDATE client_endpoints SET state='revoked' WHERE agent_host='openclaw' AND client_type='telegram'")
    f.ask("rejected")
    with f.service.tasks._connect() as db:
        assert endpoint(db, f) is None
        assert not db.execute("SELECT 1 FROM workspace_text_deliveries").fetchone()
        assert not db.execute("SELECT 1 FROM notification_outbox WHERE payload_type='timeline_message'").fetchone()


def test_first_mirror_rejects_ambiguous_registered_tokens(first_mirror):
    f = first_mirror
    second = f.identities.issue(user_subject=f.subject, expected_principal_ref=f.subject)["token_id"]
    with f.service.tasks._connect() as db:
        # The current schema disallows duplicate subject/instance registrations.
        # A legacy/imported inconsistent snapshot must still fail closed.
        db.execute("CREATE TABLE duplicate_registrations AS SELECT * FROM agent_host_registrations")
        db.execute("DROP TABLE agent_host_registrations")
        db.execute("ALTER TABLE duplicate_registrations RENAME TO agent_host_registrations")
        row = dict(db.execute("SELECT * FROM agent_host_registrations").fetchone())
        row.update(registration_id=uuid4().hex, token_id=second)
        db.execute("INSERT INTO agent_host_registrations VALUES (" + ",".join("?" for _ in row) + ")", tuple(row.values()))
    f.ask("ambiguous")
    with f.service.tasks._connect() as db:
        assert endpoint(db, f) is None
        assert not db.execute("SELECT 1 FROM workspace_text_deliveries").fetchone()


def test_new_valid_registration_does_not_replay_frozen_first_question(first_mirror):
    f = first_mirror
    with f.service.tasks._connect() as db:
        db.execute("UPDATE mcp_identity_tokens SET state='revoked' WHERE token_id=?", (f.token,))
    original = f.ask("frozen")
    with f.service.tasks._connect() as db:
        old_question = question(db, original)
        assert db.execute("SELECT selection FROM workspace_query_destinations WHERE question_id=?", (old_question,)).fetchone()[0] == "unpaired"
    f.token = f.identities.issue(user_subject=f.subject, expected_principal_ref=f.subject)["token_id"]
    register(f.service, f.subject, f.host, f.instance, f.token)
    fresh = f.ask("fresh")
    f.answer(original)
    with f.service.tasks._connect() as db:
        # Neither a new endpoint nor explicit re-evaluation may overwrite the
        # original admission decision or create a late assistant projection.
        queries.pin(db, old_question, f.subject, f.web["endpoint_id"], media_tasks=f.service.tasks)
        assert db.execute("SELECT selection FROM workspace_query_destinations WHERE question_id=?", (old_question,)).fetchone()[0] == "unpaired"
        assert not db.execute("SELECT 1 FROM workspace_text_deliveries WHERE question_id=?", (old_question,)).fetchone()
        assert db.execute("SELECT selection FROM workspace_query_destinations WHERE question_id=?", (question(db, fresh),)).fetchone()[0] == "paired"
        assert [row[0] for row in db.execute("SELECT decision FROM workspace_text_projection_decisions WHERE question_id=?", (old_question,))] == ["unpaired", "unpaired"]


@pytest.mark.parametrize("deployment_credential", [True, False])
def test_independent_first_mirror_still_requires_deployment_credential(mirror, deployment_credential):
    service, links, accounts, subject, _, ask, _ = mirror
    identities = McpIdentityTokenStore(service.db_path)
    with service.tasks._connect() as db:
        db.execute("UPDATE workspace_host_instances SET adapter_version=? WHERE instance_id=?", (queries.VERSIONS["nanobot"], INSTANCE))
        credential = db.execute("SELECT credential_ref FROM workspace_host_bindings WHERE account_id=? AND instance_id=?",
                                (accounts[subject], INSTANCE)).fetchone()[0]
    token = identities.issue(user_subject=subject, expected_principal_ref=subject,
        label=f"workspace-nanobot:{INSTANCE}:{credential}")["token_id"]
    register(service, subject, "nanobot", INSTANCE, token)
    challenge = links.begin(accounts[subject], INSTANCE, "8001", migrate=True)
    confirmation = links.present(subject, INSTANCE, "8001", "501", challenge["code"], token_id=token, protocol=2)
    links.confirm(accounts[subject], INSTANCE, "8001", challenge["challenge_id"], confirmation)
    if not deployment_credential:
        token = identities.issue(user_subject=subject, expected_principal_ref=subject)["token_id"]
        register(service, subject, "nanobot", INSTANCE, token)
    dispatch, _ = ask(subject, "independent-first", "查询本人的 OA 待办")
    with service.tasks._connect() as db:
        target = db.execute("SELECT token_id FROM client_endpoints WHERE agent_host='nanobot' AND endpoint_key='telegram:8001:501'").fetchone()
        pin = db.execute("SELECT selection FROM workspace_query_destinations WHERE question_id=?", (question(db, dispatch),)).fetchone()
        if deployment_credential:
            assert target[0] == token and pin[0] == "paired"
        else:
            assert target is None and pin[0] == "unpaired"


def test_existing_endpoint_identity_is_not_rotated_by_web_admission(first_mirror):
    f = first_mirror
    old_token = f.identities.issue(user_subject=f.subject, expected_principal_ref=f.subject)["token_id"]
    old = f.links.ensure_endpoint(f.subject, old_token, f.instance, f.bot, f.sender)
    dispatch = f.ask("existing-identity")
    with f.service.tasks._connect() as db:
        current = endpoint(db, f)
        assert current["endpoint_id"] == old["endpointId"]
        assert current["token_id"] == old_token != f.token
        assert db.execute("SELECT selection FROM workspace_query_destinations WHERE question_id=?", (question(db, dispatch),)).fetchone()[0] == "unpaired"
