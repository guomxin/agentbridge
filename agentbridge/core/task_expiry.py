"""Prove an input is untouched before projecting or observing its expiry.

An interaction deadline is never evidence of a business outcome. This module
has no dispatch, session, presentation, or authorization-creation path.
"""

from .interactions import _interaction_from_row
from .store_transactions import store_transaction


# Prove the live interaction, its preparation and the unused fields together.
_INPUT_FIELDS = """
    SELECT t.task_id, t.user_subject, t.current_interaction_id, t.status,
           f.submission_id, f.create_operation_id, f.state,
           EXISTS (SELECT 1 FROM business_drafts d WHERE d.source_submission_id=f.submission_id
                          AND d.revision>1) AS edited,
           julianday(f.expires_at)<=julianday('now') AS elapsed,
           b.batch_id, b.state AS batch_state, b.version AS batch_version, plan.plan_id, plan.state AS plan_state
    FROM agent_tasks t JOIN task_interactions l ON l.task_id=t.task_id
         AND l.user_subject=t.user_subject AND l.interaction_id=t.current_interaction_id
    JOIN interactions i ON i.interaction_id=l.interaction_id AND i.user_subject=t.user_subject
         AND i.interaction_type='business_input' AND i.operation_id=t.current_operation_id
    JOIN field_submissions f ON f.submission_id=i.resource_id AND f.user_subject=t.user_subject
         AND f.session_id=i.session_id AND f.system_id=i.system_id AND f.create_operation_id=i.operation_id
         AND f.expires_at=i.expires_at
    JOIN task_operations o ON o.task_id=t.task_id AND o.user_subject=t.user_subject AND o.operation_id=i.operation_id
    JOIN operations p ON p.operation_id=o.operation_id AND p.user_subject=t.user_subject
         AND p.capability_name=f.capability_name AND p.capability_version=f.capability_version
    LEFT JOIN task_batches b ON b.parent_task_id=t.task_id
    LEFT JOIN task_batch_items item ON item.batch_id=b.batch_id AND item.ordinal=b.current_ordinal
    LEFT JOIN task_plans plan ON plan.parent_task_id=t.task_id
    LEFT JOIN task_plan_steps s ON s.plan_id=plan.plan_id AND s.step_key=plan.current_step_key
    WHERE l.last_state IN ('pending','expired') AND p.status='requires_user_action' AND f.state IN ('pending','expired')
      AND f.submitted_at IS NULL AND f.consumed_at IS NULL AND f.consume_operation_id IS NULL
      AND f.values_json IS NULL AND f.values_hash IS NULL
"""

# Whole-task cancellation and maintenance still require an untouched task.
_INPUT = _INPUT_FIELDS + """
      AND t.status IN ('waiting_user','expired','failed')
      AND (t.status!='failed' OR plan.state='failed')
      AND NOT EXISTS (SELECT 1 FROM conversation_resumptions r WHERE r.task_id=t.task_id)
      AND NOT EXISTS (SELECT 1 FROM business_draft_decisions d WHERE d.task_id=t.task_id
                      OR d.source_submission_id=f.submission_id)
      AND NOT EXISTS (SELECT 1 FROM task_operations a JOIN write_authorizations w
           ON w.prepare_operation_id=a.operation_id WHERE a.task_id=t.task_id)
      AND NOT EXISTS (SELECT 1 FROM task_operations a LEFT JOIN operations prev USING(operation_id)
           WHERE a.task_id=t.task_id AND a.operation_id!=i.operation_id
           AND (a.user_subject!=t.user_subject OR prev.user_subject IS NOT t.user_subject
                OR prev.status!='succeeded'))
      AND (b.batch_id IS NULL OR (b.user_subject=t.user_subject AND plan.plan_id IS NULL
           AND item.operation_id=i.operation_id AND item.interaction_id=i.interaction_id AND item.ordinal=1
           AND b.succeeded_count=0 AND b.skipped_count=0 AND (
            (b.state='waiting_user' AND item.state='waiting_user' AND b.failed_count=0)
            OR (b.state='expired' AND b.failed_count=1 AND item.state='expired'
                AND item.error_code='INTERACTION_EXPIRED'))))
      AND (plan.plan_id IS NULL OR (plan.user_subject=t.user_subject
           AND s.operation_id=i.operation_id AND s.capability_name='taihua.work_log.create.prepare'
           AND plan.commit_operation_id IS NULL AND plan.effect_outcome IS NULL AND (
            (plan.state='waiting_user' AND s.state='waiting_user' AND s.interaction_id=i.interaction_id)
            OR (plan.state='failed' AND s.state='failed' AND s.interaction_id IS NULL
                AND s.error_code='INTERACTION_EXPIRED' AND plan.terminal_reason='INTERACTION_EXPIRED'))))
"""


