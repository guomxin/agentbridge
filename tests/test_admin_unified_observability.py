"""Tests for Admin unified conversation observability and the 6 unified governance incident rules."""
from datetime import datetime, timedelta, timezone
import json
import time
from uuid import uuid4

from agentbridge.admin.application import AdminControlPlane
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.core.workspace_sync_diagnostics import unified_conversation_summary
from agentbridge.workspace.application import WorkspaceApplication
from tests.test_workspace import _create_account, _service


SECRET_PROMPT = "SECRET_PROMPT_SENTINEL_9f8a7b"
SECRET_ANSWER = "SECRET_ANSWER_SENTINEL_1c2d3e"
SECRET_TITLE = "SECRET_TITLE_SENTINEL_4e5f6a"


def _seed_unified_turn(db, *, subject, cid, host="pi", channel="web", state="answered", reason="ordinary_question", outcome="ordinary", compacted=False, memory_fields=None, skip_memory=False, created=None, completed=None, first_token_at=None, first_token_source=None):
    tid = str(uuid4())
    now = time.time() if created is None else created
    done = now + 1.2 if completed is None else completed
    ticket = db.execute(
        "SELECT coalesce(max(ticket), 0) + 1 FROM conversation_turns WHERE conversation=?",
        (cid,),
    ).fetchone()[0]
    db.execute(
        """INSERT INTO conversation_turns(
               id,subject,conversation,epoch,endpoint,channel,instance,host,
               request_key,input_hash,prompt,answer,state,ticket,attempt,created,deadline,cursor_revision)
           VALUES(?,?,?,1,'ep-1',?,'pi-1',?,?,?,?,?,?,?,?,?,?,1)""",
        (tid, subject, cid, channel, host, f"req-{tid}", "0" * 64, SECRET_PROMPT, SECRET_ANSWER, state, ticket, 1, now, now + 300),
    )
    decision = {
        "outcome": outcome,
        "reason": reason,
        "inputBytes": 4096,
        "skipMemory": skip_memory,
    }
    usage = {
        "compacted": compacted,
        "memoryFields": memory_fields or [],
    }
    options = {"startedAt": now + 0.1, "decision": decision}
    if first_token_at is not None:
        options["firstTokenAt"] = first_token_at
    if first_token_source is not None:
        options["firstTokenSource"] = first_token_source
    db.execute(
        """INSERT INTO conversation_turn_contexts(turn,sources,options,usage,completed)
           VALUES(?,'[]',?,?,?)""",
        (tid, json.dumps(options), json.dumps(usage), done if state == "answered" else None),
    )
    return tid


def test_unified_summary_and_admin_panel_are_strictly_content_free(tmp_path):
    svc = _service(str(tmp_path))
    ws_app = WorkspaceApplication(service=svc)
    account = _create_account(svc, user_subject="user-a", username="alice", endpoint_key="telegram:*:alice")
    subject = account["user_subject"]
    cid = str(uuid4())
    with svc.tasks._connect() as db:
        db.execute(
            "INSERT INTO conversations(id,subject,title,created) VALUES(?,?,?,?)",
            (cid, subject, SECRET_TITLE, time.time()),
        )
        _seed_unified_turn(db, subject=subject, cid=cid, host="pi", channel="web", compacted=True, memory_fields=["周报结构"])
        _seed_unified_turn(db, subject=subject, cid=cid, host="nanobot", channel="telegram", state="stopped", reason="input_budget", outcome="decline", skip_memory=True)
        # Historical answered turn (>24h ago) must NOT inflate the 24h delivery.unknown count.
        old_ts = time.time() - 48 * 3600
        _seed_unified_turn(db, subject=subject, cid=cid, host="pi", channel="telegram", state="answered", created=old_ts, completed=old_ts + 1.0)
        db.execute(
            "INSERT INTO conversation_switches VALUES(?,'web','sw-1','fp',0,NULL,?,1,1,'select',?)",
            (subject, cid, time.time()),
        )
        db.execute(
            "INSERT INTO conversation_fact_progress(conversation,epoch,through,target,incomplete) VALUES(?,1,1,2,1)",
            (cid,),
        )
    ws_app.record_client_diagnostic(account, {"event": "send_blocked", "reason": "host_changing", "host": "pi"})
    control = AdminControlPlane(
        service=svc,
        identity_store=McpIdentityTokenStore(svc.db_path),
        workspace_diagnostics_provider=ws_app.observability_diagnostics,
    )
    gov = control.runtime_governance()
    overview = control.overview()
    summary = gov["unified_conversations"]
    assert summary["available"] is True
    assert summary["total_turns"] == 2
    assert summary["context"]["compacted"] == 1
    assert summary["context"]["input_budget_refused"] == 1
    assert summary["context"]["memory_hits"] == 1
    assert summary["context"]["memory_skipped"] == 1
    assert summary["context"]["fact_incomplete_conversations"] == 1
    assert summary["switches_24h"] == 1
    assert summary["delivery"]["unknown"] == 0
    assert sum(summary["delivery"].values()) == 2
    assert summary["client_diagnostics"]["total"] == 1
    assert overview["summary"]["client_diagnostic_events"] == 1

    serialized = json.dumps({"gov": gov, "overview": overview}, ensure_ascii=False)
    for secret in (SECRET_PROMPT, SECRET_ANSWER, SECRET_TITLE):
        assert secret not in serialized


