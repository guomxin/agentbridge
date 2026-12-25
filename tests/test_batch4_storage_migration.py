"""Tests for Batch 4: additive indexes, business_target_completed O(1) lookup, retention pruning, and WAL maintenance."""
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import time
from uuid import uuid4

from agentbridge.admin.application import AdminControlPlane
from agentbridge.core import business_target_claims as claims
from agentbridge.core.central_service import CentralCapabilityService
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.core.write_authorizations import _json_hash
from scripts.agentbridge_release import authorized_schema_transition, schema_digest


def _schema_of(db_path):
    with sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True) as conn:
        return json.loads(json.dumps({
            "schema": conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall(),
            "userVersion": conn.execute("PRAGMA user_version").fetchone()[0],
        }))


def test_batch4_idempotent_init_and_query_plans(tmp_path):
    db_path = tmp_path / "agentbridge.db"
    digests = []
    for _ in range(3):
        svc = CentralCapabilityService(home=str(tmp_path), base_url="https://oa.example.test")
        AdminControlPlane(service=svc, identity_store=McpIdentityTokenStore(svc.db_path))
        digests.append(schema_digest(_schema_of(db_path)))
    assert digests[0] == digests[1] == digests[2]

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        plans = {
            "admin_audit_target": conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM admin_audit_events WHERE target_type='host' AND target_id='pi-1'"
            ).fetchall(),
            "write_auth_subject_sys": conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM write_authorizations WHERE user_subject='u' AND system_id='oa' AND state='consumed'"
            ).fetchall(),
            "write_auth_commit_op": conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM write_authorizations WHERE commit_operation_id='op-1'"
            ).fetchall(),
            "btc_lookup": conn.execute(
                """EXPLAIN QUERY PLAN SELECT version, finished_at FROM business_target_completed
                   WHERE subject='u' AND system='oa' AND target='t' ORDER BY op_rowid DESC LIMIT 1"""
            ).fetchall(),
        }
        for name, rows in plans.items():
            detail = " ".join(str(r[-1]) for r in rows)
            assert "USING INDEX" in detail or "USING COVERING INDEX" in detail, f"{name} did not use index: {detail}"