def current_batch_input(db, task):
    """Only the current field card may be edited or restored after earlier successes.

    Neither an earlier approval nor an unknown dispatch authorizes a later item.
    This proof never permits cancellation of the whole batch.
    """
    row = db.execute(_INPUT_FIELDS + """
        AND t.task_id=? AND t.user_subject=? AND t.current_interaction_id=? AND t.status=?
        AND b.user_subject=t.user_subject AND plan.plan_id IS NULL AND b.system_id=f.system_id
        AND b.capability_name=f.capability_name AND item.operation_id=i.operation_id
        AND item.interaction_id=i.interaction_id AND item.ordinal BETWEEN 2 AND b.total_count
        AND b.succeeded_count=item.ordinal-1 AND b.skipped_count=0
        AND ((t.status='waiting_user' AND b.state='waiting_user' AND item.state='waiting_user' AND b.failed_count=0)
          OR (t.status='partially_succeeded' AND b.state=t.status AND b.failed_count=1
              AND item.state='expired' AND item.error_code='INTERACTION_EXPIRED' AND f.state='expired'))
        AND NOT EXISTS (SELECT 1 FROM conversation_resumptions r WHERE r.task_id=t.task_id
                        AND (r.interaction=i.interaction_id OR r.state!='observed'))
        AND NOT EXISTS (SELECT 1 FROM business_draft_decisions d WHERE d.source_submission_id=f.submission_id)
        AND b.succeeded_count=(SELECT count(*) FROM business_draft_decisions d WHERE d.task_id=t.task_id)
        AND b.succeeded_count=(SELECT count(*) FROM task_operations x JOIN write_authorizations w
                               ON w.prepare_operation_id=x.operation_id WHERE x.task_id=t.task_id)
        AND NOT EXISTS (SELECT 1 FROM task_operations x LEFT JOIN operations prev USING(operation_id)
                        WHERE x.task_id=t.task_id AND (x.user_subject!=t.user_subject
                        OR prev.user_subject IS NOT t.user_subject
                        OR prev.status NOT IN ('succeeded','requires_user_action')))
        AND b.succeeded_count=(SELECT count(*) FROM task_batch_items prior
            JOIN write_authorizations w ON w.commit_operation_id=prior.operation_id AND w.state='consumed'
                AND w.user_subject=t.user_subject
            JOIN business_draft_decisions d ON d.authorization_id=w.authorization_id
                AND d.task_id=t.task_id AND d.user_subject=t.user_subject AND d.interaction_id=prior.interaction_id
                AND d.prepare_operation_id=w.prepare_operation_id AND d.plan_hash=w.plan_hash
                AND json_extract(d.binding_json,'$.batch.itemId')=prior.item_id
                AND json_extract(d.binding_json,'$.batch.resourceRef')=prior.resource_ref
                AND json_extract(d.binding_json,'$.batch.ordinal')=prior.ordinal
            JOIN operations done ON done.operation_id=prior.operation_id AND done.user_subject=t.user_subject
            WHERE prior.batch_id=b.batch_id AND prior.ordinal<item.ordinal
              AND prior.state='succeeded' AND done.status='succeeded')
        AND b.total_count-item.ordinal=(SELECT count(*) FROM task_batch_items later
            WHERE later.batch_id=b.batch_id AND later.ordinal BETWEEN item.ordinal+1 AND b.total_count
              AND later.state='queued' AND later.operation_id IS NULL AND later.interaction_id IS NULL)""",
        (task["task_id"], task["subject"], task["current_interaction_id"], task["status"])).fetchone()
    if row:
        return row, row["state"] == "expired" or bool(row["elapsed"])


def unsubmitted_input(db, task):
    row = db.execute(
        _INPUT + """ AND t.task_id=? AND t.user_subject=? AND t.current_interaction_id=? AND t.status=?""",
        (task["task_id"], task["subject"], task["current_interaction_id"], task["status"]),
    ).fetchone()
    if not row:
        return None
    expired = row["state"] == "expired" or bool(row["elapsed"])
    if not expired and (task["status"] != "waiting_user" or row["plan_state"] == "failed"
                        or row["batch_state"] == "expired"):
        return None
    if task["kind"] in ("single", "batch", "fill"):
        if bool(row["batch_id"]) != (task["kind"] == "batch") or bool(row["plan_id"]) != (task["kind"] == "fill"):
            return None
    return row, expired


