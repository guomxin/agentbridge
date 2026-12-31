"""Durable business exclusions, independent of host, conversation and login ID.

All callers hold the same IMMEDIATE transaction as task creation or the
authorization transition. Never infer a successful write from a task event.
"""

import json

from . import conversation_heads as heads
from . import actionable_results as actions


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS business_target_claims(
            target TEXT PRIMARY KEY, owner TEXT NOT NULL, authorization TEXT UNIQUE,
            version TEXT, generation TEXT, consumed TEXT UNIQUE);
        CREATE INDEX IF NOT EXISTS business_target_owners ON business_target_claims(owner);
        CREATE TABLE IF NOT EXISTS business_target_completed(
            operation_id TEXT PRIMARY KEY,
            subject TEXT NOT NULL,
            system TEXT NOT NULL,
            principal TEXT NOT NULL,
            target TEXT NOT NULL,
            version TEXT,
            finished_at TEXT NOT NULL,
            op_rowid INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS business_target_completed_lookup
            ON business_target_completed(subject, system, target, op_rowid DESC);
        CREATE INDEX IF NOT EXISTS business_target_completed_watermark
            ON business_target_completed(subject, system, op_rowid DESC);
    """)
    _backfill_completed(db)


def _completed_entry(row):
    from .write_authorizations import _json_hash

    if _json_hash(row["plan_json"]) != row["plan_hash"]:
        return None
    try:
        plan = json.loads(row["plan_json"])
        principal = actions._principal(plan.get("session_binding") or {}) or ""
        key, version = _target(row, plan, principal)
    except (ValueError, TypeError, AttributeError, PermissionError):
        return None
    return (
        row["commit_operation_id"],
        row["user_subject"],
        row["system_id"],
        principal,
        key,
        version,
        row["finished_at"],
        int(row["op_rowid"]),
    )


def _backfill_completed(db):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"write_authorizations", "operations", "business_target_completed"} <= tables:
        return
    rows = db.execute(
        """SELECT a.user_subject, a.system_id, a.capability_name, a.commit_operation_id,
                  a.plan_json, a.plan_hash, o.finished_at, o.rowid AS op_rowid
           FROM write_authorizations a
           JOIN operations o ON o.operation_id=a.commit_operation_id AND o.user_subject=a.user_subject
           LEFT JOIN business_target_completed b ON b.operation_id=o.operation_id
           WHERE o.status='succeeded' AND o.finished_at IS NOT NULL AND b.operation_id IS NULL"""
    ).fetchall()
    entries = [entry for row in rows if (entry := _completed_entry(row)) is not None]
    if entries:
        db.executemany(
            """INSERT OR IGNORE INTO business_target_completed(
                   operation_id, subject, system, principal, target, version, finished_at, op_rowid)
               VALUES(?,?,?,?,?,?,?,?)""",
            entries,
        )


def _sync_completed(db, subject, system):
    last_rowid = db.execute(
        """SELECT COALESCE(MAX(op_rowid), 0) FROM business_target_completed
           WHERE subject=? AND system=?""",
        (subject, system),
    ).fetchone()[0]
    rows = db.execute(
        """SELECT a.user_subject, a.system_id, a.capability_name, a.commit_operation_id,
                  a.plan_json, a.plan_hash, o.finished_at, o.rowid AS op_rowid
           FROM write_authorizations a
           JOIN operations o ON o.operation_id=a.commit_operation_id AND o.user_subject=a.user_subject
           WHERE a.user_subject=? AND a.system_id=? AND o.status='succeeded'
             AND o.finished_at IS NOT NULL AND o.rowid > ?
           ORDER BY o.rowid ASC""",
        (subject, system, last_rowid),
    ).fetchall()
    entries = [entry for row in rows if (entry := _completed_entry(row)) is not None]
    if entries:
        db.executemany(
            """INSERT OR IGNORE INTO business_target_completed(
                   operation_id, subject, system, principal, target, version, finished_at, op_rowid)
               VALUES(?,?,?,?,?,?,?,?)""",
            entries,
        )


def record_succeeded(db, operation_id, finished_at):
    """Index a succeeded write operation inside the same transaction as operations._update()."""
    if not operation_id or not finished_at:
        return
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"write_authorizations", "operations", "business_target_completed"} <= tables:
        return
    row = db.execute(
        """SELECT a.user_subject, a.system_id, a.capability_name, a.commit_operation_id,
                  a.plan_json, a.plan_hash, ? AS finished_at, o.rowid AS op_rowid
           FROM write_authorizations a
           JOIN operations o ON o.operation_id=a.commit_operation_id AND o.user_subject=a.user_subject
           WHERE a.commit_operation_id=? AND o.operation_id=?""",
        (finished_at, operation_id, operation_id),
    ).fetchone()
    if not row:
        return
    entry = _completed_entry(row)
    if entry is not None:
        db.execute(
            """INSERT OR REPLACE INTO business_target_completed(
                   operation_id, subject, system, principal, target, version, finished_at, op_rowid)
               VALUES(?,?,?,?,?,?,?,?)""",
            entry,
        )


def _key(subject, principal, system, family, identifier):
    return actions._hash([subject, principal, system, family, identifier])


def _pending(subject, principal, affair):
    # Seeyon assigns an affair id per processing node. A different affair
    # of the same summary is a new node, a different title is not.
    return _key(subject, principal, "oa", "affair", affair)


def _lookup(db, target):
    return db.execute("""SELECT c.*,a.state,a.commit_operation_id,a.consumed_at,o.status,o.finished_at
        FROM business_target_claims c
        LEFT JOIN write_authorizations a ON a.authorization_id=c.authorization
        LEFT JOIN operations o ON o.operation_id=c.consumed AND o.user_subject=a.user_subject
        WHERE c.target=?""", (target,)).fetchone()


def _undecided(row):
    return (not row["consumed"] and not row["commit_operation_id"] and not row["consumed_at"]
            and (not row["authorization"] or row["state"] in ("rejected", "superseded", "expired")))


def available(db, subject, principal, selections):
    """Called only after checking the original, per-item task and operation
    ledgers for releases (including expired reviews and canceled batch tails)."""
    if not heads.enabled(db, subject):
        return ()
    keys = sorted(_pending(subject, principal, entry["affairId"]) for entry in selections)
    if _legacy_conflict(db, subject, "oa", principal, keys):
        actions._fail("ACTION_TARGET_ALREADY_PREPARED", "原办理结果待核实，请查看原任务。")
    for key in keys:
        row = _lookup(db, key)
        if row and not _undecided(row):
            actions._fail("ACTION_TARGET_ALREADY_PREPARED", "已有办理或结果待核对，请查看原卡。")
    return keys


def reserve(db, keys, tid):
    db.executemany("""INSERT INTO business_target_claims(target,owner) VALUES(?,?)
        ON CONFLICT(target) DO UPDATE SET owner=excluded.owner,
        authorization=NULL,version=NULL,generation=NULL,consumed=NULL""", ((k, tid) for k in keys))


def release_dead_owner(db, subject, owner):
    """Release an unconsumed, unauthorized target reservation only after proving
    the owning task reached a terminal non-success state with zero unknown or
    succeeded downstream operations."""
    if not owner or not _dead_reservation(db, subject, owner):
        return 0
    if db.execute(
        """SELECT 1 FROM task_operations t JOIN operations o
        ON o.operation_id=t.operation_id AND o.user_subject=t.user_subject
        WHERE t.task_id=? AND t.user_subject=? AND o.status IN ('unknown','succeeded')
        LIMIT 1""",
        (owner, subject),
    ).fetchone():
        return 0
    return db.execute(
        """DELETE FROM business_target_claims
        WHERE owner=? AND authorization IS NULL AND consumed IS NULL""",
        (owner,),
    ).rowcount


def _target(row, plan, principal):
    subject, system = row["user_subject"], row["system_id"]
    target = plan.get("target") or {}
    if system == "oa" and target.get("affair_id"):
        return _pending(subject, principal, str(target["affair_id"])), None
    if system == "oa" and target.get("application_id"):
        return _key(subject, principal, system, "room", target["application_id"]), None
    if system == "smartlight" and target.get("alarmId"):
        # Mutually exclusive actions on one alarm share an object lock. A new
        # snapshot can follow a *verified* result, never an uncertain attempt.
        before = plan.get("preconditions") or {}
        version = actions._hash([target, before.get("previous_remark")])
        return _key(subject, principal, system, "alarm", target["alarmId"]), version
    # Creation intents use the entire normalized input, not a title, date
    # or amount. The task remains distinct, no caller inherits another card.
    values = plan.get("exact_input")
    if values:
        source = (plan.get("_business_draft") or {}).get("source_submission_id")
        revision = "create:" + actions._hash(source) if source else None
        return _key(subject, principal, system, row["capability_name"], values), revision
    raise PermissionError("Missing verified business target")


def _legacy_conflict(db, subject, system, principal, keys, *, allowed_operations=()):
    """Consult pre-upgrade attempts without copying decisions or inferring success.

    An interrupted old writer may have consumed its authorization before the
    operation returned. The operation ledger remains authoritative after login.
    """
    from .write_authorizations import _json_hash

    allowed = set(allowed_operations)
    for row in db.execute("""SELECT a.* FROM write_authorizations a
        LEFT JOIN operations o ON o.operation_id=a.commit_operation_id AND o.user_subject=a.user_subject
        LEFT JOIN business_target_claims c ON c.consumed=a.commit_operation_id
        WHERE a.user_subject=? AND a.system_id=? AND c.consumed IS NULL
        AND (a.consumed_at IS NOT NULL OR a.commit_operation_id IS NOT NULL OR a.state='consumed')
        AND (o.status IS NULL OR o.status NOT IN ('succeeded','failed','requires_user_action'))""",
        (subject, system)):
        if row["commit_operation_id"] and row["commit_operation_id"] in allowed:
            continue
        if _json_hash(row["plan_json"]) != row["plan_hash"]:
            return True
        try:
            plan = json.loads(row["plan_json"])
            identity = actions._principal(plan.get("session_binding") or {})
            if identity and identity != principal:
                continue
            key, _ = _target(row, plan, principal)
        except (ValueError, TypeError, AttributeError, PermissionError):
            return True
        if key in keys:
            return True
    return False


def _recovery_origin(db, subject, owner, row, plan):
    """Verify an attested oa_pending_recovery child permit directly from TaskHub ledgers."""
    if row["system_id"] != "oa" or not owner:
        return None
    task = db.execute(
        "SELECT origin_endpoint_id,summary_json FROM agent_tasks WHERE task_id=? AND user_subject=?",
        (owner, subject),
    ).fetchone()
    if not task:
        return None
    try:
        permit = json.loads(task["summary_json"] or "{}").get("oaPendingRecovery")
    except ValueError:
        return None
    if not isinstance(permit, dict):
        return None
    from .oa_pending_recovery import ACK_VERSION, PERMIT_KIND, _hash as _rec_hash, _session_hash

    target = plan.get("target") or {}
    origin_task = permit.get("originTaskId")
    origin_op = permit.get("originOperationId")
    if (
        permit.get("kind") != PERMIT_KIND
        or permit.get("newTaskId") != owner
        or permit.get("acknowledgement") != ACK_VERSION
        or permit.get("endpointId") != task["origin_endpoint_id"]
        or permit.get("affairId") != str(target.get("affair_id") or "")
        or permit.get("commitCapability") != row["capability_name"]
        or not origin_task
        or not origin_op
    ):
        return None
    digest = _rec_hash(permit)
    issued = db.execute(
        "SELECT payload_json FROM task_events WHERE task_id=? AND user_subject=? AND event_type='task.oa_recovery.permit_issued'",
        (owner, subject),
    ).fetchall()
    linked = db.execute(
        "SELECT payload_json FROM task_events WHERE task_id=? AND user_subject=? AND event_type='task.oa_recovery.child_created'",
        (origin_task, subject),
    ).fetchall()
    if (
        len(issued) != 1
        or len(linked) != 1
        or json.loads(issued[0][0]).get("permitHash") != digest
        or json.loads(linked[0][0]).get("permitHash") != digest
        or json.loads(linked[0][0]).get("taskId") != owner
    ):
        return None
    session = db.execute(
        "SELECT * FROM sessions WHERE user_subject=? AND system_id='oa' AND session_id=? AND state='active'",
        (subject, row["session_id"]),
    ).fetchone()
    if not session or permit.get("sessionHash") != _session_hash(dict(session)):
        return None
    origin = db.execute(
        """SELECT o.status FROM task_operations t JOIN operations o USING(operation_id)
        WHERE t.task_id=? AND t.user_subject=? AND o.user_subject=? AND o.operation_id=?""",
        (origin_task, subject, subject, origin_op),
    ).fetchone()
    if not origin or origin["status"] != "unknown":
        return None
    return origin_task, origin_op


def _dead_reservation(db, subject, owner):
    """True only when a prior reserve() owner ended without any approved or consumed write."""
    task = db.execute(
        "SELECT status FROM agent_tasks WHERE task_id=? AND user_subject=?",
        (owner, subject),
    ).fetchone()
    if not task or task["status"] not in ("expired", "canceled", "failed"):
        return False
    if db.execute(
        """SELECT 1 FROM task_operations t JOIN write_authorizations a
        ON a.prepare_operation_id=t.operation_id AND a.user_subject=t.user_subject
        WHERE t.task_id=? AND t.user_subject=?
        AND (a.state IN ('approved','consumed') OR a.commit_operation_id IS NOT NULL OR a.consumed_at IS NOT NULL)
        LIMIT 1""",
        (owner, subject),
    ).fetchone():
        return False
    return not db.execute(
        """SELECT 1 FROM task_operations t JOIN field_submissions f
        ON f.create_operation_id=t.operation_id AND f.user_subject=t.user_subject
        WHERE t.task_id=? AND t.user_subject=? AND f.state='pending' LIMIT 1""",
        (owner, subject),
    ).fetchone()


def _latest_succeeded_conflict(db, subject, system, principal, key, version, plan):
    """Retain verified terminal proof even if an intermediate new_snapshot approval expired."""
    if not version:
        return False
    _sync_completed(db, subject, system)
    row = db.execute(
        """SELECT version, finished_at FROM business_target_completed
           WHERE subject=? AND system=? AND target=? AND (principal='' OR principal=?)
           ORDER BY julianday(finished_at) DESC, op_rowid DESC
           LIMIT 1""",
        (subject, system, key, principal),
    ).fetchone()
    if not row:
        return False
    if row["version"] == version:
        return True
    if version.startswith("create:"):
        source = (plan.get("_business_draft") or {}).get("source_submission_id")
        if not source or not db.execute(
            """SELECT 1 FROM field_submissions
               WHERE submission_id=? AND user_subject=? AND julianday(created_at)>julianday(?)""",
            (source, subject, row["finished_at"]),
        ).fetchone():
            return True
    return False


def _generation(db, row, plan):
    subject, system = row["user_subject"], row["system_id"]
    current = db.execute("""SELECT s.*,g.revision FROM sessions s JOIN user_business_grants g
        ON g.user_subject=s.user_subject WHERE s.user_subject=? AND s.system_id=? AND s.session_id=?
        AND s.state='active'""", (subject, system, row["session_id"])).fetchone()
    binding = plan.get("session_binding") or {}
    principal = actions._principal(binding)
    if (not current or not principal or plan.get("user_subject") != subject or
            any(current[key] != binding.get(key) for key in
                ("session_id", "downstream_principal_ref", "expected_principal_ref", "last_verified_at"))):
        raise PermissionError("The business authority has changed")
    return principal, actions._hash([current["revision"], current["authority_generation"], binding])


def _managed(db, subject, owner, row, *, consuming):
    from .conversation_task_scope import managed, presentation_allowed

    if not managed(db, subject, owner):
        return
    task = db.execute("""SELECT b.endpoint,b.conversation,b.kind,i.interaction_id,r.state
        FROM conversation_business_tasks b JOIN agent_tasks t ON t.task_id=b.task_id
            AND t.user_subject=b.subject AND t.agent_host=b.host AND t.origin_endpoint_id=b.endpoint
        JOIN conversations c ON c.id=b.conversation AND c.epoch=b.epoch AND c.subject=b.subject
        JOIN conversation_directory d ON d.conversation=c.id AND d.archived=0
        JOIN task_interactions l ON l.task_id=b.task_id AND l.user_subject=b.subject
        JOIN interactions i ON i.interaction_id=l.interaction_id AND i.user_subject=b.subject
        LEFT JOIN conversation_resumptions r ON r.task_id=b.task_id AND r.interaction=i.interaction_id
        WHERE b.task_id=? AND b.subject=? AND i.interaction_type='execution_authorization'
        AND i.resource_id=? AND i.operation_id=?""",
        (owner, subject, row["authorization_id"], row["prepare_operation_id"])).fetchone()
    if not task or consuming and task["state"] != "started":
        raise PermissionError("Inactive shared decision")
    endpoint = row["decided_endpoint_id"]
    if not endpoint:
        raise PermissionError("Missing decision endpoint")
    if not presentation_allowed(db, subject, endpoint, "execution_authorization", row["authorization_id"]):
        raise PermissionError("Decision endpoint revoked")
    if task["kind"] in ("single", "batch"):
        from .conversation_pending import task_source

        session = actions._oa_session(db, subject)
        revision = db.execute("SELECT revision FROM user_business_grants WHERE user_subject=?", (subject,)).fetchone()
        if not revision:
            raise PermissionError("Original OA identity changed")
        proof = actions._hash([actions._oa_identity(session), revision[0]])
        source = task_source(db, subject, owner)
        from .conversation_task_scope import renewed_decision
        if (not source or source["profile"] != task["kind"] or
                (source["authority"] != proof and not renewed_decision(
                    db, subject, owner, task["interaction_id"], endpoint=endpoint))):
            raise PermissionError("Original OA identity changed")


def guard(db, row, *, commit=None):
    """Bind the first approved decision. Check again atomically at consumption."""
    subject, aid = row["user_subject"], row["authorization_id"]
    if row["capability_name"] == "taihua.work_log.create":
        from .work_log_guard import unknown_day

        day = (json.loads(row["plan_json"]).get("exact_input") or {}).get("log_date")
        if prior := unknown_day(db, subject, day):
            raise PermissionError(prior.message)
    if not heads.enabled(db, subject):
        return
    plan = json.loads(row["plan_json"])
    principal, generation = _generation(db, row, plan)
    key, version = _target(row, plan, principal)
    link = db.execute("""SELECT task_id FROM task_operations WHERE operation_id=? AND user_subject=?""",
                      (row["prepare_operation_id"], subject)).fetchone()
    owner = link[0] if link else (plan.get("_business_draft") or {}).get("task_id") or row["prepare_operation_id"]
    recovery = _recovery_origin(db, subject, owner, row, plan)
    if _legacy_conflict(db, subject, row["system_id"], principal, (key,),
                        allowed_operations=(recovery[1],) if recovery else ()):
        raise PermissionError("A previous submission has no verified outcome")
    _managed(db, subject, owner, row, consuming=bool(commit))
    prior = _lookup(db, key)
    if prior:
        if prior["authorization"] == aid:
            if prior["owner"] != owner or prior["generation"] != generation or prior["consumed"]:
                raise PermissionError("Decision binding changed")
        elif prior["authorization"]:
            # An explicit follow-up to an OA business validation is verified
            # separately by the frozen parent decision and operation chain.
            parent_auth = (plan.get("_business_draft_parent_authorization")
                           or plan.get("_validation_parent_authorization"))
            continuation = (prior["owner"] == owner and prior["consumed"]
                            and parent_auth == prior["authorization"]
                            and prior["status"] == "requires_user_action")
            recovered = bool(recovery and prior["owner"] == recovery[0]
                             and prior["consumed"] == recovery[1] and prior["status"] == "unknown")
            new_snapshot = (version and prior["version"] != version and prior["status"] == "succeeded")
            if new_snapshot and version.startswith("create:"):
                # A later, deliberately created draft may repeat a verified
                # entry. Concurrent copies created before verification may not.
                new_snapshot = db.execute("""SELECT 1 FROM field_submissions
                    WHERE submission_id=? AND user_subject=? AND julianday(created_at)>julianday(?)""",
                    (plan["_business_draft"]["source_submission_id"], subject, prior["finished_at"])).fetchone()
            undecided = _undecided(prior) and not _latest_succeeded_conflict(
                db, subject, row["system_id"], principal, key, version, plan
            )
            if not (continuation or recovered or new_snapshot or undecided):
                raise PermissionError("Another decision owns this target")
        elif prior["owner"] != owner and not _dead_reservation(db, subject, prior["owner"]):
            raise PermissionError("Another preparation owns this target")
    elif _latest_succeeded_conflict(db, subject, row["system_id"], principal, key, version, plan):
        raise PermissionError("Another decision owns this target")
    db.execute("""INSERT INTO business_target_claims(target,owner,authorization,version,generation,consumed)
        VALUES(?,?,?,?,?,?) ON CONFLICT(target) DO UPDATE SET owner=excluded.owner,
        authorization=excluded.authorization,version=excluded.version,
        generation=excluded.generation,consumed=excluded.consumed""", (key, owner, aid, version, generation, commit))