def test_all_six_unified_incident_rules_trigger_and_auto_resolve(tmp_path):
    svc = _service(str(tmp_path))
    account = _create_account(svc, user_subject="user-a", username="alice", endpoint_key="telegram:*:alice")
    subject = account["user_subject"]
    now = datetime.now(timezone.utc)
    old_iso = (now - timedelta(minutes=20)).isoformat()
    cid = str(uuid4())
    task_id = str(uuid4())

    # Rule 1: unified_turn_resolve_exception
    svc.runtime_governance.record_signal(
        signal_type="unified_turn_resolve_exception",
        source="conversation_decisions.resolve_claim",
        status="warning",
        user_subject=subject,
        host_type="pi",
        value={"exceptionType": "RuntimeError"},
    )
    with svc.tasks._connect() as db:
        db.execute(
            "INSERT INTO conversations(id,subject,title,created) VALUES(?,?,?,?)",
            (cid, subject, "测试", time.time()),
        )
        # Rule 2: unified_delivery_receipt_degraded (2 answered TG turns with no complete receipt)
        _seed_unified_turn(db, subject=subject, cid=cid, host="pi", channel="telegram", state="answered")
        _seed_unified_turn(db, subject=subject, cid=cid, host="pi", channel="telegram", state="answered")
        # Rule 3: service_event_delivery_failed
        db.execute(
            """INSERT INTO notification_outbox(
                   delivery_id,event_id,task_id,user_subject,endpoint_id,
                   payload_type,payload_json,state,attempt_count,next_attempt_at,created_at,updated_at)
               VALUES('d-svc','e-svc','',?,'ep-1',
                   'timeline_message','{}','failed',3,?,?,?)""",
            (subject, now.isoformat(), old_iso, now.isoformat()),
        )
        db.execute(
            """INSERT INTO service_events(
                   id,subject,account,kind,day,published,entry,delivery,endpoint,binding,body_hash,authority,selections)
               VALUES('ev-svc',?,?,'digest','2026-12-24',?,NULL,'d-svc','ep-1','bind-1','0000',NULL,'[]')""",
            (subject, account["account_id"], now.isoformat()),
        )
        # Rule 4: context_budget_refusal_spike (>=3 refusals + incomplete facts)
        for _ in range(3):
            _seed_unified_turn(db, subject=subject, cid=cid, host="pi", channel="web", reason="input_budget", outcome="decline")
        db.execute(
            "INSERT INTO conversation_fact_progress(conversation,epoch,through,target,incomplete) VALUES(?,1,1,2,1)",
            (cid,),
        )
        # Rule 5: target_claim_stuck
        db.execute(
            """INSERT INTO agent_tasks(
                   task_id,user_subject,agent_host,host_task_key,origin_endpoint_id,
                   title,status,summary_json,active_conversation_ref,version,created_at,updated_at)
               VALUES(?,?,'pi','k-1',?,'stuck','expired','{}','conv-1',1,?,?)""",
            (task_id, subject, account["endpoint_id"], old_iso, old_iso),
        )
        db.execute(
            "INSERT INTO business_target_claims(target,owner) VALUES('tgt-stuck',?)",
            (task_id,),
        )

    # Rule 6: sqlite_lock_drop_spike
    svc.runtime_governance.evaluate_incidents(
        workspace_diagnostics={"lock_drops": {"dropped": {"total": 7, "action": 3, "dispatch": 4}, "last_error": "OperationalError"}}
    )
    rules = {item["rule_id"] for item in svc.runtime_governance.list_incidents(limit=100) if item["state"] == "open"}
    expected = {
        "unified_turn_resolve_exception",
        "unified_delivery_receipt_degraded",
        "service_event_delivery_failed",
        "context_budget_refusal_spike",
        "target_claim_stuck",
        "sqlite_lock_drop_spike",
    }
    assert expected <= rules

    # Clear all underlying conditions and verify auto-resolution.
    with svc.tasks._connect() as db:
        db.execute("DELETE FROM runtime_signals WHERE signal_type='unified_turn_resolve_exception'")
        db.execute("DELETE FROM conversation_turns")
        db.execute("DELETE FROM conversation_turn_contexts")
        db.execute("DELETE FROM conversation_fact_progress")
        db.execute("UPDATE notification_outbox SET state='acknowledged' WHERE delivery_id='d-svc'")
        db.execute("DELETE FROM business_target_claims WHERE target='tgt-stuck'")
    svc.runtime_governance.evaluate_incidents(
        workspace_diagnostics={"lock_drops": {"dropped": {"total": 0, "action": 0, "dispatch": 0}}}
    )
    still_open = {item["rule_id"] for item in svc.runtime_governance.list_incidents(limit=100) if item["state"] == "open"}
    assert not (expected & still_open)