def test_business_target_completed_backfill_live_hook_and_scale(tmp_path):
    svc = CentralCapabilityService(home=str(tmp_path), base_url="https://oa.example.test")
    subject = "user-scale"
    session = svc.sessions.get_or_create(user_subject=subject, system_id="smartlight")
    now = datetime.now(timezone.utc)
    with svc.tasks._connect() as db:
        db.execute(
            """UPDATE sessions SET state='active',expected_principal_ref='Alice',
               downstream_principal_ref='Alice',last_verified_at=? WHERE session_id=?""",
            (now.isoformat(), session["session_id"]),
        )
        # Seed 1000 succeeded historical write_authorizations + operations.
        bulk_ops = []
        bulk_auths = []
        for i in range(1000):
            op_id = f"op-bulk-{i}"
            ts = (now - timedelta(seconds=2000 - i)).isoformat()
            plan = {
                "user_subject": subject,
                "target": {"alarmId": f"alarm-{i}"},
                "preconditions": {"previous_remark": "old"},
                "session_binding": {
                    "session_id": session["session_id"],
                    "expected_principal_ref": "Alice",
                    "downstream_principal_ref": "Alice",
                    "last_verified_at": now.isoformat(),
                },
            }
            pj = json.dumps(plan, sort_keys=True, separators=(",", ":"))
            bulk_ops.append((op_id, f"req-{i}", subject, "smartlight.alarm.remark.update", "1.0.0", "succeeded", "{}", f"ik-{i}", "h", ts, ts, ts))
            bulk_auths.append((f"auth-bulk-{i}", subject, "smartlight", session["session_id"],
                               "smartlight.alarm.remark.update", "1.0.0", f"prep-{i}", pj, _json_hash(pj),
                               "{}", f"https://card.test/{i}", "consumed", op_id, ts, ts, ts, "2099-01-01T00:00:00+00:00"))
        db.executemany(
            """INSERT INTO operations(operation_id,request_id,user_subject,capability_name,capability_version,
                   status,input_summary_json,idempotency_key,input_hash,created_at,updated_at,finished_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            bulk_ops,
        )
        db.executemany(
            """INSERT INTO write_authorizations(authorization_id,user_subject,system_id,session_id,
                   capability_name,capability_version,prepare_operation_id,plan_json,plan_hash,summary_json,
                   card_url,state,commit_operation_id,consumed_at,created_at,updated_at,expires_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            bulk_auths,
        )
        # Re-initialize claims store to trigger one-time backfill.
        claims.initialize(db)
        assert db.execute("SELECT count(*) FROM business_target_completed").fetchone()[0] == 1000

        # Check O(1) lookup speed and exact conflict semantics.
        row_stub = {"user_subject": subject, "system_id": "smartlight", "capability_name": "smartlight.alarm.remark.update"}
        plan_hit = json.loads(bulk_auths[500][7])
        key, v1 = claims._target(row_stub, plan_hit, "Alice")
        started = time.perf_counter()
        assert claims._latest_succeeded_conflict(db, subject, "smartlight", "Alice", key, v1, plan_hit) is True
        elapsed_ms = (time.perf_counter() - started) * 1000
        assert elapsed_ms < 25.0, f"expected fast indexed lookup, took {elapsed_ms:.2f}ms"
        plan_new = {**plan_hit, "preconditions": {"previous_remark": "updated"}}
        _, v2 = claims._target(row_stub, plan_new, "Alice")
        assert claims._latest_succeeded_conflict(db, subject, "smartlight", "Alice", key, v2, plan_new) is False

    # Verify operations.mark_succeeded() indexes live inside the same transaction.
    op_live, _ = svc.operations.create(
        user_subject=subject, capability_name="smartlight.alarm.remark.update",
        capability_version="1.0.0", input_summary={}, idempotency_key="ik-live",
    )
    live_plan = {
        "user_subject": subject,
        "target": {"alarmId": "alarm-live"},
        "preconditions": {"previous_remark": "v0"},
        "session_binding": {
            "session_id": session["session_id"],
            "expected_principal_ref": "Alice",
            "downstream_principal_ref": "Alice",
            "last_verified_at": now.isoformat(),
        },
    }
    lpj = json.dumps(live_plan, sort_keys=True, separators=(",", ":"))
    with svc.tasks._connect() as db:
        db.execute(
            """INSERT INTO write_authorizations(authorization_id,user_subject,system_id,session_id,
                   capability_name,capability_version,prepare_operation_id,plan_json,plan_hash,summary_json,
                   card_url,state,commit_operation_id,consumed_at,created_at,updated_at,expires_at)
               VALUES('auth-live',?,'smartlight',?,'smartlight.alarm.remark.update','1.0.0','prep-live',
                      ?,?,'{}','https://card.test/live','consumed',?,?,?,?,'2099-01-01T00:00:00+00:00')""",
            (subject, session["session_id"], lpj, _json_hash(lpj), op_live["operation_id"],
             now.isoformat(), now.isoformat(), now.isoformat()),
        )
    svc.operations.mark_succeeded(op_live["operation_id"], {"ok": True})
    with svc.tasks._connect() as db:
        assert db.execute(
            "SELECT 1 FROM business_target_completed WHERE operation_id=?", (op_live["operation_id"],)
        ).fetchone() is not None


def test_prune_storage_ledgers_and_maintain_wal(tmp_path):
    svc = CentralCapabilityService(home=str(tmp_path), base_url="https://oa.example.test")
    now = datetime.now(timezone.utc)
    old_iso = (now - timedelta(days=45)).isoformat()
    old_ts = (now - timedelta(days=120)).timestamp()
    fresh_ts = now.timestamp()
    cid_arch = str(uuid4())
    cid_live = str(uuid4())
    t_arch = str(uuid4())
    t_live = str(uuid4())

    with svc.tasks._connect() as db:
        # Traces: old terminal (pruned), old unknown (kept), old terminal with open incident (kept).
        for tid, status, fin in (
            ("tr-old-ok", "succeeded", old_iso),
            ("tr-old-unk", "outcome_unknown", old_iso),
            ("tr-old-inc", "failed", old_iso),
        ):
            db.execute(
                """INSERT INTO runtime_traces(trace_id,user_subject,host_type,request_kind,status,
                       side_effect_boundary,release_id,started_at,updated_at,finished_at)
                   VALUES(?, 'u', 'pi', 'chat', ?, 'read_only', 'r1', ?, ?, ?)""",
                (tid, status, old_iso, old_iso, fin),
            )
        db.execute(
            """INSERT INTO runtime_incidents(incident_id,fingerprint,rule_id,severity,state,symptom_code,
                   actionability,title,trace_id,evidence_json,occurrence_count,first_seen_at,last_seen_at,updated_at)
               VALUES('inc-1','fp-1','r','P2','open','sym','manual','t','tr-old-inc','{}',1,?,?,?)""",
            (old_iso, old_iso, old_iso),
        )
        # Dispatch events: old terminal (pruned), old result_unknown (kept).
        for did, dstate in (("d-done", "completed"), ("d-unk", "result_unknown")):
            db.execute(
                """INSERT INTO agent_host_dispatches(dispatch_id,account_id,user_subject,agent_host,
                       host_binding_ref,origin_endpoint_id,conversation_ref,message_key,payload_hash,
                       idempotency_key,attachment_refs_json,state,attempt_count,next_attempt_at,
                       deadline_at,created_at,updated_at)
                   VALUES(?, 'acct', 'u', 'pi', 'hb', 'ep', 'ref', ?, 'h', ?, '[]', ?, 1, ?, ?, ?, ?)""",
                (did, f"mk-{did}", f"ik-{did}", dstate, old_iso, old_iso, old_iso, old_iso),
            )
            db.execute(
                """INSERT INTO agent_host_dispatch_events(event_id,dispatch_id,event_name,payload_json,created_at)
                   VALUES(?, ?, 'done', '{}', ?)""",
                (f"ev-{did}", did, old_iso),
            )
        # Conversations: archived (presentations/renderings pruned, turns kept), active (everything kept).
        for cid, arch, tid, ts in (
            (cid_arch, 1, t_arch, old_ts),
            (cid_live, 0, t_live, old_ts),
        ):
            db.execute("INSERT INTO conversations(id,subject,title,created) VALUES(?,?,?,?)", (cid, "u", "t", ts))
            db.execute("UPDATE conversation_directory SET archived=? WHERE conversation=?", (arch, cid))
            db.execute(
                """INSERT INTO conversation_turns(id,subject,conversation,epoch,endpoint,channel,instance,host,
                       request_key,input_hash,prompt,answer,state,ticket,attempt,created,deadline,cursor_revision)
                   VALUES(?, 'u', ?, 1, 'ep', 'web', 'pi-1', 'pi', ?, '0', 'p', 'a', 'answered', ?, 1, ?, ?, 1)""",
                (tid, cid, f"rk-{tid}", 1 if arch else 2, ts, fresh_ts),
            )
            db.execute(
                "INSERT INTO conversation_presentations(turn,surface,generation,message_id,presented,version) VALUES(?,'web','g',?,?,?)",
                (tid, 1 if arch else 2, ts, "v"),
            )
            db.execute(
                "INSERT INTO conversation_renderings(turn,generation,page,sequence,window,view_id,version,presented) VALUES(?,'g','p',1,1,'v1','v',?)",
                (tid, ts),
            )

    counts = svc.runtime_governance.prune_storage_ledgers()
    assert counts["runtime_traces"] == 1
    assert counts["agent_host_dispatch_events"] == 1
    assert counts["conversation_presentations"] == 1
    assert counts["conversation_renderings"] == 1

    with svc.tasks._connect() as db:
        assert {r[0] for r in db.execute("SELECT trace_id FROM runtime_traces")} == {"tr-old-unk", "tr-old-inc"}
        assert {r[0] for r in db.execute("SELECT dispatch_id FROM agent_host_dispatch_events")} == {"d-unk"}
        assert {r[0] for r in db.execute("SELECT turn FROM conversation_presentations")} == {t_live}
        assert {r[0] for r in db.execute("SELECT turn FROM conversation_renderings")} == {t_live}
        # Never delete turns or conversations themselves.
        assert db.execute("SELECT count(*) FROM conversation_turns").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM conversations").fetchone()[0] == 2

    wal = svc.runtime_governance.maintain_wal(truncate_threshold_bytes=0)
    assert wal["mode"] == "TRUNCATE"
    assert wal["optimized"] is True


def test_release_policy_and_schema_transition_helper(tmp_path):
    policy = json.loads((__import__("pathlib").Path("deploy/release-policy.json")).read_text())
    assert policy["schemaVersion"] == "agentbridge.release-policy.v1"
    assert policy["dataCompatibility"] in {"no-migration", "reviewed-schema-transition", "reviewed-forward-only"}
    # Verify helper rejects non-matching hashes under reviewed-schema-transition.
    sample = {
        "dataCompatibility": "reviewed-schema-transition",
        "schemaTransitions": {
            "agentbridge.db": {
                "beforeSha256": "3757e16e241a41db2e7b1d574f52fd028368e6dabbbe910ba58a098ae5e076b2",
                "afterSha256": "a7c07fb4e80316b5f083df80cca544bc888208e3034ba7a8565921bf4f1a2da5",
            }
        },
    }
    assert authorized_schema_transition(
        sample,
        {"agentbridge.db": {"schema": [], "userVersion": 0}},
        {"agentbridge.db": {"schema": [], "userVersion": 0}},
    ) is False