def only_created_sql(alias):
    """Same negative evidence for maintenance and historical observations."""
    return f"""{alias}.current_operation_id IS NULL AND {alias}.current_interaction_id IS NULL
        AND NOT EXISTS (SELECT 1 FROM task_operations o WHERE o.task_id={alias}.task_id)
        AND NOT EXISTS (SELECT 1 FROM task_interactions i WHERE i.task_id={alias}.task_id)
        AND NOT EXISTS (SELECT 1 FROM task_artifacts a WHERE a.task_id={alias}.task_id)
        AND NOT EXISTS (SELECT 1 FROM task_events e WHERE e.task_id={alias}.task_id
                        AND e.event_type <> 'task.created')"""


def admin_stage(db, *, split_created=False):
    """Read-only SQL for an agent_tasks row aliased t. Never grant a task action."""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    # The standalone task/skill stores can run without Workspace or card ledgers.
    created = uncertain = unsubmitted = ""
    if split_created and {"task_operations", "task_interactions", "task_artifacts", "task_events"} <= tables:
        created = f"WHEN t.status='expired' AND {only_created_sql('t')} THEN 'created_only'"
    if "conversation_resumptions" in tables:
        uncertain = """WHEN t.status='outcome_unknown' OR EXISTS (
            SELECT 1 FROM conversation_resumptions r WHERE r.task_id=t.task_id
            AND r.interaction=t.current_interaction_id AND r.state='uncertain') THEN 'outcome_unknown'"""
    if {"conversation_resumptions", "interactions", "task_interactions", "field_submissions", "operations", "task_operations",
            "business_drafts", "business_draft_decisions", "write_authorizations", "task_batches",
            "task_batch_items", "task_plans", "task_plan_steps"} <= tables:
        unsubmitted = f"""WHEN t.status IN ('waiting_user','expired','failed') AND t.current_interaction_id IS NOT NULL
            AND EXISTS(SELECT 1 FROM ({_INPUT}) proof WHERE proof.task_id=t.task_id
              AND (proof.elapsed OR proof.state='expired')) THEN 'input_expired'"""
    if not created and not uncertain:
        return "t.status"
    return f"CASE {uncertain} {unsubmitted} {created} ELSE t.status END"


# Cleared sessions deliberately keep their business tasks. Keep this observation
# separate from the dispatch queue and from the original, live-card poller.
_DETACHED = """
    SELECT t.rowid AS position, t.task_id, t.user_subject AS subject, t.status, t.version, t.current_interaction_id,
           t.current_operation_id, b.kind, i.interaction_type, i.resource_id
    FROM agent_tasks t JOIN conversation_business_tasks b ON b.task_id=t.task_id AND b.subject=t.user_subject
    JOIN task_interactions l ON l.task_id=t.task_id AND l.user_subject=t.user_subject
        AND l.interaction_id=t.current_interaction_id
    JOIN interactions i ON i.interaction_id=l.interaction_id AND i.user_subject=t.user_subject
    LEFT JOIN field_submissions f ON i.interaction_type='business_input' AND f.submission_id=i.resource_id
        AND f.user_subject=t.user_subject
    LEFT JOIN write_authorizations a ON i.interaction_type='execution_authorization'
        AND a.authorization_id=i.resource_id AND a.user_subject=t.user_subject
    WHERE b.conversation IS NULL AND b.epoch IS NULL AND t.status='waiting_user'
      AND (i.interaction_type!='execution_authorization' OR (a.state IN ('pending','expired')
           AND a.commit_operation_id IS NULL AND a.consumed_at IS NULL AND a.decided_endpoint_id IS NULL
           AND ((a.state='pending' AND a.decided_at IS NULL)
                OR (a.state='expired' AND a.decided_at=a.updated_at))))
      AND t.finished_at IS NULL AND l.last_state='pending'
      AND NOT EXISTS(SELECT 1 FROM task_operations x JOIN write_authorizations prior
          ON prior.prepare_operation_id=x.operation_id WHERE x.task_id=t.task_id
          AND (i.interaction_type!='execution_authorization' OR prior.authorization_id!=i.resource_id))
      AND (julianday(i.expires_at)<=julianday('now') OR f.state='expired' OR a.state='expired')
      AND NOT EXISTS(SELECT 1 FROM conversation_resumptions r WHERE r.task_id=t.task_id)
      AND NOT EXISTS(SELECT 1 FROM business_draft_decisions d WHERE d.task_id=t.task_id)
      AND NOT EXISTS(SELECT 1 FROM task_operations x JOIN operations o USING(operation_id)
          WHERE x.task_id=t.task_id AND o.status IN ('pending','running','unknown'))
"""