def test_unified_summary_computes_real_ttft_percentiles_and_leaves_non_streaming_none(tmp_path):
    svc = _service(str(tmp_path))
    account = _create_account(svc, user_subject="user-a", username="alice", endpoint_key="telegram:*:alice")
    subject = account["user_subject"]
    cid = str(uuid4())
    base = time.time() - 60
    with svc.tasks._connect() as db:
        db.execute(
            "INSERT INTO conversations(id,subject,title,created) VALUES(?,?,?,?)",
            (cid, subject, "TTFT观测", base),
        )
        # Streaming Pi web turns with real firstTokenAt samples: 300ms, 500ms, 900ms.
        for offset_s, delta_s in ((1.0, 0.3), (2.0, 0.5), (3.0, 0.9)):
            _seed_unified_turn(
                db, subject=subject, cid=cid, host="pi", channel="web",
                created=base + offset_s, completed=base + offset_s + 2.0,
                first_token_at=base + offset_s + delta_s, first_token_source="host_delta",
            )
        # Out-of-bounds firstTokenAt (before created, after completed, and boolean) must be ignored.
        _seed_unified_turn(
            db, subject=subject, cid=cid, host="pi", channel="web",
            created=base + 4.0, completed=base + 5.0, first_token_at=base + 3.0,
        )
        _seed_unified_turn(
            db, subject=subject, cid=cid, host="pi", channel="web",
            created=base + 5.0, completed=base + 6.0, first_token_at=base + 7.5,
        )
        _seed_unified_turn(
            db, subject=subject, cid=cid, host="pi", channel="web",
            created=base + 6.0, completed=base + 7.0, first_token_at=True,
        )
        # Non-streaming OpenClaw web turns MUST NEVER synthesize TTFT from completed.
        _seed_unified_turn(
            db, subject=subject, cid=cid, host="openclaw", channel="web",
            created=base + 10.0, completed=base + 12.0,
        )
        summary = unified_conversation_summary(db)

    by_host = {(item["host"], item["channel"]): item for item in summary["by_entry"]}
    pi_entry = by_host[("pi", "web")]
    oc_entry = by_host[("openclaw", "web")]
    assert pi_entry["ttft_samples"] == 3
    assert pi_entry["ttft_p50_ms"] == 500
    assert pi_entry["ttft_p95_ms"] == 900
    assert oc_entry["ttft_samples"] == 0
    assert oc_entry["ttft_p50_ms"] is None
    assert oc_entry["ttft_p95_ms"] is None
    assert oc_entry["e2e_p50_ms"] == 2000