def detached_candidates(db, after=0, limit=32):
    """Bound each pass and advance past ineligible or damaged historical rows."""
    return db.execute(
        _DETACHED + " AND t.rowid>? ORDER BY t.rowid LIMIT ?", (after, limit)
    ).fetchall()


def _expire_resource(service, db, task, record):
    kind, resource = task["interaction_type"], task["resource_id"]
    if kind == "business_input":
        card = unsubmitted_input(db, task)
        if not card or not card[1] or (card[0]["plan_id"] and task["kind"] != "fill"):
            return
        store = service.field_submissions
        row = store._select(db, resource)
        store._verify_integrity(row, include_values=False)
    else:
        # Neither a login in progress nor a previous authorization decision is an
        # abandoned request. Do not infer the outcome of a plan or batch here.
        if db.execute(
            """SELECT 1 FROM task_batches WHERE parent_task_id=?
               UNION ALL SELECT 1 FROM task_plans WHERE parent_task_id=?""",
            (task["task_id"], task["task_id"]),
        ).fetchone():
            return
        if kind == "credential":
            if task["current_operation_id"] or record["operation_id"]:
                return
            store = service.challenges
            ident = service._credential_challenge_id(record)
            if resource not in (ident, f"{ident}:{task['task_id']}"):
                return
            row = store._select(db, ident)
            if row["claimed_at"] is not None:
                return
        elif kind == "execution_authorization":
            store = service.write_authorizations
            row = store._select(db, resource)
            if (row["prepare_operation_id"] != record["operation_id"]
                    or record["operation_id"] != task["current_operation_id"]
                    or not db.execute(
                        """SELECT 1 FROM task_operations x JOIN operations o USING(operation_id,user_subject)
                           WHERE x.task_id=? AND x.user_subject=? AND x.operation_id=?
                             AND o.status='requires_user_action'""",
                        (task["task_id"], task["subject"], record["operation_id"]),
                    ).fetchone()):
                return
        else:
            return
    if row["state"] not in ("pending", "expired") or any(
        row[k] != record[k] for k in ("user_subject", "session_id", "system_id", "expires_at")
    ):
        return
    return store._expire_if_needed(db, row)["state"] == "expired"


def observe_detached(service, candidate):
    """Seal the exact current card and record one expiry under the same writer lock."""
    tid, subject, iid = candidate["task_id"], candidate["subject"], candidate["current_interaction_id"]
    with store_transaction(service.tasks) as db:
        task = db.execute(
            _DETACHED + " AND t.task_id=? AND t.user_subject=? AND t.current_interaction_id=? AND t.version=?",
            (tid, subject, iid, candidate["version"]),
        ).fetchone()
        if not task or task["current_operation_id"] != candidate["current_operation_id"]:
            return
        record = _interaction_from_row(service.interactions._select(db, iid))
        if record["resume_spec"].get("taskId", tid) != tid or not _expire_resource(service, db, task, record):
            return
        service.tasks.link_interaction(
            task_id=tid, user_subject=subject, interaction_record=record,
            interaction={"type": record["interaction_type"], "state": "expired"}, connection=db,
        )
        batch = db.execute(
            "SELECT current_ordinal FROM task_batches WHERE parent_task_id=? AND user_subject=?", (tid, subject)
        ).fetchone()
        if batch:
            service.tasks.fail_current_batch_item(
                parent_task_id=tid, user_subject=subject, operation_id=record["operation_id"],
                expected_ordinal=batch[0], expected_interaction_id=iid, item_state="expired",
                error_code="INTERACTION_EXPIRED", connection=db,
            )
    # Plan recovery also checks the step pointer. Acquire its own lock outside
    # the SQLite write transaction, never in reverse order.
    if task["kind"] == "fill":
        service.task_plan_runtime.handle_terminal_interaction(
            user_subject=subject, interaction_id=iid, interaction_state="expired"
        )
