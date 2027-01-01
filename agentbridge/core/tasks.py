from __future__ import annotations
from agentbridge.core import (telegram_media_receipts, telegram_notification_delivery, telegram_timeline_projection,
                              workspace_query_delivery, workspace_text_delivery, workspace_media_delivery)
from agentbridge.core.chat_mirror import private_bot_digest_kind, private_bot_chat_kind
from agentbridge.core.store_transactions import store_transaction
from agentbridge.core.conversation_task_scope import managed, private_tasks
from agentbridge.core.endpoint_instances import PRIVATE_BOT_HOSTS, endpoint_instances, instance_key
from agentbridge.core.commit_notifications import (
    track_transaction, mark_transaction_change, transaction_committed, transaction_closed,
)
import re

from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable, Iterator
from urllib.parse import quote, urlparse
from uuid import uuid4


from agentbridge.core.task_state_rules import (
    operation_observation, interaction_observation, plan_task_status,
    terminal_transition, batch_failure_status, batch_task_status, task_finished_at,
    TASK_STATUSES,
    ACTIVE_TASK_STATUSES,
    TERMINAL_TASK_STATUSES,
    BATCH_STATES,
    ACTIVE_BATCH_STATES,
    BATCH_ITEM_STATES,
    _task_status_for_operation,
    _event_type_for_operation,
    _task_status_for_interaction,
    _event_type_for_interaction,
    _interaction_may_update_task,
)
from agentbridge.core.task_projections import (
    batch_task_summary,
    _endpoint_from_row,
    _task_from_row,
    _batch_from_row,
    _batch_item_from_row,
    _artifact_from_row,
    _event_from_row,
    _outbox_from_row,
    _timeline_from_row,
    _continuation_from_row,
    _artifact_delivery_aggregate, _artifact_delivery_outcome,
)


CONTINUATION_STATES = {"awaiting_selection", "selected", "expired", "cleared"}
CONTINUATION_EXECUTION_MODES = {"observe_only", "resume", "follow_up"}
ARTIFACT_DELIVERY_STATES = {
    "attachment_sent",
    "fallback_link_sent",
    "failed",
}
REFRESHABLE_ARTIFACT_TYPES = {
    "certificate_scan",
    "oa_addressbook_report",
    "smartlight_report",
}

PULL_BASED_CLIENT_TYPES = {"web", "webchat"}
ORPHAN_TASK_MAX_AGE_MINUTES = 15
TIMELINE_TEXT_MAX_CHARACTERS = 50_000
WORKSPACE_RESPONSE_MAX_CHARACTERS = 200_000


def _workspace_task_scope(scope):
    """Resolve in SQL before limiting, counting or projecting events for a Workspace view."""
    if scope is None:
        return "", []
    instance, endpoints = scope
    if not instance or not endpoints:
        return " AND 0", []
    # The origin is necessary even with a lease. It prevents a revoked Telegram
    # pairing or a re-owned endpoint from regaining access via a historical lease.
    return """ AND agent_tasks.origin_endpoint_id IN (SELECT value FROM json_each(?))
        AND EXISTS (SELECT 1 FROM client_endpoints e WHERE e.endpoint_id=agent_tasks.origin_endpoint_id
                    AND e.agent_host=agent_tasks.agent_host AND e.user_subject=agent_tasks.user_subject
                    AND e.state='active')
        AND NOT EXISTS (SELECT 1 FROM agent_task_coordinator_leases l WHERE l.task_id=agent_tasks.task_id
            AND (l.user_subject<>agent_tasks.user_subject OR l.agent_host<>agent_tasks.agent_host
                 OR (l.host_instance_id<>? AND (agent_tasks.agent_host<>'openclaw' OR ?<>'openclaw-default' OR
                     EXISTS(SELECT 1 FROM workspace_host_instances h WHERE h.instance_id=l.host_instance_id)))))""", [
        json.dumps(endpoints), instance, instance
    ]


class TaskNotFound(KeyError):
    pass


class TaskIntegrityError(RuntimeError):
    pass


def _is_pull_based_endpoint(endpoint: sqlite3.Row | dict[str, Any]) -> bool:
    return str(endpoint["client_type"] or "").lower() in PULL_BASED_CLIENT_TYPES


NANOBOT_WORKSPACE_MIRROR = "nanobot_workspace_text_v1"


def _delivery_scope(db, ownership, endpoint):
    destination = ownership.get(endpoint["endpoint_id"])
    source_ids = [key for key, scope in ownership.items() if scope == destination]
    if destination is None and endpoint["agent_host"] not in {"openclaw", *PRIVATE_BOT_HOSTS}:
        # A standalone Task Hub can return the original task event to the very same
        # endpoint even before an external host has registered its instance.
        return """d.payload_type='task_event' AND EXISTS (
            SELECT 1 FROM agent_tasks t WHERE t.task_id=d.task_id AND t.user_subject=d.user_subject
            AND t.agent_host=? AND t.origin_endpoint_id=d.endpoint_id)""", (endpoint["agent_host"],)
    if endpoint["agent_host"] in PRIVATE_BOT_HOSTS:
        original_task = """d.payload_type='task_event' AND json_type(d.payload_json,'$.watchPairProof') IS NULL AND EXISTS (
            SELECT 1 FROM agent_tasks t WHERE t.task_id=d.task_id AND t.user_subject=d.user_subject
              AND t.agent_host=? AND t.origin_endpoint_id=d.endpoint_id) AND ?"""
        if not destination or endpoint["client_type"] != "telegram":
            return original_task, (endpoint["agent_host"], bool(destination))
        from agentbridge.workspace.telegram_pilot_links import mirror_binding, mirror_pair_proof, mirror_sender_ids
        from agentbridge.workspace.telegram_pair_migration import independent, grant_generation
        migrated = endpoint["agent_host"] == "nanobot" and independent(db, endpoint["user_subject"], destination[1], endpoint["account_id"])
        binding = mirror_binding(db, endpoint["user_subject"], destination[1], ownership)
        if (not binding or endpoint["account_id"] != binding["bot"]
                or mirror_sender_ids(db, endpoint["user_subject"], binding) != [endpoint["external_subject"]]):
            return ("0", ()) if migrated else (original_task, (endpoint["agent_host"], True))
        proof = mirror_pair_proof(db, endpoint["user_subject"], binding, endpoint["external_subject"])
        companion_task = """d.payload_type='task_event' AND json_type(d.payload_json,'$.watchPairProof') IS NULL AND EXISTS (
            SELECT 1 FROM agent_tasks t WHERE t.task_id=d.task_id AND t.user_subject=d.user_subject
              AND t.agent_host=? AND t.origin_endpoint_id=?)"""
        generation_args = ()
        if migrated:
            grant = grant_generation(db, endpoint["user_subject"], destination[1], endpoint["account_id"], endpoint["external_subject"])
            if not grant:
                return "0", ()
            generation_args = (grant["generation"],)
            generation_check = " AND json_extract(d.payload_json,'$.pairGeneration')=?"
            original_task += generation_check
            companion_task += generation_check
        digest = """d.payload_type='timeline_message' AND d.task_id=''
            AND json_extract(d.payload_json,'$.mirrorKind')=? AND json_extract(d.payload_json,'$.pairProof')=?
            AND json_extract(d.payload_json,'$.source.endpointId')=? AND json_extract(d.payload_json,'$.role')='assistant'
            AND json_extract(d.payload_json,'$.entryId')=d.event_id AND json_type(d.payload_json,'$.targetEndpointBinding')='text'"""
        # Central watch tasks may originate at the owner's other Workspace. Only
        # a selected destination with its enqueue-time pairing may read this event.
        watch = """d.payload_type='task_event'
            AND json_extract(d.payload_json,'$.eventType') IN ('business_watch.changed','business_watch.completed')
            AND json_extract(d.payload_json,'$.watchPairProof')=?
            AND EXISTS (SELECT 1 FROM agent_tasks t WHERE t.task_id=d.task_id AND t.user_subject=d.user_subject
                AND json_extract(t.summary_json,'$.businessWatchId')=json_extract(d.payload_json,'$.payload.watchId'))"""
        result_view = """d.payload_type='workspace_result_view' AND ?='pi'
            AND json_extract(d.payload_json,'$.pairProof')=?
            AND json_extract(d.payload_json,'$.sourceEndpointId')=?
            AND EXISTS(SELECT 1 FROM agent_tasks t WHERE t.task_id=d.task_id AND t.user_subject=d.user_subject
                AND t.agent_host='pi' AND t.origin_endpoint_id=json_extract(d.payload_json,'$.sourceEndpointId'))"""
        return f"""({original_task}) OR ({companion_task}) OR ({watch}) OR ({digest}) OR ({result_view}) OR (d.payload_type='timeline_message' AND d.task_id=''
            AND json_extract(d.payload_json,'$.mirrorKind')=? AND json_extract(d.payload_json,'$.pairProof')=? AND EXISTS (
                SELECT 1 FROM user_timeline u WHERE u.entry_id=d.event_id AND u.user_subject=d.user_subject
                AND u.source_endpoint_id=? AND u.task_id IS NULL AND u.entry_type='chat_message'
                AND (u.dedupe_key LIKE 'message:workspace:'||u.role||':%' OR
                    (u.role='user' AND u.dedupe_key LIKE 'message:workspace:quick-query:user:%'
                     AND EXISTS (SELECT 1 FROM workspace_query_destinations p WHERE p.question_id=u.entry_id
                        AND p.endpoint_id=d.endpoint_id AND p.pair_proof=json_extract(d.payload_json,'$.pairProof'))))
                AND json_extract(d.payload_json,'$.source.clientType')='web'
                AND NOT EXISTS (SELECT 1 FROM json_each(d.payload_json)
                  WHERE key NOT IN ('mirrorKind','pairProof','entryId','sequence','role','text','createdAt','source'))
                AND NOT EXISTS (SELECT 1 FROM json_each(d.payload_json,'$.source') WHERE key NOT IN ('endpointId','clientType'))
                AND u.sequence=json_extract(d.payload_json,'$.sequence')
                AND u.source_endpoint_id=json_extract(d.payload_json,'$.source.endpointId')
                AND u.role=json_extract(d.payload_json,'$.role')
                AND u.entry_id=json_extract(d.payload_json,'$.entryId')
                AND u.text=json_extract(d.payload_json,'$.text')))""", (endpoint["agent_host"], True, *generation_args, endpoint["agent_host"], binding["endpoint_id"], *generation_args, proof,
                    private_bot_digest_kind(endpoint["agent_host"]), proof, binding["endpoint_id"],
                    endpoint["agent_host"], proof, binding["endpoint_id"],
                    private_bot_chat_kind(endpoint["agent_host"]), proof, binding["endpoint_id"])
    marks = ",".join("?" for _ in source_ids) or "NULL"
    # Digest-only rows carry an explicit destination binding and have no public
    # timeline entry. The digest sender separately revalidates that binding.
    predicate = f"""
        (d.payload_type='task_event' AND EXISTS (
            SELECT 1 FROM agent_tasks t WHERE t.task_id=d.task_id AND t.user_subject=d.user_subject
              AND t.agent_host=? AND t.origin_endpoint_id IN ({marks})))
        OR (d.payload_type='timeline_message' AND json_extract(d.payload_json,'$.source.endpointId') IN ({marks})
            AND (EXISTS (SELECT 1 FROM user_timeline u WHERE u.entry_id=d.event_id AND u.user_subject=d.user_subject
                AND u.source_endpoint_id=json_extract(d.payload_json,'$.source.endpointId'))
                OR json_type(d.payload_json,'$.targetEndpointBinding')='text'))
    """
    return predicate, (endpoint["agent_host"], *source_ids, *source_ids)


class TaskHubStore:
    """Persistent, non-sensitive task continuity ledger."""

    def __init__(self, db_path: Path | str, *, maintain_on_startup: bool = True) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()
        if maintain_on_startup:
            self.run_startup_maintenance()

    @contextmanager
    def _connect(self, *, timeout: float = 30) -> Iterator[sqlite3.Connection]:
        from agentbridge.core.sqlite_pool import sqlite_connection

        with sqlite_connection(self.db_path, timeout=timeout, foreign_keys=True, track_commits=True) as connection:
            yield connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            workspace_query_delivery.initialize(connection)
            telegram_notification_delivery.initialize(connection)
            workspace_text_delivery.initialize(connection)
            telegram_timeline_projection.initialize(connection)
            telegram_media_receipts.initialize(connection)
            workspace_media_delivery.initialize(connection)
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS client_endpoints (
                    endpoint_id TEXT PRIMARY KEY,
                    user_subject TEXT NOT NULL,
                    token_id TEXT NOT NULL,
                    agent_host TEXT NOT NULL,
                    endpoint_key TEXT NOT NULL,
                    client_type TEXT NOT NULL,
                    external_subject TEXT NOT NULL,
                    account_id TEXT,
                    conversation_ref TEXT NOT NULL,
                    label TEXT,
                    capabilities_json TEXT NOT NULL,
                    route_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    UNIQUE (agent_host, endpoint_key)
                );

                CREATE INDEX IF NOT EXISTS client_endpoints_subject_state
                ON client_endpoints (user_subject, state, updated_at);

                CREATE TABLE IF NOT EXISTS agent_tasks (
                    task_id TEXT PRIMARY KEY,
                    user_subject TEXT NOT NULL,
                    agent_host TEXT NOT NULL,
                    host_task_key TEXT NOT NULL,
                    origin_endpoint_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    summary_json TEXT NOT NULL,
                    current_operation_id TEXT,
                    current_interaction_id TEXT,
                    active_conversation_ref TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT,
                    UNIQUE (user_subject, agent_host, host_task_key)
                );

                CREATE INDEX IF NOT EXISTS agent_tasks_subject_status
                ON agent_tasks (user_subject, status, updated_at);

                CREATE INDEX IF NOT EXISTS agent_tasks_subject_created
                ON agent_tasks (user_subject, created_at, task_id);

                CREATE TABLE IF NOT EXISTS task_events (
                    event_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    user_subject TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    causation_ref TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS task_events_task_created
                ON task_events (task_id, created_at);

                CREATE TABLE IF NOT EXISTS artifact_report_receipt_custody (
                    event_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    proof_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS task_operations (
                    task_id TEXT NOT NULL,
                    operation_id TEXT NOT NULL UNIQUE,
                    user_subject TEXT NOT NULL,
                    linked_at TEXT NOT NULL,
                    PRIMARY KEY (task_id, operation_id)
                );

                CREATE TABLE IF NOT EXISTS task_interactions (
                    task_id TEXT NOT NULL,
                    interaction_id TEXT NOT NULL UNIQUE,
                    user_subject TEXT NOT NULL,
                    linked_at TEXT NOT NULL,
                    last_state TEXT,
                    last_observed_at TEXT,
                    PRIMARY KEY (task_id, interaction_id)
                );

                CREATE TABLE IF NOT EXISTS task_artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    user_subject TEXT NOT NULL,
                    artifact_type TEXT NOT NULL,
                    source_ref TEXT NOT NULL UNIQUE,
                    filename TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    byte_size INTEGER NOT NULL,
                    download_url TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS task_artifacts_task_created
                ON task_artifacts (task_id, created_at);

                CREATE INDEX IF NOT EXISTS task_artifacts_subject_state
                ON task_artifacts (user_subject, state, expires_at);

                CREATE TABLE IF NOT EXISTS task_subscriptions (
                    subscription_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    endpoint_id TEXT NOT NULL,
                    user_subject TEXT NOT NULL,
                    event_filters_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (task_id, endpoint_id)
                );

                CREATE TABLE IF NOT EXISTS notification_outbox (
                    delivery_id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    endpoint_id TEXT NOT NULL,
                    user_subject TEXT NOT NULL,
                    payload_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL,
                    next_attempt_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    acknowledged_at TEXT,
                    UNIQUE (event_id, endpoint_id, payload_type)
                );

                CREATE INDEX IF NOT EXISTS notification_outbox_endpoint_state
                ON notification_outbox (endpoint_id, state, next_attempt_at);

                CREATE TABLE IF NOT EXISTS user_timeline (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id TEXT NOT NULL UNIQUE,
                    user_subject TEXT NOT NULL,
                    entry_type TEXT NOT NULL,
                    dedupe_key TEXT NOT NULL,
                    source_endpoint_id TEXT,
                    task_id TEXT,
                    role TEXT,
                    text TEXT,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE (user_subject, dedupe_key)
                );

                CREATE INDEX IF NOT EXISTS user_timeline_subject_sequence
                ON user_timeline (user_subject, sequence);

                CREATE INDEX IF NOT EXISTS user_timeline_subject_type_created
                ON user_timeline (user_subject, entry_type, created_at, entry_id);

                CREATE TABLE IF NOT EXISTS task_continuations (
                    endpoint_id TEXT PRIMARY KEY,
                    user_subject TEXT NOT NULL,
                    agent_host TEXT NOT NULL,
                    selected_task_id TEXT,
                    candidate_task_ids_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    execution_mode TEXT NOT NULL,
                    reason TEXT,
                    expires_at TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS task_continuations_subject_state
                ON task_continuations (user_subject, state, updated_at);

                CREATE TABLE IF NOT EXISTS task_batches (
                    batch_id TEXT PRIMARY KEY,
                    parent_task_id TEXT NOT NULL UNIQUE,
                    user_subject TEXT NOT NULL,
                    system_id TEXT NOT NULL,
                    capability_name TEXT NOT NULL,
                    selection_summary_json TEXT NOT NULL,
                    source_snapshot_hash TEXT NOT NULL,
                    failure_policy TEXT NOT NULL,
                    state TEXT NOT NULL,
                    current_ordinal INTEGER NOT NULL,
                    total_count INTEGER NOT NULL,
                    succeeded_count INTEGER NOT NULL,
                    failed_count INTEGER NOT NULL,
                    skipped_count INTEGER NOT NULL,
                    version INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT
                );

                CREATE INDEX IF NOT EXISTS task_batches_subject_state
                ON task_batches (user_subject, state, updated_at);

                CREATE TABLE IF NOT EXISTS task_batch_items (
                    item_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    resource_ref TEXT NOT NULL,
                    resource_ref_hash TEXT NOT NULL,
                    display_summary_json TEXT NOT NULL,
                    source_fingerprint TEXT NOT NULL,
                    state TEXT NOT NULL,
                    operation_id TEXT,
                    interaction_id TEXT,
                    result_summary_json TEXT NOT NULL,
                    error_code TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT,
                    UNIQUE (batch_id, ordinal),
                    UNIQUE (batch_id, resource_ref_hash)
                );

                CREATE INDEX IF NOT EXISTS task_batch_items_batch_state
                ON task_batch_items (batch_id, state, ordinal);
                """
            )
            self._migrate_task_interaction_observations(connection)

    @staticmethod
    def _migrate_task_interaction_observations(
        connection: sqlite3.Connection,
    ) -> None:
        columns = {
            str(row["name"])
            for row in connection.execute(
                "PRAGMA table_info(task_interactions)"
            ).fetchall()
        }
        if "last_state" not in columns:
            connection.execute(
                "ALTER TABLE task_interactions ADD COLUMN last_state TEXT"
            )
        if "last_observed_at" not in columns:
            connection.execute(
                "ALTER TABLE task_interactions ADD COLUMN last_observed_at TEXT"
            )

    def run_startup_maintenance(self) -> None:
        """Repair local history in order, atomically; never dispatch business work."""
        with self._connect() as connection:
            self._backfill_task_interaction_observations(connection)
            self._repair_terminal_task_statuses(connection)
            self._expire_orphan_task_shells(connection)
            self._reconcile_pull_based_deliveries(connection)

    @staticmethod
    def _backfill_task_interaction_observations(connection: sqlite3.Connection) -> None:
        event_states = {
            "task.interaction.waiting": "pending",
            "task.interaction.completed": "completed",
            "task.canceled": "declined",
            "task.interaction.expired": "expired",
            "task.interaction.failed": "failed",
            "task.interaction.superseded": "superseded",
        }
        rows = connection.execute(
            """
            SELECT interaction_id
            FROM task_interactions
            WHERE last_state IS NULL
            """
        ).fetchall()
        for row in rows:
            event = connection.execute(
                """
                SELECT event_type, created_at
                FROM task_events
                WHERE causation_ref = ?
                  AND (
                      event_type LIKE 'task.interaction.%'
                      OR event_type = 'task.canceled'
                  )
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (row["interaction_id"],),
            ).fetchone()
            state = event_states.get(str(event["event_type"])) if event else None
            if state:
                connection.execute(
                    """
                    UPDATE task_interactions
                    SET last_state = ?, last_observed_at = ?
                    WHERE interaction_id = ?
                    """,
                    (state, event["created_at"], row["interaction_id"]),
                )

    @staticmethod
    def _repair_terminal_task_statuses(
        connection: sqlite3.Connection,
    ) -> None:
        connection.execute(
            """
            UPDATE agent_tasks
            SET status = 'succeeded',
                version = version + 1,
                updated_at = COALESCE(
                    (
                        SELECT MAX(task_artifacts.created_at)
                        FROM task_artifacts
                        WHERE task_artifacts.task_id = agent_tasks.task_id
                          AND task_artifacts.artifact_type = 'certificate_scan'
                    ),
                    updated_at
                ),
                finished_at = COALESCE(
                    (
                        SELECT MAX(task_artifacts.created_at)
                        FROM task_artifacts
                        WHERE task_artifacts.task_id = agent_tasks.task_id
                          AND task_artifacts.artifact_type = 'certificate_scan'
                    ),
                    updated_at
                )
            WHERE status IN ('active', 'waiting_user', 'running')
              AND title = 'Prepare and Deliver One OA Certificate Scan'
              AND EXISTS (
                  SELECT 1 FROM task_artifacts
                  WHERE task_artifacts.task_id = agent_tasks.task_id
                    AND task_artifacts.artifact_type = 'certificate_scan'
              )
            """
        )
        interactions_table = connection.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'interactions'
            """
        ).fetchone()
        if interactions_table is not None:
            connection.execute(
                """
                UPDATE agent_tasks
                SET status = 'succeeded',
                    version = version + 1,
                    updated_at = COALESCE(
                        (
                            SELECT task_interactions.last_observed_at
                            FROM task_interactions
                            WHERE task_interactions.interaction_id =
                                agent_tasks.current_interaction_id
                        ),
                        updated_at
                    ),
                    finished_at = COALESCE(
                        (
                            SELECT task_interactions.last_observed_at
                            FROM task_interactions
                            WHERE task_interactions.interaction_id =
                                agent_tasks.current_interaction_id
                        ),
                        updated_at
                    )
                WHERE status IN ('active', 'waiting_user', 'running')
                  AND current_operation_id IS NULL
                  AND current_interaction_id IS NOT NULL
                  AND EXISTS (
                      SELECT 1
                      FROM task_interactions
                      JOIN interactions
                        ON interactions.interaction_id =
                           task_interactions.interaction_id
                      WHERE task_interactions.interaction_id =
                            agent_tasks.current_interaction_id
                        AND task_interactions.last_state = 'completed'
                        AND interactions.interaction_type = 'credential'
                  )
                """
            )
        operations_table = connection.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'operations'
            """
        ).fetchone()
        if operations_table is None:
            return
        connection.execute(
            """
            UPDATE agent_tasks
            SET status = 'succeeded',
                version = version + 1,
                current_interaction_id = COALESCE(
                    (
                        SELECT task_interactions.interaction_id
                        FROM task_interactions
                        WHERE task_interactions.task_id =
                            agent_tasks.task_id
                          AND (
                              task_interactions.last_state IS NULL
                              OR task_interactions.last_state NOT IN (
                                  'pending', 'processing'
                              )
                          )
                        ORDER BY task_interactions.linked_at DESC
                        LIMIT 1
                    ),
                    current_interaction_id
                ),
                finished_at = COALESCE(
                    (
                        SELECT operations.finished_at
                        FROM operations
                        WHERE operations.operation_id =
                            agent_tasks.current_operation_id
                    ),
                    updated_at
                )
            WHERE status IN ('active', 'waiting_user', 'running')
              AND current_operation_id IS NOT NULL
              AND NOT (
                  COALESCE(json_extract(summary_json, '$.command.kind'), '') = 'oa_pending_query'
                  AND COALESCE(json_type(summary_json, '$.command.remainingContext'), '') = 'object'
                  AND COALESCE(json_extract(summary_json, '$.command.state'), '') = 'pending'
                  AND EXISTS (
                      SELECT 1 FROM task_events e
                      WHERE e.task_id = agent_tasks.task_id AND e.user_subject = agent_tasks.user_subject
                        AND e.event_type = 'task.prepare.requested'
                        AND e.causation_ref = json_extract(agent_tasks.summary_json, '$.command.commandKey')
                        AND json_extract(e.payload_json, '$.intentHash') = json_extract(agent_tasks.summary_json, '$.command.intentHash')
                  )
              )
              AND EXISTS (
                  SELECT 1 FROM operations
                  WHERE operations.operation_id =
                        agent_tasks.current_operation_id
                    AND operations.status = 'succeeded'
              )
            """
        )
        connection.execute(
            """
            UPDATE agent_tasks
            SET status = 'superseded',
                version = version + 1,
                updated_at = COALESCE(
                    (
                        SELECT task_interactions.last_observed_at
                        FROM task_interactions
                        WHERE task_interactions.interaction_id =
                            agent_tasks.current_interaction_id
                    ),
                    updated_at
                ),
                finished_at = COALESCE(
                    (
                        SELECT task_interactions.last_observed_at
                        FROM task_interactions
                        WHERE task_interactions.interaction_id =
                            agent_tasks.current_interaction_id
                    ),
                    updated_at
                )
            WHERE status IN ('active', 'waiting_user', 'running')
              AND current_interaction_id IS NOT NULL
              AND EXISTS (
                  SELECT 1 FROM task_interactions
                  WHERE task_interactions.interaction_id =
                        agent_tasks.current_interaction_id
                    AND task_interactions.last_state = 'superseded'
              )
            """
        )

    @staticmethod
    def _expire_orphan_task_shells(
        connection: sqlite3.Connection,
        *,
        max_age_minutes: int = ORPHAN_TASK_MAX_AGE_MINUTES,
    ) -> int:
        """Expire stale task rows that have no remaining user action."""
        from .task_expiry import only_created_sql

        cutoff = _utc_before(minutes=max_age_minutes)
        cursor = connection.execute(
            f"""
            UPDATE agent_tasks
            SET status = 'expired',
                version = version + 1,
                finished_at = COALESCE(finished_at, updated_at)
            WHERE status IN ('active', 'waiting_user', 'running')
              AND created_at <= ?
              AND {only_created_sql('agent_tasks')}
            """,
            (cutoff,),
        )
        expired = max(int(cursor.rowcount or 0), 0)
        operations_table = connection.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'operations'
            """
        ).fetchone()
        if operations_table is None:
            return expired
        cursor = connection.execute(
            """
            UPDATE agent_tasks
            SET status = 'expired',
                version = version + 1,
                finished_at = COALESCE(finished_at, updated_at)
            WHERE status = 'waiting_user'
              AND updated_at <= ?
              AND current_operation_id IS NOT NULL
              AND current_interaction_id IS NULL
              AND EXISTS (
                  SELECT 1 FROM operations
                  WHERE operations.operation_id =
                        agent_tasks.current_operation_id
                    AND operations.status = 'requires_user_action'
                    AND operations.finished_at IS NOT NULL
              )
              AND NOT EXISTS (
                  SELECT 1 FROM task_interactions
                  WHERE task_interactions.task_id = agent_tasks.task_id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM task_batches
                  WHERE task_batches.parent_task_id = agent_tasks.task_id
              )
            """,
            (cutoff,),
        )
        return expired + max(int(cursor.rowcount or 0), 0)

    @staticmethod
    def _reconcile_pull_based_deliveries(
        connection: sqlite3.Connection,
    ) -> None:
        now = _utc_now()
        placeholders = ", ".join("?" for _ in PULL_BASED_CLIENT_TYPES)
        client_types = tuple(sorted(PULL_BASED_CLIENT_TYPES))
        connection.execute(
            f"""
            UPDATE task_subscriptions
            SET state = 'inactive', updated_at = ?
            WHERE state = 'active'
              AND endpoint_id IN (
                  SELECT endpoint_id FROM client_endpoints
                  WHERE LOWER(client_type) IN ({placeholders})
              )
            """,
            (now, *client_types),
        )
        connection.execute(
            f"""
            UPDATE notification_outbox
            SET state = 'acknowledged', updated_at = ?,
                acknowledged_at = COALESCE(acknowledged_at, ?)
            WHERE payload_type = 'task_event'
              AND state IN ('pending', 'delivering', 'failed')
              AND endpoint_id IN (
                  SELECT endpoint_id FROM client_endpoints
                  WHERE LOWER(client_type) IN ({placeholders})
              )
            """,
            (now, now, *client_types),
        )

    def ensure_endpoint(
        self,
        *,
        user_subject: str,
        token_id: str,
        agent_host: str,
        endpoint_key: str,
        client_type: str,
        external_subject: str,
        conversation_ref: str,
        account_id: str | None = None,
        label: str | None = None,
        capabilities: list[str] | None = None,
        route: dict[str, Any] | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> tuple[dict, bool]:
        values = {
            "user_subject": _required_text(user_subject, "user_subject", 256),
            "token_id": _required_text(token_id, "token_id", 256),
            "agent_host": _required_text(agent_host, "agent_host", 80),
            "endpoint_key": _required_text(endpoint_key, "endpoint_key", 768),
            "client_type": _required_text(client_type, "client_type", 80),
            "external_subject": _required_text(
                external_subject,
                "external_subject",
                768,
            ),
            "conversation_ref": _required_text(
                conversation_ref,
                "conversation_ref",
                1024,
            ),
        }
        normalized_account = _optional_text(account_id, "account_id", 512)
        normalized_label = _optional_text(label, "label", 120)
        capabilities_json = _canonical_json(
            sorted(
                {
                    _required_text(item, "capability", 120)
                    for item in (capabilities or [])
                }
            )
        )
        route_json = _canonical_json(_safe_object(route))
        now = _utc_now()

        with store_transaction(self, connection) as connection:
            existing = connection.execute(
                """
                SELECT * FROM client_endpoints
                WHERE agent_host = ? AND endpoint_key = ?
                """,
                (values["agent_host"], values["endpoint_key"]),
            ).fetchone()
            if existing is not None:
                if existing["user_subject"] != values["user_subject"]:
                    raise TaskIntegrityError(
                        "client endpoint is already bound to another user"
                    )
                endpoint_id = existing["endpoint_id"]
                if (existing["state"] != "active" or existing["account_id"] != normalized_account or
                        any(existing[k] != values[k] for k in (
                            "client_type", "external_subject", "conversation_ref", "token_id"))):
                    from .business_watch_authority import invalidate_destination
                    invalidate_destination(connection, user_subject, endpoint_id, rebind=True)
                existing_capabilities = set(
                    json.loads(existing["capabilities_json"])
                )
                merged_capabilities_json = _canonical_json(
                    sorted(
                        existing_capabilities
                        | set(json.loads(capabilities_json))
                    )
                )
                connection.execute(
                    """
                    UPDATE client_endpoints
                    SET token_id = ?, client_type = ?, external_subject = ?,
                        account_id = ?, conversation_ref = ?, label = ?,
                        capabilities_json = ?, route_json = ?, state = 'active',
                        updated_at = ?, last_seen_at = ?
                    WHERE endpoint_id = ?
                    """,
                    (
                        values["token_id"],
                        values["client_type"],
                        values["external_subject"],
                        normalized_account,
                        values["conversation_ref"],
                        normalized_label,
                        merged_capabilities_json,
                        route_json,
                        now,
                        now,
                        endpoint_id,
                    ),
                )
                row = self._select_endpoint(connection, endpoint_id)
                return _endpoint_from_row(row), True

            endpoint_id = str(uuid4())
            connection.execute(
                """
                INSERT INTO client_endpoints (
                    endpoint_id, user_subject, token_id, agent_host,
                    endpoint_key, client_type, external_subject, account_id,
                    conversation_ref, label, capabilities_json, route_json,
                    state, created_at, updated_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
                """,
                (
                    endpoint_id,
                    values["user_subject"],
                    values["token_id"],
                    values["agent_host"],
                    values["endpoint_key"],
                    values["client_type"],
                    values["external_subject"],
                    normalized_account,
                    values["conversation_ref"],
                    normalized_label,
                    capabilities_json,
                    route_json,
                    now,
                    now,
                    now,
                ),
            )
            row = self._select_endpoint(connection, endpoint_id)
        return _endpoint_from_row(row), False

    def touch_endpoint(
        self,
        *,
        endpoint_id: str,
        user_subject: str,
    ) -> dict:
        endpoint_id = _required_text(endpoint_id, "endpoint_id", 256)
        user_subject = _required_text(user_subject, "user_subject", 256)
        now = _utc_now()
        with self._connect() as connection:
            updated = connection.execute(
                """
                UPDATE client_endpoints
                SET updated_at = ?, last_seen_at = ?
                WHERE endpoint_id = ? AND user_subject = ?
                  AND state = 'active'
                """,
                (now, now, endpoint_id, user_subject),
            )
            if updated.rowcount != 1:
                raise TaskNotFound("client endpoint not found")
            row = self._select_endpoint(connection, endpoint_id)
        return _endpoint_from_row(row)

    def get_endpoint(
        self,
        endpoint_id: str,
        *,
        user_subject: str,
    ) -> dict:
        endpoint_id = _required_text(endpoint_id, "endpoint_id", 256)
        user_subject = _required_text(user_subject, "user_subject", 256)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM client_endpoints
                WHERE endpoint_id = ? AND user_subject = ? AND state = 'active'
                """,
                (endpoint_id, user_subject),
            ).fetchone()
        if row is None:
            raise TaskNotFound("client endpoint not found")
        return _endpoint_from_row(row)

    def ensure_task(
        self,
        *,
        user_subject: str,
        agent_host: str,
        host_task_key: str,
        origin_endpoint_id: str,
        active_conversation_ref: str,
        title: str,
        summary: dict[str, Any] | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> tuple[dict, bool]:
        user_subject = _required_text(user_subject, "user_subject", 256)
        agent_host = _required_text(agent_host, "agent_host", 80)
        host_task_key = _required_text(host_task_key, "host_task_key", 1024)
        active_conversation_ref = _required_text(
            active_conversation_ref,
            "active_conversation_ref",
            1024,
        )
        title = _required_text(title, "title", 240)
        summary_json = _canonical_json(_safe_object(summary))
        now = _utc_now()

        with store_transaction(self, connection) as connection:
            endpoint = self._select_endpoint(connection, origin_endpoint_id)
            if endpoint["user_subject"] != user_subject:
                raise TaskIntegrityError("task endpoint belongs to another user")
            if endpoint["agent_host"] != agent_host:
                raise TaskIntegrityError("task endpoint belongs to another agent host")
            existing = connection.execute(
                """
                SELECT * FROM agent_tasks
                WHERE user_subject = ? AND agent_host = ? AND host_task_key = ?
                """,
                (user_subject, agent_host, host_task_key),
            ).fetchone()
            if existing is not None:
                if existing["origin_endpoint_id"] != origin_endpoint_id:
                    raise TaskIntegrityError(
                        "host task key is already bound to another endpoint"
                    )
                connection.execute(
                    """
                    UPDATE agent_tasks
                    SET active_conversation_ref = ?, updated_at = ?
                    WHERE task_id = ?
                    """,
                    (
                        active_conversation_ref,
                        now,
                        existing["task_id"],
                    ),
                )
                row = self._select_task(connection, existing["task_id"])
                return _task_from_row(row), True

            task_id = str(uuid4())
            connection.execute(
                """
                INSERT INTO agent_tasks (
                    task_id, user_subject, agent_host, host_task_key,
                    origin_endpoint_id, title, status, summary_json,
                    active_conversation_ref, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, 1, ?, ?)
                """,
                (
                    task_id,
                    user_subject,
                    agent_host,
                    host_task_key,
                    origin_endpoint_id,
                    title,
                    summary_json,
                    active_conversation_ref,
                    now,
                    now,
                ),
            )
            if not _is_pull_based_endpoint(endpoint):
                connection.execute(
                    """
                    INSERT INTO task_subscriptions (
                        subscription_id, task_id, endpoint_id, user_subject,
                        event_filters_json, state, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (
                        str(uuid4()),
                        task_id,
                        origin_endpoint_id,
                        user_subject,
                        _canonical_json(["*"]),
                        now,
                        now,
                    ),
                )
            self._subscribe_companion_endpoints(
                connection,
                task_id=task_id,
                user_subject=user_subject,
                created_at=now,
            )
            self._append_event(
                connection,
                task_id=task_id,
                user_subject=user_subject,
                event_type="task.created",
                payload={"status": "active", "title": title},
                causation_ref=host_task_key,
                created_at=now,
            )
            row = self._select_task(connection, task_id)
        return _task_from_row(row), False

    def find_host_task(self, *, user_subject: str, agent_host: str, host_task_key: str) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM agent_tasks WHERE user_subject = ? AND agent_host = ? AND host_task_key = ?",
                (user_subject, agent_host, host_task_key),
            ).fetchone()
        return _task_from_row(row) if row is not None else None

    def get_task(self, task_id: str, *, user_subject: str) -> dict:
        with self._connect() as connection:
            row = self._select_task(connection, task_id)
        if row["user_subject"] != user_subject:
            raise TaskNotFound(f"task not found: {task_id}")
        return _task_from_row(row)

    def create_batch(
        self,
        *,
        parent_task_id: str,
        user_subject: str,
        system_id: str,
        capability_name: str,
        selection_summary: dict[str, Any],
        failure_policy: str,
        items: list[dict[str, Any]],
    ) -> tuple[dict, bool]:
        if not items:
            raise ValueError("batch items are required")
        if len(items) > 100:
            raise ValueError("batch item count exceeds 100")
        failure_policy = _required_text(failure_policy, "failure_policy", 80)
        if failure_policy != "stop_on_failure":
            raise ValueError("unsupported batch failure policy")
        user_subject = _required_text(user_subject, "user_subject", 256)
        system_id = _required_text(system_id, "system_id", 80)
        capability_name = _required_text(
            capability_name,
            "capability_name",
            200,
        )
        normalized_items = []
        seen_refs: set[str] = set()
        for ordinal, source in enumerate(items, start=1):
            resource_ref = _required_text(
                source.get("resource_ref"),
                "resource_ref",
                512,
            )
            resource_ref_hash = hashlib.sha256(
                resource_ref.encode("utf-8")
            ).hexdigest()
            if resource_ref_hash in seen_refs:
                raise ValueError("batch contains a duplicate target")
            seen_refs.add(resource_ref_hash)
            display_summary = _safe_object(source.get("display_summary"))
            source_fingerprint = str(source.get("source_fingerprint") or "").strip()
            if not source_fingerprint:
                source_fingerprint = hashlib.sha256(
                    _canonical_json(display_summary).encode("utf-8")
                ).hexdigest()
            normalized_items.append(
                {
                    "ordinal": ordinal,
                    "resource_ref": resource_ref,
                    "resource_ref_hash": resource_ref_hash,
                    "display_summary": display_summary,
                    "source_fingerprint": source_fingerprint[:256],
                }
            )
        snapshot_hash = hashlib.sha256(
            _canonical_json(
                [
                    {
                        "ordinal": item["ordinal"],
                        "resourceRefHash": item["resource_ref_hash"],
                        "sourceFingerprint": item["source_fingerprint"],
                    }
                    for item in normalized_items
                ]
            ).encode("utf-8")
        ).hexdigest()
        now = _utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = self._select_owned_task(
                connection,
                parent_task_id,
                user_subject,
            )
            existing = connection.execute(
                "SELECT * FROM task_batches WHERE parent_task_id = ?",
                (parent_task_id,),
            ).fetchone()
            if existing is not None:
                return self._batch_snapshot(
                    connection,
                    existing,
                    include_resource_refs=True,
                ), True
            active = connection.execute(
                """
                SELECT batch_id FROM task_batches
                WHERE user_subject = ? AND system_id = ? AND capability_name = ?
                  AND state IN ('running', 'waiting_user', 'paused')
                LIMIT 1
                """,
                (user_subject, system_id, capability_name),
            ).fetchone()
            if active is not None:
                raise TaskIntegrityError(
                    "an active batch already exists for this user and capability"
                )
            for item in normalized_items:
                overlap = connection.execute(
                    """SELECT 1 FROM task_batch_items AS item
                       JOIN task_batches AS batch ON batch.batch_id = item.batch_id
                       WHERE batch.user_subject = ? AND batch.system_id = ?
                         AND batch.state IN ('running', 'waiting_user', 'paused')
                         AND item.resource_ref_hash = ?
                         AND item.state NOT IN ('succeeded', 'skipped', 'canceled') LIMIT 1""",
                    (user_subject, system_id, item["resource_ref_hash"]),
                ).fetchone()
                if overlap is not None:
                    raise TaskIntegrityError("a selected target is already owned by another active batch")
            batch_id = str(uuid4())
            connection.execute(
                """
                INSERT INTO task_batches (
                    batch_id, parent_task_id, user_subject, system_id,
                    capability_name, selection_summary_json,
                    source_snapshot_hash, failure_policy, state,
                    current_ordinal, total_count, succeeded_count,
                    failed_count, skipped_count, version,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', 1, ?, 0, 0, 0, 1, ?, ?)
                """,
                (
                    batch_id,
                    parent_task_id,
                    user_subject,
                    system_id,
                    capability_name,
                    _canonical_json(_safe_object(selection_summary)),
                    snapshot_hash,
                    failure_policy,
                    len(normalized_items),
                    now,
                    now,
                ),
            )
            for item in normalized_items:
                connection.execute(
                    """
                    INSERT INTO task_batch_items (
                        item_id, batch_id, ordinal, resource_ref,
                        resource_ref_hash, display_summary_json,
                        source_fingerprint, state, result_summary_json,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', '{}', ?, ?)
                    """,
                    (
                        str(uuid4()),
                        batch_id,
                        item["ordinal"],
                        item["resource_ref"],
                        item["resource_ref_hash"],
                        _canonical_json(item["display_summary"]),
                        item["source_fingerprint"],
                        now,
                        now,
                    ),
                )
            batch = connection.execute(
                "SELECT * FROM task_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            self._sync_batch_task_summary(connection, task, batch, now=now)
            self._append_event(
                connection,
                task_id=parent_task_id,
                user_subject=user_subject,
                event_type="batch.created",
                payload={
                    "batchId": batch_id,
                    "systemId": system_id,
                    "capability": capability_name,
                    "totalCount": len(normalized_items),
                    "failurePolicy": failure_policy,
                },
                causation_ref=batch_id,
                created_at=now,
            )
            self._append_event(
                connection,
                task_id=parent_task_id,
                user_subject=user_subject,
                event_type="batch.candidates.frozen",
                payload={
                    "batchId": batch_id,
                    "totalCount": len(normalized_items),
                    "sourceSnapshotHash": snapshot_hash,
                },
                causation_ref=batch_id,
                created_at=now,
            )
            stored = connection.execute(
                "SELECT * FROM task_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            return self._batch_snapshot(
                connection,
                stored,
                include_resource_refs=True,
            ), False

    def get_batch_for_task(
        self,
        *,
        parent_task_id: str,
        user_subject: str,
        include_resource_refs: bool = False,
    ) -> dict | None:
        with self._connect() as connection:
            self._select_owned_task(connection, parent_task_id, user_subject)
            row = connection.execute(
                "SELECT * FROM task_batches WHERE parent_task_id = ?",
                (parent_task_id,),
            ).fetchone()
            if row is None:
                return None
            return self._batch_snapshot(
                connection,
                row,
                include_resource_refs=include_resource_refs,
            )

    def record_batch_item_activity(
        self,
        *,
        parent_task_id: str,
        user_subject: str,
        operation_id: str | None,
        interaction_id: str | None,
        connection: sqlite3.Connection | None = None,
    ) -> dict | None:
        now = _utc_now()
        with store_transaction(self, connection) as connection:
            task = self._select_owned_task(
                connection,
                parent_task_id,
                user_subject,
            )
            batch = connection.execute(
                "SELECT * FROM task_batches WHERE parent_task_id = ?",
                (parent_task_id,),
            ).fetchone()
            if batch is None or batch["state"] not in ACTIVE_BATCH_STATES:
                return None
            item = self._select_current_batch_item(connection, batch)
            if operation_id:
                previous_operation_item = connection.execute(
                    """
                    SELECT * FROM task_batch_items
                    WHERE batch_id = ? AND operation_id = ?
                    ORDER BY ordinal
                    LIMIT 1
                    """,
                    (batch["batch_id"], operation_id),
                ).fetchone()
                if (
                    previous_operation_item is not None
                    and int(previous_operation_item["ordinal"])
                    != int(item["ordinal"])
                ):
                    return self._batch_snapshot(
                        connection,
                        batch,
                        include_resource_refs=True,
                    )
            if (operation_id == item["operation_id"] and interaction_id == item["interaction_id"]
                    and item["state"] == ("waiting_user" if interaction_id else "preparing")):
                return self._batch_snapshot(connection, batch, include_resource_refs=True)
            previous_state = str(item["state"])
            item_state = "waiting_user" if interaction_id else "preparing"
            connection.execute(
                """
                UPDATE task_batch_items
                SET state = ?, operation_id = COALESCE(?, operation_id),
                    interaction_id = COALESCE(?, interaction_id),
                    updated_at = ?
                WHERE item_id = ?
                """,
                (
                    item_state,
                    operation_id,
                    interaction_id,
                    now,
                    item["item_id"],
                ),
            )
            batch_state = "waiting_user" if interaction_id else "running"
            connection.execute(
                """
                UPDATE task_batches
                SET state = ?, version = version + 1, updated_at = ?
                WHERE batch_id = ?
                """,
                (batch_state, now, batch["batch_id"]),
            )
            refreshed_batch = connection.execute(
                "SELECT * FROM task_batches WHERE batch_id = ?",
                (batch["batch_id"],),
            ).fetchone()
            self._sync_batch_task_summary(
                connection,
                task,
                refreshed_batch,
                now=now,
                task_status="waiting_user" if interaction_id else "running",
                current_operation_id=operation_id,
                current_interaction_id=interaction_id,
            )
            if previous_state == "queued":
                self._append_event(
                    connection,
                    task_id=parent_task_id,
                    user_subject=user_subject,
                    event_type="batch.item.started",
                    payload={
                        "batchId": batch["batch_id"],
                        "ordinal": int(batch["current_ordinal"]),
                        "totalCount": int(batch["total_count"]),
                    },
                    causation_ref=operation_id or interaction_id,
                    created_at=now,
                )
            stored = connection.execute(
                "SELECT * FROM task_batches WHERE batch_id = ?",
                (batch["batch_id"],),
            ).fetchone()
            return self._batch_snapshot(
                connection,
                stored,
                include_resource_refs=True,
            )

    def complete_current_batch_item(
        self,
        *,
        parent_task_id: str,
        user_subject: str,
        operation_id: str,
        expected_ordinal: int,
        result_summary: dict[str, Any] | None = None,
    ) -> dict:
        now = _utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = self._select_owned_task(
                connection,
                parent_task_id,
                user_subject,
            )
            batch = self._select_owned_batch_for_task(
                connection,
                parent_task_id,
                user_subject,
            )
            item = connection.execute(
                """
                SELECT * FROM task_batch_items
                WHERE batch_id = ? AND ordinal = ?
                """,
                (batch["batch_id"], int(expected_ordinal)),
            ).fetchone()
            if item is None:
                raise TaskIntegrityError("expected batch item is missing")
            if item["state"] == "succeeded":
                next_item = (
                    self._select_current_batch_item(connection, batch)
                    if batch["state"] in ACTIVE_BATCH_STATES
                    and int(batch["current_ordinal"]) > int(expected_ordinal)
                    else None
                )
                return {
                    "batch": self._batch_snapshot(
                        connection,
                        batch,
                        include_resource_refs=True,
                    ),
                    "nextItem": (
                        _batch_item_from_row(next_item, include_resource_ref=True)
                        if next_item is not None
                        else None
                    ),
                    "reused": True,
                }
            if batch["state"] not in ACTIVE_BATCH_STATES:
                raise TaskIntegrityError("batch is already terminal")
            if int(batch["current_ordinal"]) != int(expected_ordinal):
                raise TaskIntegrityError("batch item is no longer current")
            connection.execute(
                """
                UPDATE task_batch_items
                SET state = 'succeeded', operation_id = ?,
                    result_summary_json = ?, error_code = NULL,
                    updated_at = ?, finished_at = ?
                WHERE item_id = ?
                """,
                (
                    operation_id,
                    _canonical_json(_safe_object(result_summary)),
                    now,
                    now,
                    item["item_id"],
                ),
            )
            succeeded_count = int(batch["succeeded_count"]) + 1
            next_item = connection.execute(
                """
                SELECT * FROM task_batch_items
                WHERE batch_id = ? AND ordinal > ? AND state = 'queued'
                ORDER BY ordinal
                LIMIT 1
                """,
                (batch["batch_id"], batch["current_ordinal"]),
            ).fetchone()
            terminal = next_item is None
            next_ordinal = (
                int(next_item["ordinal"])
                if next_item is not None
                else int(batch["current_ordinal"])
            )
            batch_state = "succeeded" if terminal else "running"
            connection.execute(
                """
                UPDATE task_batches
                SET state = ?, current_ordinal = ?, succeeded_count = ?,
                    version = version + 1, updated_at = ?, finished_at = ?
                WHERE batch_id = ?
                """,
                (
                    batch_state,
                    next_ordinal,
                    succeeded_count,
                    now,
                    now if terminal else None,
                    batch["batch_id"],
                ),
            )
            if next_item is not None:
                connection.execute(
                    """
                    UPDATE task_batch_items
                    SET state = 'preparing', updated_at = ?
                    WHERE item_id = ?
                    """,
                    (now, next_item["item_id"]),
                )
            refreshed_batch = connection.execute(
                "SELECT * FROM task_batches WHERE batch_id = ?",
                (batch["batch_id"],),
            ).fetchone()
            self._sync_batch_task_summary(
                connection,
                task,
                refreshed_batch,
                now=now,
                task_status="succeeded" if terminal else "running",
                current_operation_id=operation_id,
                current_interaction_id=None if not terminal else task["current_interaction_id"],
            )
            self._append_event(
                connection,
                task_id=parent_task_id,
                user_subject=user_subject,
                event_type="batch.item.succeeded",
                payload={
                    "batchId": batch["batch_id"],
                    "ordinal": int(item["ordinal"]),
                    "totalCount": int(batch["total_count"]),
                    "succeededCount": succeeded_count,
                },
                causation_ref=operation_id,
                created_at=now,
            )
            if terminal:
                self._append_event(
                    connection,
                    task_id=parent_task_id,
                    user_subject=user_subject,
                    event_type="batch.completed",
                    payload={
                        "batchId": batch["batch_id"],
                        "status": "succeeded",
                        "totalCount": int(batch["total_count"]),
                        "succeededCount": succeeded_count,
                        "failedCount": int(batch["failed_count"]),
                        "skippedCount": int(batch["skipped_count"]),
                    },
                    causation_ref=operation_id,
                    created_at=now,
                )
                self._append_event(
                    connection,
                    task_id=parent_task_id,
                    user_subject=user_subject,
                    event_type="task.completed",
                    payload={
                        "status": "succeeded",
                        "reason": "batch_completed",
                    },
                    causation_ref=operation_id,
                    created_at=now,
                )
            stored = connection.execute(
                "SELECT * FROM task_batches WHERE batch_id = ?",
                (batch["batch_id"],),
            ).fetchone()
            next_stored = (
                connection.execute(
                    "SELECT * FROM task_batch_items WHERE item_id = ?",
                    (next_item["item_id"],),
                ).fetchone()
                if next_item is not None
                else None
            )
            return {
                "batch": self._batch_snapshot(
                    connection,
                    stored,
                    include_resource_refs=True,
                ),
                "nextItem": (
                    _batch_item_from_row(next_stored, include_resource_ref=True)
                    if next_stored is not None
                    else None
                ),
                "reused": False,
            }

    def fail_current_batch_item(
        self,
        *,
        parent_task_id: str,
        user_subject: str,
        operation_id: str | None,
        expected_ordinal: int,
        item_state: str,
        error_code: str,
        expected_interaction_id: str | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> dict:
        if item_state not in {
            "failed",
            "outcome_unknown",
            "canceled",
            "expired",
            "superseded",
        }:
            raise ValueError("unsupported terminal batch item state")
        now = _utc_now()
        with store_transaction(self, connection) as connection:
            task = self._select_owned_task(
                connection,
                parent_task_id,
                user_subject,
            )
            batch = self._select_owned_batch_for_task(
                connection,
                parent_task_id,
                user_subject,
            )
            if batch["state"] not in ACTIVE_BATCH_STATES:
                return self._batch_snapshot(
                    connection,
                    batch,
                    include_resource_refs=True,
                )
            item = connection.execute(
                """
                SELECT * FROM task_batch_items
                WHERE batch_id = ? AND ordinal = ?
                """,
                (batch["batch_id"], int(expected_ordinal)),
            ).fetchone()
            if item is None:
                raise TaskIntegrityError("expected batch item is missing")
            # The same ordinal can now have a fresh, explicitly restored card.
            if expected_interaction_id is not None and item["interaction_id"] != expected_interaction_id:
                return self._batch_snapshot(connection, batch, include_resource_refs=True)
            if int(batch["current_ordinal"]) != int(expected_ordinal):
                if item["state"] not in {"queued", "preparing", "waiting_user"}:
                    return self._batch_snapshot(
                        connection,
                        batch,
                        include_resource_refs=True,
                    )
                raise TaskIntegrityError("batch item is no longer current")
            connection.execute(
                """
                UPDATE task_batch_items
                SET state = ?, operation_id = COALESCE(?, operation_id),
                    error_code = ?, updated_at = ?, finished_at = ?
                WHERE item_id = ?
                """,
                (
                    item_state,
                    operation_id,
                    _required_text(error_code, "error_code", 120),
                    now,
                    now,
                    item["item_id"],
                ),
            )
            succeeded_count = int(batch["succeeded_count"])
            failed_count = int(batch["failed_count"]) + 1
            batch_state = batch_failure_status(item_state, succeeded_count)
            connection.execute(
                """
                UPDATE task_batches
                SET state = ?, failed_count = ?, version = version + 1,
                    updated_at = ?, finished_at = ?
                WHERE batch_id = ?
                """,
                (
                    batch_state,
                    failed_count,
                    now,
                    now,
                    batch["batch_id"],
                ),
            )
            refreshed_batch = connection.execute(
                "SELECT * FROM task_batches WHERE batch_id = ?",
                (batch["batch_id"],),
            ).fetchone()
            self._sync_batch_task_summary(
                connection,
                task,
                refreshed_batch,
                now=now,
                task_status=batch_state,
                current_operation_id=operation_id,
                current_interaction_id=task["current_interaction_id"],
            )
            event_suffix = (
                "outcome_unknown" if item_state == "outcome_unknown" else "failed"
            )
            self._append_event(
                connection,
                task_id=parent_task_id,
                user_subject=user_subject,
                event_type=f"batch.item.{event_suffix}",
                payload={
                    "batchId": batch["batch_id"],
                    "ordinal": int(item["ordinal"]),
                    "totalCount": int(batch["total_count"]),
                    "errorCode": error_code,
                },
                causation_ref=operation_id,
                created_at=now,
            )
            self._append_event(
                connection,
                task_id=parent_task_id,
                user_subject=user_subject,
                event_type="batch.completed",
                payload={
                    "batchId": batch["batch_id"],
                    "status": batch_state,
                    "totalCount": int(batch["total_count"]),
                    "succeededCount": succeeded_count,
                    "failedCount": failed_count,
                    "skippedCount": int(batch["skipped_count"]),
                    "errorCode": error_code,
                },
                causation_ref=operation_id,
                created_at=now,
            )
            stored = connection.execute(
                "SELECT * FROM task_batches WHERE batch_id = ?",
                (batch["batch_id"],),
            ).fetchone()
            return self._batch_snapshot(
                connection,
                stored,
                include_resource_refs=True,
            )

    def endpoint_for_key(
        self,
        *,
        user_subject: str,
        agent_host: str,
        endpoint_key: str,
    ) -> dict:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM client_endpoints
                WHERE user_subject = ? AND agent_host = ? AND endpoint_key = ?
                  AND state = 'active'
                """,
                (user_subject, agent_host, endpoint_key),
            ).fetchone()
        if row is None:
            raise TaskNotFound("client endpoint not found")
        return _endpoint_from_row(row)

    def link_operation(
        self,
        *,
        task_id: str,
        user_subject: str,
        operation: dict[str, Any],
        connection: sqlite3.Connection | None = None,
    ) -> dict:
        operation_id = _required_text(
            operation.get("operation_id"),
            "operation_id",
            256,
        )
        if operation.get("user_subject") != user_subject:
            raise TaskIntegrityError("operation belongs to another user")
        status = str(operation.get("status") or "")
        now = _utc_now()

        with store_transaction(self, connection) as connection:
            task = self._select_owned_task(connection, task_id, user_subject)
            batch = connection.execute(
                "SELECT * FROM task_batches WHERE parent_task_id = ?",
                (task_id,),
            ).fetchone()
            linked = connection.execute(
                "SELECT task_id FROM task_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if linked is not None and linked["task_id"] != task_id:
                raise TaskIntegrityError("operation is already linked to another task")
            # A delayed observation of the same prepare is not a fresh card.
            # Explicit restoration installs a new interaction under its own checks.
            if (linked and status == "requires_user_action" and task["status"] == "expired"
                    and operation_id == task["current_operation_id"] and connection.execute(
                        """SELECT 1 FROM task_interactions WHERE task_id=? AND user_subject=?
                           AND interaction_id=? AND last_state='expired'""",
                        (task_id, user_subject, task["current_interaction_id"]),
                    ).fetchone()):
                return _task_from_row(task)
            decision = operation_observation(
                task_status=task["status"], operation_status=status,
                batch_state=batch["state"] if batch is not None else None,
                newly_linked=linked is None,
            )
            task_status, event_type = decision.status, decision.event_type
            if (task["agent_host"] == "pi" and status == "succeeded" and operation.get("capability_name") in
                    {"oa.workflow.history.query", "oa.workflow.history.next"}):
                from dataclasses import replace
                if task["status"] in TERMINAL_TASK_STATUSES or linked is not None:
                    decision = replace(decision, update_task=False, emit_event=False)
                elif (operation.get("result") or {}).get("has_more") is True:
                    task_status, event_type = "running", "task.history.page_ready"
                    decision = replace(decision, update_task=True, emit_event=True)
            if status == "succeeded":
                # A scoped read is only one step of the frozen remaining-query
                # command. Its successful IO must not finish the task before
                # the account and original batch scope are attested atomically.
                from agentbridge.core.oa_batch_remaining import read_observation_state
                remaining_state = read_observation_state(connection, task, operation)
                if remaining_state is not None:
                    from dataclasses import replace
                    task_status, event_type = remaining_state, "task.batch_remaining.read_completed"
                    recorded = connection.execute("SELECT 1 FROM task_events WHERE task_id=? AND user_subject=? "
                        "AND event_type=? AND causation_ref=?", (task_id, user_subject, event_type, operation_id)).fetchone()
                    decision = replace(decision, update_task=task["status"] != task_status, emit_event=not recorded)
            if linked is None:
                connection.execute(
                    """
                    INSERT INTO task_operations (
                        task_id, operation_id, user_subject, linked_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (task_id, operation_id, user_subject, now),
                )
                self._append_event(
                    connection,
                    task_id=task_id,
                    user_subject=user_subject,
                    event_type="task.operation.linked",
                    payload={
                        "operationId": operation_id,
                        "capability": operation.get("capability_name"),
                        **(
                            {"capabilityEffect": operation["capability_effect"]}
                            if operation.get("capability_effect")
                            else {}
                        ),
                    },
                    causation_ref=operation_id,
                    created_at=now,
                )
            if decision.update_task:
                self._update_task_state(
                    connection,
                    task_id=task_id,
                    status=task_status,
                    current_operation_id=operation_id,
                    current_interaction_id=task["current_interaction_id"],
                    now=now,
                )
            if decision.emit_event:
                self._append_event(
                    connection,
                    task_id=task_id,
                    user_subject=user_subject,
                    event_type=event_type,
                    payload={
                        "operationId": operation_id,
                        "capability": operation.get("capability_name"),
                        **(
                            {"capabilityEffect": operation["capability_effect"]}
                            if operation.get("capability_effect")
                            else {}
                        ),
                        "status": status,
                        "errorCode": (operation.get("error") or {}).get("code"),
                    },
                    causation_ref=operation_id,
                    created_at=now,
                )
            row = self._select_task(connection, task_id)
        return _task_from_row(row)

    def link_plan_operation(
        self,
        *,
        task_id: str,
        user_subject: str,
        operation: dict[str, Any],
        plan_id: str,
        step_key: str,
    ) -> dict:
        """Link a child operation without treating it as the parent task terminal."""
        operation_id = _required_text(
            operation.get("operation_id"),
            "operation_id",
            256,
        )
        if operation.get("user_subject") != user_subject:
            raise TaskIntegrityError("operation belongs to another user")
        plan_id = _required_text(plan_id, "plan_id", 128)
        step_key = _required_text(step_key, "step_key", 80)
        now = _utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = self._select_owned_task(connection, task_id, user_subject)
            linked = connection.execute(
                "SELECT task_id FROM task_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if linked is not None and linked["task_id"] != task_id:
                raise TaskIntegrityError(
                    "operation is already linked to another task"
                )
            if linked is None:
                connection.execute(
                    """
                    INSERT INTO task_operations (
                        task_id, operation_id, user_subject, linked_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (task_id, operation_id, user_subject, now),
                )
                self._append_event(
                    connection,
                    task_id=task_id,
                    user_subject=user_subject,
                    event_type="task.operation.linked",
                    payload={
                        "operationId": operation_id,
                        "capability": operation.get("capability_name"),
                        "planId": plan_id,
                        "stepKey": step_key,
                    },
                    causation_ref=operation_id,
                    created_at=now,
                )
            task_status = plan_task_status(task["status"])
            if task_status is not None:
                self._update_task_state(
                    connection,
                    task_id=task_id,
                    status=task_status,
                    current_operation_id=operation_id,
                    current_interaction_id=task["current_interaction_id"],
                    now=now,
                )
            row = self._select_task(connection, task_id)
        return _task_from_row(row)

    def operation_ids_for_task(self, *, task_id: str, user_subject: str) -> list[str]:
        with self._connect() as connection:
            self._select_owned_task(connection, task_id, user_subject)
            return [row[0] for row in connection.execute(
                "SELECT operation_id FROM task_operations WHERE task_id = ? AND user_subject = ?",
                (task_id, user_subject),
            )]

    def operation_before_interaction(
        self, *, task_id: str, user_subject: str, interaction_id: str
    ) -> dict | None:
        """Find the operation preceding this task's card, not a shared login's birth."""
        with self._connect() as connection:
            self._select_owned_task(connection, task_id, user_subject)
            row = connection.execute(
                """
                SELECT operation.* FROM task_operations AS link
                JOIN operations AS operation ON operation.operation_id = link.operation_id
                JOIN task_interactions AS card ON card.task_id = link.task_id
                JOIN interactions AS interaction ON interaction.interaction_id = card.interaction_id
                WHERE link.task_id = ? AND link.user_subject = ?
                  AND operation.user_subject = ? AND card.user_subject = ?
                  AND interaction.user_subject = ? AND card.interaction_id = ?
                  AND link.linked_at <= CASE
                      WHEN interaction.interaction_type = 'credential' THEN card.linked_at
                      ELSE interaction.created_at END
                ORDER BY link.linked_at DESC, operation.created_at DESC LIMIT 1
                """,
                (task_id, user_subject, user_subject, user_subject, user_subject, interaction_id),
            ).fetchone()
        if row is None:
            return None
        return {"operation_id": row["operation_id"]}

    def task_has_succeeded_capability(
        self,
        *,
        task_id: str,
        user_subject: str,
        capability_names: set[str],
    ) -> bool:
        if not capability_names:
            return False
        placeholders = ",".join("?" for _ in capability_names)
        with self._connect() as connection:
            self._select_owned_task(connection, task_id, user_subject)
            row = connection.execute(
                f"""
                SELECT 1
                FROM task_operations AS link
                JOIN operations AS operation
                  ON operation.operation_id = link.operation_id
                WHERE link.task_id = ? AND link.user_subject = ?
                  AND operation.status = 'succeeded'
                  AND operation.capability_name IN ({placeholders})
                LIMIT 1
                """,
                (task_id, user_subject, *sorted(capability_names)),
            ).fetchone()
        return row is not None

    def record_plan_event(
        self,
        *,
        task_id: str,
        user_subject: str,
        event_type: str,
        payload: dict[str, Any],
        causation_ref: str | None = None,
    ) -> dict:
        if not str(event_type or "").startswith("plan."):
            raise ValueError("plan event type must start with plan.")
        if not isinstance(payload, dict):
            raise TypeError("plan event payload must be an object")
        now = _utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = self._select_owned_task(connection, task_id, user_subject)
            self._append_event(
                connection,
                task_id=task_id,
                user_subject=user_subject,
                event_type=event_type,
                payload=payload,
                causation_ref=causation_ref,
                created_at=now,
            )
            status = plan_task_status(task["status"], event_type)
            if status is not None:
                self._update_task_state(
                    connection,
                    task_id=task_id,
                    status=status,
                    current_operation_id=task["current_operation_id"],
                    current_interaction_id=task["current_interaction_id"],
                    now=now,
                )
            row = self._select_task(connection, task_id)
        return _task_from_row(row)

    def record_analysis_phase(self, *, task_id: str, user_subject: str, phase: str, request_id: str) -> None:
        if phase not in {"identity", "visibility", "query", "verify", "deliver"}:
            raise ValueError("unknown analysis phase")
        with self._connect() as connection:
            task = self._select_owned_task(connection, task_id, user_subject)
            if task["status"] not in ACTIVE_TASK_STATUSES:
                raise TaskIntegrityError("analysis task is no longer active")
            self._append_event(connection, task_id=task_id, user_subject=user_subject,
                event_type="task.analysis.progress", payload={"phase": phase},
                causation_ref=request_id + ":" + phase, created_at=_utc_now())

    def link_interaction(
        self,
        *,
        task_id: str,
        user_subject: str,
        interaction_record: dict[str, Any],
        interaction: dict[str, Any],
        connection: sqlite3.Connection | None = None,
    ) -> dict:
        interaction_id = _required_text(
            interaction_record.get("interaction_id"),
            "interaction_id",
            256,
        )
        if interaction_record.get("user_subject") != user_subject:
            raise TaskIntegrityError("interaction belongs to another user")
        scoped_task = (interaction_record.get("resume_spec") or {}).get("taskId")
        if scoped_task and scoped_task != task_id:
            raise TaskIntegrityError("interaction belongs to another task")
        state = str(interaction.get("state") or "")
        now = _utc_now()

        with store_transaction(self, connection) as connection:
            task = self._select_owned_task(connection, task_id, user_subject)
            linked = connection.execute(
                "SELECT * FROM task_interactions WHERE interaction_id = ?",
                (interaction_id,),
            ).fetchone()
            if linked is not None and linked["task_id"] != task_id:
                raise TaskIntegrityError("interaction is already linked to another task")
            # An immutable card cannot become pending again after expiry. A
            # stale poll must not erase the terminal fact used by the ledger.
            if linked and linked["last_state"] == "expired" and state in {"pending", "processing"}:
                return _task_from_row(task)
            decision = interaction_observation(
                task=task, interaction_id=interaction_id, state=state,
                interaction_type=str(interaction.get("type") or ""),
                newly_linked=linked is None,
                previous_state=linked["last_state"] if linked is not None else None,
                credential_prerequisite=(interaction_record.get("resume_spec") or {}).get("continueAfterLogin") is True,
            )
            task_status, event_type = decision.status, decision.event_type
            if linked is None:
                connection.execute(
                    """
                    INSERT INTO task_interactions (
                        task_id, interaction_id, user_subject, linked_at,
                        last_state, last_observed_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task_id,
                        interaction_id,
                        user_subject,
                        now,
                        state,
                        now,
                    ),
                )
            elif decision.observation_changed:
                connection.execute(
                    """
                    UPDATE task_interactions
                    SET last_state = ?, last_observed_at = ?
                    WHERE interaction_id = ?
                    """,
                    (state, now, interaction_id),
                )
            if decision.update_task:
                self._update_task_state(
                    connection,
                    task_id=task_id,
                    status=task_status,
                    current_operation_id=task["current_operation_id"],
                    current_interaction_id=interaction_id,
                    now=now,
                )
            # A later observation of a previously delivered card can close it
            # even after another interaction or the task has become current.
            # This immutable companion fact must not reopen the task or create
            # new legacy notifications for endpoints that never saw the card.
            from . import telegram_interaction_closures as closures
            companion_close = (not decision.emit_event and decision.observation_changed
                and state in closures.STATES and bool(closures.original(connection,
                    subject=user_subject, task=task_id, interaction=interaction_id)))
            if decision.emit_event or companion_close:
                if event_type == "task.interaction.waiting":
                    self._subscribe_companion_endpoints(
                        connection,
                        task_id=task_id,
                        user_subject=user_subject,
                        created_at=now,
                    )
                self._append_event(
                    connection,
                    task_id=task_id,
                    user_subject=user_subject,
                    event_type=event_type,
                    payload={
                        "interactionId": interaction_id,
                        "interactionType": interaction.get("type"),
                        "state": state,
                    },
                    causation_ref=interaction_id,
                    created_at=now,
                    companion_closure_only=companion_close,
                )
            row = self._select_task(connection, task_id)
        return _task_from_row(row)

    def link_artifact(
        self,
        *,
        task_id: str,
        user_subject: str,
        artifact: dict[str, Any],
    ) -> tuple[dict, bool]:
        artifact_type = _required_text(
            artifact.get("artifact_type") or "file",
            "artifact_type",
            80,
        )
        source_ref = _required_text(
            artifact.get("source_ref"),
            "source_ref",
            256,
        )
        filename = _required_text(artifact.get("filename"), "filename", 240)
        content_type = _required_text(
            artifact.get("content_type"),
            "content_type",
            120,
        )
        byte_size = int(artifact.get("byte_size") or 0)
        if byte_size <= 0 or byte_size > 32 * 1024 * 1024:
            raise ValueError("artifact byte_size is invalid")
        if artifact_type == "database_csv":
            report_id = source_ref.split(":", 1)[0]
            download_url = artifact.get("download_url")
            if not isinstance(download_url,str) or not re.fullmatch(r"/api/database/reports/[a-z][a-z0-9_-]{0,63}/"+re.escape(report_id)+r"/download",download_url) or not re.fullmatch(r'[0-9a-f]{32}',report_id):
                raise ValueError('database CSV download reference is invalid')
        elif artifact_type == "taihua_personal_csv":
            raise ValueError("legacy database CSV delivery is retired")
        else:
            download_url = _artifact_download_url(artifact.get("download_url"))
        expires_at = _required_future_time(
            artifact.get("expires_at"),
            "expires_at",
        )
        now = _utc_now()

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._select_owned_task(connection, task_id, user_subject)
            existing = connection.execute(
                "SELECT * FROM task_artifacts WHERE source_ref = ?",
                (source_ref,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["task_id"] != task_id
                    or existing["user_subject"] != user_subject
                ):
                    raise TaskIntegrityError(
                        "artifact is already linked to another task or user"
                    )
                return _artifact_from_row(existing), True

            self._subscribe_companion_endpoints(
                connection,
                task_id=task_id,
                user_subject=user_subject,
                created_at=now,
            )
            artifact_id = str(uuid4())
            connection.execute(
                """
                INSERT INTO task_artifacts (
                    artifact_id, task_id, user_subject, artifact_type,
                    source_ref, filename, content_type, byte_size,
                    download_url, state, created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?, ?)
                """,
                (
                    artifact_id,
                    task_id,
                    user_subject,
                    artifact_type,
                    source_ref,
                    filename,
                    content_type,
                    byte_size,
                    download_url,
                    now,
                    now,
                    expires_at,
                ),
            )
            self._append_event(
                connection,
                task_id=task_id,
                user_subject=user_subject,
                event_type="task.artifact.ready",
                payload={
                    "artifactId": artifact_id,
                    "artifactType": artifact_type,
                    "filename": filename,
                    "contentType": content_type,
                    "size": byte_size,
                    "downloadUrl": download_url,
                    "expiresAt": expires_at,
                },
                causation_ref=source_ref,
                created_at=now,
            )
            row = connection.execute(
                "SELECT * FROM task_artifacts WHERE artifact_id = ?",
                (artifact_id,),
            ).fetchone()
        return _artifact_from_row(row), False

    def record_artifact_delivery(
        self,
        *,
        task_id: str,
        user_subject: str,
        agent_host: str,
        delivery_ref: str,
        channel: str,
        files: list[dict[str, Any]],
        receipt_context: dict | None = None,
    ) -> tuple[dict, dict, bool]:
        agent_host = _required_text(agent_host, "agent_host", 80)
        delivery_ref = _required_text(delivery_ref, "delivery_ref", 512)
        channel = _required_text(channel, "channel", 80)
        if not isinstance(files, list) or not 1 <= len(files) <= 20:
            raise ValueError("files must contain between 1 and 20 items")
        normalized: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in files:
            if not isinstance(item, dict):
                raise TypeError("artifact delivery item must be an object")
            artifact_id = _required_text(
                item.get("artifact_id"),
                "artifact_id",
                128,
            )
            if artifact_id in seen:
                raise ValueError("artifact delivery contains duplicate IDs")
            seen.add(artifact_id)
            state = _required_text(item.get("state"), "state", 40)
            if state not in ARTIFACT_DELIVERY_STATES:
                raise ValueError("artifact delivery state is invalid")
            attempt_count = int(item.get("attempt_count") or 0)
            if attempt_count < 0 or attempt_count > 3:
                raise ValueError("artifact delivery attempt_count is invalid")
            error_code = item.get("error_code")
            normalized.append(
                {
                    "artifactId": artifact_id,
                    "state": state,
                    "attemptCount": attempt_count,
                    "errorCode": (
                        _required_text(error_code, "error_code", 80)
                        if error_code
                        else None
                    ),
                }
            )
        now = _utc_now()
        event_type = "task.artifact.delivery"

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = self._select_owned_task(connection, task_id, user_subject)
            if task["agent_host"] != agent_host:
                raise TaskIntegrityError(
                    "artifact delivery belongs to another agent host"
                )
            existing = connection.execute(
                """
                SELECT * FROM task_events
                WHERE task_id = ? AND user_subject = ?
                  AND event_type = ? AND causation_ref = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (task_id, user_subject, event_type, delivery_ref),
            ).fetchone()
            if existing is not None:
                return (
                    _task_from_row(task),
                    _event_from_row(existing),
                    True,
                )

            from . import artifact_report_receipts
            proof = artifact_report_receipts.capture(
                connection, task=task, subject=user_subject, host=agent_host, channel=channel,
                delivery_ref=delivery_ref, files=files, context=receipt_context,
            )

            placeholders = ",".join("?" for _ in normalized)
            artifacts = connection.execute(
                f"""
                SELECT * FROM task_artifacts
                WHERE artifact_id IN ({placeholders})
                """,
                [item["artifactId"] for item in normalized],
            ).fetchall()
            artifacts_by_id = {row["artifact_id"]: row for row in artifacts}
            if len(artifacts_by_id) != len(normalized):
                raise TaskNotFound("artifact delivery contains an unknown artifact")
            for item in normalized:
                artifact = artifacts_by_id[item["artifactId"]]
                if (
                    artifact["task_id"] != task_id
                    or artifact["user_subject"] != user_subject
                ):
                    raise TaskNotFound("artifact delivery contains an unknown artifact")
                item["filename"] = artifact["filename"]

            summary = json.loads(task["summary_json"])
            by_channel = summary.get("artifactDeliveryByChannel")
            if not isinstance(by_channel, dict):
                by_channel = {}
            previous = by_channel.get(channel)
            previous_files = (
                previous.get("files") if isinstance(previous, dict) else []
            )
            merged_files = {
                item.get("artifactId"): item
                for item in previous_files
                if isinstance(item, dict) and item.get("artifactId")
            }
            for item in normalized:
                merged_files[item["artifactId"]] = item
            outcomes = list(merged_files.values())
            attachment_count = sum(
                item["state"] == "attachment_sent" for item in outcomes
            )
            fallback_count = sum(
                item["state"] == "fallback_link_sent" for item in outcomes
            )
            failed_count = sum(item["state"] == "failed" for item in outcomes)
            delivered_count = attachment_count + fallback_count
            delivery_state = (
                "delivered"
                if failed_count == 0
                else "partial"
                if delivered_count
                else "failed"
            )
            message_parts = [
                f"{len(outcomes)} 份文件已准备",
                f"{attachment_count} 份已作为附件发送",
            ]
            if fallback_count:
                message_parts.append(f"{fallback_count} 份已改发下载链接")
            if failed_count:
                message_parts.append(f"{failed_count} 份未能送达")
            report = {
                "deliveryRef": delivery_ref,
                "channel": channel,
                "state": delivery_state,
                "completionMeaning": "endpoint_delivery_reported",
                "preparedCount": len(outcomes),
                "attachmentSentCount": attachment_count,
                "fallbackLinkSentCount": fallback_count,
                "failedCount": failed_count,
                "files": outcomes,
                "userMessage": "，".join(message_parts) + "。",
                "reportedAt": now,
            }
            report = _artifact_delivery_outcome(report)
            by_channel = {key: _artifact_delivery_outcome(value) for key, value in by_channel.items()}
            by_channel[channel] = report
            summary["artifactDeliveryByChannel"] = by_channel
            summary["artifactDelivery"] = report
            summary["artifactDeliveryAggregate"] = _artifact_delivery_aggregate(
                by_channel
            )
            connection.execute(
                """
                UPDATE agent_tasks
                SET summary_json = ?, version = version + 1, updated_at = ?
                WHERE task_id = ?
                """,
                (_canonical_json(summary), now, task_id),
            )
            event_id = self._append_event(
                connection,
                task_id=task_id,
                user_subject=user_subject,
                event_type=event_type,
                payload=report,
                causation_ref=delivery_ref,
                created_at=now,
            )
            artifact_report_receipts.persist(connection, task_id=task_id, event_id=event_id, proof=proof)
            row = self._select_task(connection, task_id)
            event = connection.execute(
                "SELECT * FROM task_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
        return _task_from_row(row), _event_from_row(event), False

    def database_report_artifacts(self, user_subject, source_id, report_id):
        """Resolve saved report links to their owning tasks, including expired entries."""
        path = f"/api/database/reports/{source_id}/{report_id}/download"
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT artifact_id, task_id, download_url, source_ref FROM task_artifacts
                   WHERE user_subject=? AND artifact_type='database_csv'
                   AND (download_url=? OR source_ref LIKE ?)""",
                (user_subject, path, report_id + ':%'),
            ).fetchall()
        if any(row['download_url'] != path or row['source_ref'] != f"{report_id}:{row['task_id']}" for row in rows):
            raise PermissionError("database report artifact reference is inconsistent")
        return {row['artifact_id']: row['task_id'] for row in rows}

    def get_artifact(
        self,
        *,
        task_id: str,
        artifact_id: str,
        user_subject: str,
        include_source_ref: bool = False,
    ) -> dict:
        now = _utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._select_owned_task(connection, task_id, user_subject)
            connection.execute(
                """
                UPDATE task_artifacts
                SET state = 'expired', updated_at = ?
                WHERE artifact_id = ? AND task_id = ? AND user_subject = ?
                  AND state = 'ready' AND expires_at <= ?
                """,
                (now, artifact_id, task_id, user_subject, now),
            )
            row = connection.execute(
                """
                SELECT * FROM task_artifacts
                WHERE artifact_id = ? AND task_id = ? AND user_subject = ?
                """,
                (artifact_id, task_id, user_subject),
            ).fetchone()
        if row is None:
            raise TaskNotFound(f"artifact not found: {artifact_id}")
        return _artifact_from_row(
            row,
            include_source_ref=include_source_ref,
        )

    def refresh_artifact(
        self,
        *,
        task_id: str,
        artifact_id: str,
        user_subject: str,
        expected_source_ref: str,
        artifact: dict[str, Any],
    ) -> dict:
        source_ref = _required_text(
            artifact.get("source_ref"),
            "source_ref",
            256,
        )
        filename = _required_text(artifact.get("filename"), "filename", 240)
        content_type = _required_text(
            artifact.get("content_type"),
            "content_type",
            120,
        )
        byte_size = int(artifact.get("byte_size") or 0)
        if byte_size <= 0 or byte_size > 32 * 1024 * 1024:
            raise ValueError("artifact byte_size is invalid")
        download_url = _artifact_download_url(artifact.get("download_url"))
        expires_at = _required_future_time(
            artifact.get("expires_at"),
            "expires_at",
        )
        expected_source_ref = _required_text(
            expected_source_ref,
            "expected_source_ref",
            256,
        )
        now = _utc_now()

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._select_owned_task(connection, task_id, user_subject)
            row = connection.execute(
                """
                SELECT * FROM task_artifacts
                WHERE artifact_id = ? AND task_id = ? AND user_subject = ?
                """,
                (artifact_id, task_id, user_subject),
            ).fetchone()
            if row is None:
                raise TaskNotFound(f"artifact not found: {artifact_id}")
            if row["source_ref"] != expected_source_ref:
                raise TaskIntegrityError(
                    "artifact source changed while the download was being refreshed"
                )
            if row["artifact_type"] not in REFRESHABLE_ARTIFACT_TYPES:
                raise TaskIntegrityError("artifact type cannot be refreshed")
            if row["state"] != "expired":
                raise TaskIntegrityError("only an expired artifact can be refreshed")
            conflict = connection.execute(
                """
                SELECT artifact_id FROM task_artifacts
                WHERE source_ref = ? AND artifact_id <> ?
                """,
                (source_ref, artifact_id),
            ).fetchone()
            if conflict is not None:
                raise TaskIntegrityError(
                    "replacement download is already linked to another artifact"
                )
            connection.execute(
                """
                UPDATE task_artifacts
                SET source_ref = ?, filename = ?, content_type = ?,
                    byte_size = ?, download_url = ?, state = 'ready',
                    updated_at = ?, expires_at = ?
                WHERE artifact_id = ?
                """,
                (
                    source_ref,
                    filename,
                    content_type,
                    byte_size,
                    download_url,
                    now,
                    expires_at,
                    artifact_id,
                ),
            )
            connection.execute(
                """
                UPDATE agent_tasks
                SET version = version + 1, updated_at = ?
                WHERE task_id = ?
                """,
                (now, task_id),
            )
            self._append_event(
                connection,
                task_id=task_id,
                user_subject=user_subject,
                event_type="task.artifact.refreshed",
                payload={
                    "artifactId": artifact_id,
                    "artifactType": row["artifact_type"],
                    "filename": filename,
                    "contentType": content_type,
                    "size": byte_size,
                    "downloadUrl": download_url,
                    "expiresAt": expires_at,
                },
                causation_ref=source_ref,
                created_at=now,
            )
            refreshed = connection.execute(
                "SELECT * FROM task_artifacts WHERE artifact_id = ?",
                (artifact_id,),
            ).fetchone()
        return _artifact_from_row(refreshed, include_source_ref=True)

    def finish_nanobot_read(self, *, user_subject, task_id, context, outcome):
        """Close an untouched read task under the original run's still-active lease."""
        with store_transaction(self) as db:
            task = self._select_owned_task(db, task_id, user_subject)
            run_id = context.get("hostRunId")
            lease = db.execute("SELECT * FROM agent_task_coordinator_leases WHERE task_id=? AND user_subject=?",
                               (task_id, user_subject)).fetchone()
            origin = endpoint_instances(db, user_subject).get(task["origin_endpoint_id"])
            if (not lease or not run_id or task["host_task_key"] != run_id
                    or task["agent_host"] not in PRIVATE_BOT_HOSTS or lease["agent_host"] != task["agent_host"]
                    or origin != (task["agent_host"], context.get("hostInstanceId"))
                    or lease["host_instance_id"] != context.get("hostInstanceId")
                    or task["origin_endpoint_id"] != context.get("endpointId")
                    or str(lease["version"]) != context.get("coordinatorLeaseVersion")
                    or lease["state"] != "active" or lease["expires_at"] <= _utc_now()):
                raise TaskIntegrityError("Original read run or lease no longer active")
            if (task["status"] != "active" or task["current_operation_id"] or task["current_interaction_id"]
                    or json.loads(task["summary_json"]) or not db.execute(
                        "SELECT 1 FROM client_endpoints WHERE endpoint_id=? AND conversation_ref=?",
                        (task["origin_endpoint_id"], task["active_conversation_ref"])).fetchone()):
                return _task_from_row(task)
            linked = db.execute("""SELECT EXISTS(SELECT 1 FROM task_operations WHERE task_id=:id)
                OR EXISTS(SELECT 1 FROM task_interactions WHERE task_id=:id)
                OR EXISTS(SELECT 1 FROM task_plans WHERE parent_task_id=:id)
                OR EXISTS(SELECT 1 FROM task_batches WHERE parent_task_id=:id)
                OR EXISTS(SELECT 1 FROM business_drafts WHERE task_id=:id)
                OR EXISTS(SELECT 1 FROM task_events WHERE task_id=:id AND event_type NOT IN ('task.created','task.artifact.ready'))""",
                                {"id":task_id}).fetchone()[0]
            if linked:
                return _task_from_row(task)
            skill = db.execute("""SELECT b.user_subject,b.revoked,b.profile,v.payload_json FROM skill_task_bindings s
                LEFT JOIN skill_bindings b USING(binding_id) LEFT JOIN skill_versions v
                ON v.skill_id=b.skill_id AND v.version=b.version WHERE s.task_id=?""", (task_id,)).fetchone()
            if skill:
                if skill["user_subject"] != user_subject or skill["revoked"] or not skill["payload_json"]:
                    return _task_from_row(task)
                from agentbridge.core.skill_execution import effective_skill_execution
                snapshot = {"snapshot":json.loads(skill["payload_json"]), "profile":skill["profile"]}
                if effective_skill_execution(snapshot)["effects"] != ["read"]:
                    return _task_from_row(task)
            if outcome == "failed":
                return self.fail_task(task_id=task_id, user_subject=user_subject, error_code="DATABASE_CAPABILITY_DENIED",
                    message="中央已确认该账号没有本次查询权限。", causation_ref=run_id, connection=db)
            if outcome != "succeeded":
                raise ValueError("Unknown read receipt outcome")
            return self.complete_task(task_id=task_id, user_subject=user_subject, reason="confirmed_read_receipt",
                                      causation_ref=run_id, connection=db)

    def complete_task(
        self,
        *,
        task_id: str,
        user_subject: str,
        reason: str,
        causation_ref: str | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> dict:
        completion_reason = _required_text(reason, "reason", 120)
        now = _utc_now()
        with store_transaction(self, connection) as connection:
            task = self._select_owned_task(connection, task_id, user_subject)
            transition = terminal_transition(task["status"], "succeeded")
            if transition == "reuse":
                return _task_from_row(task)
            if transition == "reject":
                raise TaskIntegrityError(
                    f"terminal task cannot be completed: {task['status']}"
                )
            self._subscribe_companion_endpoints(
                connection,
                task_id=task_id,
                user_subject=user_subject,
                created_at=now,
            )
            self._update_task_state(
                connection,
                task_id=task_id,
                status="succeeded",
                current_operation_id=task["current_operation_id"],
                current_interaction_id=task["current_interaction_id"],
                now=now,
            )
            self._append_event(
                connection,
                task_id=task_id,
                user_subject=user_subject,
                event_type="task.completed",
                payload={"status": "succeeded", "reason": completion_reason},
                causation_ref=causation_ref,
                created_at=now,
            )
            row = self._select_task(connection, task_id)
        return _task_from_row(row)

    def fail_task(
        self,
        *,
        task_id: str,
        user_subject: str,
        error_code: str,
        message: str,
        causation_ref: str | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> dict:
        code = _required_text(error_code, "error_code", 120)
        failure_message = _required_text(message, "message", 500)
        now = _utc_now()
        with store_transaction(self, connection) as connection:
            task = self._select_owned_task(connection, task_id, user_subject)
            transition = terminal_transition(task["status"], "failed")
            if transition == "reuse":
                return _task_from_row(task)
            if transition == "reject":
                raise TaskIntegrityError(
                    f"terminal task cannot be failed: {task['status']}"
                )
            summary = json.loads(task["summary_json"])
            summary["failure"] = {
                "code": code,
                "message": failure_message,
            }
            connection.execute(
                "UPDATE agent_tasks SET summary_json = ? WHERE task_id = ?",
                (_canonical_json(summary), task_id),
            )
            self._subscribe_companion_endpoints(
                connection,
                task_id=task_id,
                user_subject=user_subject,
                created_at=now,
            )
            self._update_task_state(
                connection,
                task_id=task_id,
                status="failed",
                current_operation_id=task["current_operation_id"],
                current_interaction_id=task["current_interaction_id"],
                now=now,
            )
            self._append_event(
                connection,
                task_id=task_id,
                user_subject=user_subject,
                event_type="task.failed",
                payload={"status": "failed", "errorCode": code},
                causation_ref=causation_ref,
                created_at=now,
            )
            row = self._select_task(connection, task_id)
        return _task_from_row(row)

    def mark_task_outcome_unknown(
        self,
        *,
        task_id: str,
        user_subject: str,
        error_code: str,
        causation_ref: str | None = None,
    ) -> dict:
        code = _required_text(error_code, "error_code", 120)
        now = _utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = self._select_owned_task(connection, task_id, user_subject)
            transition = terminal_transition(task["status"], "outcome_unknown")
            if transition == "reuse":
                return _task_from_row(task)
            if transition == "reject":
                raise TaskIntegrityError(
                    f"terminal task cannot become outcome_unknown: {task['status']}"
                )
            self._subscribe_companion_endpoints(
                connection,
                task_id=task_id,
                user_subject=user_subject,
                created_at=now,
            )
            self._update_task_state(
                connection,
                task_id=task_id,
                status="outcome_unknown",
                current_operation_id=task["current_operation_id"],
                current_interaction_id=task["current_interaction_id"],
                now=now,
            )
            self._append_event(
                connection,
                task_id=task_id,
                user_subject=user_subject,
                event_type="task.operation.outcome_unknown",
                payload={"status": "outcome_unknown", "errorCode": code},
                causation_ref=causation_ref,
                created_at=now,
            )
            row = self._select_task(connection, task_id)
        return _task_from_row(row)

    def cancel_task(
        self,
        *,
        task_id: str,
        user_subject: str,
        reason: str,
        causation_ref: str | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> dict:
        normalized_reason = _required_text(reason, "reason", 120)
        now = _utc_now()
        own_connection = connection is None
        with (self._connect() if own_connection else nullcontext(connection)) as connection:
            if own_connection:
                connection.execute("BEGIN IMMEDIATE")
            task = self._select_owned_task(connection, task_id, user_subject)
            transition = terminal_transition(task["status"], "canceled")
            if transition == "reuse":
                return _task_from_row(task)
            if transition == "reject":
                raise TaskIntegrityError(
                    f"terminal task cannot be canceled: {task['status']}"
                )
            self._subscribe_companion_endpoints(
                connection,
                task_id=task_id,
                user_subject=user_subject,
                created_at=now,
            )
            self._update_task_state(
                connection,
                task_id=task_id,
                status="canceled",
                current_operation_id=task["current_operation_id"],
                current_interaction_id=task["current_interaction_id"],
                now=now,
            )
            batch = connection.execute("SELECT * FROM task_batches WHERE parent_task_id=? AND user_subject=?",
                                       (task_id, user_subject)).fetchone()
            if batch is not None and batch["state"] in ACTIVE_BATCH_STATES:
                connection.execute(
                    "UPDATE task_batch_items SET state='canceled', updated_at=?, finished_at=? "
                    "WHERE batch_id=? AND state IN ('queued','preparing','waiting_user')",
                    (now, now, batch["batch_id"]),
                )
                connection.execute(
                    "UPDATE task_batches SET state='canceled', version=version+1, updated_at=?, finished_at=? WHERE batch_id=?",
                    (now, now, batch["batch_id"]),
                )
                batch = self._select_owned_batch_for_task(connection, task_id, user_subject)
                self._sync_batch_task_summary(connection, task, batch, now=now, task_status="canceled",
                    current_operation_id=task["current_operation_id"], current_interaction_id=task["current_interaction_id"])
            self._append_event(
                connection,
                task_id=task_id,
                user_subject=user_subject,
                event_type="task.canceled",
                payload={"status": "canceled", "reason": normalized_reason},
                causation_ref=causation_ref,
                created_at=now,
            )
            row = self._select_task(connection, task_id)
        return _task_from_row(row)

    def list_artifacts(
        self,
        *,
        task_id: str,
        user_subject: str,
        limit: int = 100,
    ) -> list[dict]:
        limit = min(max(int(limit), 1), 500)
        now = _utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._select_owned_task(connection, task_id, user_subject)
            connection.execute(
                """
                UPDATE task_artifacts
                SET state = 'expired', updated_at = ?
                WHERE task_id = ? AND user_subject = ?
                  AND state = 'ready' AND expires_at <= ?
                """,
                (now, task_id, user_subject, now),
            )
            rows = connection.execute(
                """
                SELECT * FROM task_artifacts
                WHERE task_id = ? AND user_subject = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (task_id, user_subject, limit),
            ).fetchall()
        return [_artifact_from_row(row) for row in rows]

    def list_user_artifacts(
        self,
        *,
        user_subject: str,
        limit: int = 100,
        task_scope=None,
    ) -> list[dict]:
        limit = min(max(int(limit), 1), 500)
        now = _utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE task_artifacts
                SET state = 'expired', updated_at = ?
                WHERE user_subject = ? AND state = 'ready' AND expires_at <= ?
                """,
                (now, user_subject, now),
            )
            scope_sql, args = _workspace_task_scope(task_scope)
            visible = (" AND EXISTS (SELECT 1 FROM agent_tasks WHERE agent_tasks.task_id=task_artifacts.task_id "
                       "AND agent_tasks.user_subject=task_artifacts.user_subject" + scope_sql + ")") if task_scope is not None else ""
            rows = connection.execute(
                f"""
                SELECT * FROM task_artifacts
                WHERE user_subject = ?{visible}
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (user_subject, *args, limit),
            ).fetchall()
        return [_artifact_from_row(row) for row in rows]

    def append_timeline_message(
        self,
        *,
        user_subject: str,
        source_endpoint_id: str,
        message_key: str,
        role: str,
        text: str,
        task_id: str | None = None,
        payload: dict[str, Any] | None = None,
        notify_source: bool = False,
    ) -> tuple[dict, bool]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return self._append_timeline_message_in_connection(
                connection,
                user_subject=user_subject,
                source_endpoint_id=source_endpoint_id,
                message_key=message_key,
                role=role,
                text=text,
                task_id=task_id,
                payload=payload,
                notify_source=notify_source,
            )

    def append_workspace_response(
        self,
        *,
        user_subject: str,
        source_endpoint_id: str,
        message_key: str,
        text: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[dict, bool]:
        """Persist the bounded full Workspace answer, not a host tool input.

        The general timeline tool keeps its existing 50k contract. Only an
        owned active Workspace endpoint and an assistant receipt can use this
        larger local presentation budget; push mirrors remain bounded below.
        """
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return self._append_timeline_message_in_connection(
                connection,
                user_subject=user_subject,
                source_endpoint_id=source_endpoint_id,
                message_key=message_key,
                role="assistant",
                text=text,
                payload=payload,
                _workspace_response=True,
            )

    def _append_timeline_message_in_connection(
        self,
        connection: sqlite3.Connection,
        *,
        user_subject: str,
        source_endpoint_id: str,
        message_key: str,
        role: str,
        text: str,
        task_id: str | None = None,
        payload: dict[str, Any] | None = None,
        notify_source: bool = False,
        _workspace_response: bool = False,
        _telegram_projection: bool = False,
        _workspace_chat: bool = False,
        target_endpoint_id: str | None = None,
        target_endpoint_binding: str | None = None,
        enqueue_notifications: bool = True,
    ) -> tuple[dict, bool]:
        """Append with the caller's transaction; never commit independently."""
        if not connection.in_transaction:
            raise RuntimeError("timeline append requires an active transaction")
        user_subject = _required_text(user_subject, "user_subject", 256)
        message_key = _required_text(message_key, "message_key", 768)
        if role not in {"user", "assistant"}:
            raise ValueError("timeline role is invalid")
        normalized_task_id = (
            _required_text(task_id, "task_id", 128) if task_id else None
        )
        payload_json = _canonical_json(_safe_object(payload))
        now = _utc_now()
        dedupe_key = f"message:{message_key}"

        endpoint = self._select_endpoint(connection, source_endpoint_id)
        if (
            endpoint["user_subject"] != user_subject
            or endpoint["state"] != "active"
        ):
            raise TaskNotFound("client endpoint not found")
        if _workspace_response and (
            endpoint["client_type"] != "web"
            or role != "assistant"
            or not message_key.startswith("workspace:assistant:")
        ):
            raise ValueError("workspace response source is invalid")
        normalized_text = _timeline_text(
            text,
            maximum=(WORKSPACE_RESPONSE_MAX_CHARACTERS if _workspace_response or _telegram_projection
                     else TIMELINE_TEXT_MAX_CHARACTERS),
        )
        if normalized_task_id:
            self._select_owned_task(
                connection,
                normalized_task_id,
                user_subject,
            )
        existing = connection.execute(
            """
            SELECT * FROM user_timeline
            WHERE user_subject = ? AND dedupe_key = ?
            """,
            (user_subject, dedupe_key),
        ).fetchone()
        if existing is not None:
            return _timeline_from_row(existing), True

        entry_id = str(uuid4())
        connection.execute(
            """
            INSERT INTO user_timeline (
                entry_id, user_subject, entry_type, dedupe_key,
                source_endpoint_id, task_id, role, text,
                payload_json, created_at
            ) VALUES (?, ?, 'chat_message', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_id,
                user_subject,
                dedupe_key,
                source_endpoint_id,
                normalized_task_id,
                role,
                normalized_text,
                payload_json,
                now,
            ),
        )
        row = connection.execute(
            "SELECT * FROM user_timeline WHERE entry_id = ?",
            (entry_id,),
        ).fetchone()
        if enqueue_notifications:
            self._enqueue_timeline_message(
                connection,
                entry=row,
                source_endpoint_id=source_endpoint_id,
                notify_source=notify_source,
                target_endpoint_id=target_endpoint_id,
                target_endpoint_binding=target_endpoint_binding,
                workspace_chat=_workspace_chat or _workspace_response,
            )
            if role == "user" and _workspace_chat:
                workspace_query_delivery.pin(connection, entry_id, user_subject, source_endpoint_id,
                    media_tasks=self)
            if _workspace_chat or _workspace_response:
                workspace_text_delivery.enqueue_message(connection, row)
        else:
            mark_transaction_change(connection, user_subject=user_subject, topics=("timeline",))
        return _timeline_from_row(row), False

    def get_timeline_message(
        self,
        *,
        user_subject: str,
        message_key: str,
    ) -> dict:
        user_subject = _required_text(user_subject, "user_subject", 256)
        message_key = _required_text(message_key, "message_key", 768)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM user_timeline
                WHERE user_subject = ? AND dedupe_key = ?
                  AND entry_type = 'chat_message'
                """,
                (user_subject, f"message:{message_key}"),
            ).fetchone()
        if row is None:
            raise TaskNotFound("timeline message not found")
        return _timeline_from_row(row)

    def list_timeline(
        self,
        *,
        user_subject: str,
        after_sequence: int | None = None,
        before_sequence: int | None = None,
        entry_type: str | None = None,
        limit: int = 200,
        chat_endpoints: list[str] | None = None,
        task_scope=None,
    ) -> list[dict]:
        if after_sequence is not None and before_sequence is not None:
            raise ValueError("after_sequence and before_sequence are mutually exclusive")
        if entry_type not in {None, "chat_message", "task_event"}:
            raise ValueError("entry_type must be chat_message or task_event")
        limit = min(max(int(limit), 1), 1000)
        clauses = ["user_subject = ?"]
        parameters = [user_subject]
        if entry_type is not None:
            clauses.append("entry_type = ?")
            parameters.append(entry_type)
        if chat_endpoints is not None:
            clauses.append("(entry_type <> 'chat_message' OR source_endpoint_id IN (SELECT value FROM json_each(?)))")
            parameters.append(json.dumps(chat_endpoints))
        if task_scope is not None and entry_type != "chat_message":
            task_filter, args = _workspace_task_scope(task_scope)
            clauses.append("(entry_type <> 'task_event' OR EXISTS (SELECT 1 FROM agent_tasks "
                           "WHERE agent_tasks.task_id=user_timeline.task_id AND agent_tasks.user_subject=user_timeline.user_subject"
                           + task_filter + "))")
            parameters.extend(args)
        if after_sequence is not None:
            clauses.append("sequence > ?")
            parameters.append(max(int(after_sequence), 0))
        if before_sequence is not None:
            clauses.append("sequence < ?")
            parameters.append(max(int(before_sequence), 1))
        direction = "ASC" if after_sequence is not None else "DESC"
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM user_timeline WHERE {' AND '.join(clauses)} ORDER BY sequence {direction} LIMIT ?",
                (*parameters, limit)).fetchall()
        if after_sequence is None:
            rows.reverse()
        return [_timeline_from_row(row) for row in rows]

    def list_workspace_history(
        self,
        *,
        user_subject: str,
        before_created_at: str | None = None,
        before_kind: str | None = None,
        before_id: str | None = None,
        limit: int = 32,
        message_max_sequence: int | None = None,
        chat_endpoints: list[str] | None = None,
        task_scope=None,
    ) -> list[dict]:
        """Read one bounded creation-ordered page across messages and tasks.

        Task rows are their own durable anchors: old tasks need not have a
        corresponding timeline event, and later status changes cannot move
        their position. Each indexed source contributes at most one page.
        """
        limit = min(max(int(limit), 1), 33)  # The BFF reserves one lookahead row.
        cursor = (before_created_at, before_kind, before_id)
        if any(value is not None for value in cursor) and not all(value is not None for value in cursor):
            raise ValueError("all workspace history cursor fields are required")
        if before_kind is not None and before_kind not in {"message", "task"}:
            raise ValueError("workspace history cursor kind is invalid")

        def bound(kind: str, id_column: str) -> tuple[str, list]:
            if before_created_at is None:
                return "", []
            # Splitting by the constant kind keeps both keyset bounds usable
            # by their (subject, [type,] created_at, id) indexes.
            if kind < before_kind:
                return " AND created_at <= ?", [before_created_at]
            if kind > before_kind:
                return " AND created_at < ?", [before_created_at]
            return f" AND (created_at, {id_column}) < (?, ?)", [before_created_at, before_id]

        message_bound, message_parameters = bound("message", "entry_id")
        task_bound, task_parameters = bound("task", "task_id")
        sequence_bound = " AND sequence <= ?" if message_max_sequence is not None else ""
        parameters = [user_subject, *message_parameters]
        if message_max_sequence is not None:
            parameters.append(max(int(message_max_sequence), 0))
        endpoint_bound = ""
        if chat_endpoints is not None:
            endpoint_bound = " AND source_endpoint_id IN (SELECT value FROM json_each(?))"
            parameters.append(json.dumps(chat_endpoints))
        task_filter, args = _workspace_task_scope(task_scope)
        parameters.extend((limit, user_subject, *task_parameters, *args, limit, limit))
        with self._connect() as connection:
            connection.execute("BEGIN")
            rows = connection.execute(
                f"""
                WITH messages AS (
                    SELECT created_at, 'message' AS kind, entry_id AS id
                    FROM user_timeline
                    WHERE user_subject = ? AND entry_type = 'chat_message'{message_bound}{sequence_bound}{endpoint_bound}
                    ORDER BY created_at DESC, entry_id DESC LIMIT ?
                ), tasks AS (
                    SELECT created_at, 'task' AS kind, task_id AS id
                    FROM agent_tasks
                    WHERE user_subject = ?{task_bound}{task_filter}
                    ORDER BY created_at DESC, task_id DESC LIMIT ?
                ), combined AS (
                    SELECT * FROM messages UNION ALL SELECT * FROM tasks
                )
                SELECT * FROM combined
                ORDER BY created_at DESC, kind DESC, id DESC LIMIT ?
                """,
                parameters,
            ).fetchall()
            message_ids = [row["id"] for row in rows if row["kind"] == "message"]
            messages = {}
            if message_ids:
                placeholders = ",".join("?" for _ in message_ids)
                messages = {
                    row["entry_id"]: _timeline_from_row(row)
                    for row in connection.execute(
                        f"SELECT * FROM user_timeline WHERE user_subject = ? AND entry_id IN ({placeholders})",
                        [user_subject, *message_ids],
                    ).fetchall()
                }
            return [{**dict(row), **({"message": messages[row["id"]]} if row["kind"] == "message" else {})}
                    for row in rows]

    def latest_timeline_sequence(self, *, user_subject: str) -> int:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT MAX(sequence) AS sequence
                FROM user_timeline
                WHERE user_subject = ?
                """,
                (user_subject,),
            ).fetchone()
        return int(row["sequence"] or 0)

    def task_id_for_operation(
        self,
        operation_id: str,
        *,
        user_subject: str,
    ) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT task_id FROM task_operations
                WHERE operation_id = ? AND user_subject = ?
                """,
                (operation_id, user_subject),
            ).fetchone()
        return str(row["task_id"]) if row else None

    def task_id_for_interaction(
        self,
        interaction_id: str,
        *,
        user_subject: str,
    ) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT task_id FROM task_interactions
                WHERE interaction_id = ? AND user_subject = ?
                """,
                (interaction_id, user_subject),
            ).fetchone()
        return str(row["task_id"]) if row else None

    def list_task_interactions(
        self,
        *,
        task_id: str,
        user_subject: str,
        limit: int = 100,
    ) -> list[dict]:
        limit = min(max(int(limit), 1), 500)
        with self._connect() as connection:
            self._select_owned_task(connection, task_id, user_subject)
            rows = connection.execute(
                """
                SELECT * FROM task_interactions
                WHERE task_id = ? AND user_subject = ?
                ORDER BY linked_at, rowid
                LIMIT ?
                """,
                (task_id, user_subject, limit),
            ).fetchall()
        return [
            {
                "task_id": row["task_id"],
                "interaction_id": row["interaction_id"],
                "user_subject": row["user_subject"],
                "linked_at": row["linked_at"],
                "last_state": row["last_state"],
                "last_observed_at": row["last_observed_at"],
            }
            for row in rows
        ]

    def get_task_interaction(
        self,
        *,
        task_id: str,
        user_subject: str,
        interaction_id: str,
    ) -> dict:
        """Read a current interaction only through its exact owned task link."""
        with self._connect() as connection:
            self._select_owned_task(connection, task_id, user_subject)
            row = connection.execute(
                "SELECT * FROM task_interactions "
                "WHERE task_id=? AND user_subject=? AND interaction_id=?",
                (task_id, user_subject, interaction_id),
            ).fetchone()
        if row is None:
            raise TaskNotFound("task interaction not found")
        return {
            "task_id": row["task_id"],
            "interaction_id": row["interaction_id"],
            "user_subject": row["user_subject"],
            "linked_at": row["linked_at"],
            "last_state": row["last_state"],
            "last_observed_at": row["last_observed_at"],
        }

    def require_private_coordinator(self, user_subject: str, task_id: str, *, connection=None):
        """A host lease does not delegate shared tasks to background host workers."""
        with self._connect() if connection is None else nullcontext(connection) as db:
            if managed(db, user_subject, task_id):
                raise PermissionError("Shared tasks must be continued through their central conversation")

    def recovery_candidates(
        self,
        *,
        user_subject: str,
        endpoint_id: str,
        limit: int = 100,
    ) -> list[dict]:
        limit = min(max(int(limit), 1), 500)
        with self._connect() as connection:
            self._expire_orphan_task_shells(connection)
            endpoint = self._select_endpoint(connection, endpoint_id)
            if endpoint["user_subject"] != user_subject:
                raise TaskNotFound("client endpoint not found")
            rows = connection.execute(
                f"""
                SELECT * FROM agent_tasks
                WHERE user_subject = ? AND origin_endpoint_id = ?
                  AND current_interaction_id IS NOT NULL
                  AND status IN ('active', 'waiting_user', 'running')
                  {private_tasks(connection, "agent_tasks")}
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (user_subject, endpoint_id, limit),
            ).fetchall()
        selected_endpoint = _endpoint_from_row(endpoint)
        return [
            {
                "task": _task_from_row(row),
                "endpoint": selected_endpoint,
                "interaction_id": row["current_interaction_id"],
            }
            for row in rows
        ]

    def list_tasks(
        self,
        *,
        user_subject: str,
        endpoint_id: str | None = None,
        task_scope=None,
        active_only: bool = False,
        terminal_only: bool = False,
        private_only: bool = False,
        before_updated_at: str | None = None,
        before_task_id: str | None = None,
        limit: int = 100,
        title_query: str | None = None,
        statuses: tuple[str, ...] | None = None,
        updated_from: str | None = None,
        updated_before: str | None = None,
        system_id: str | None = None,
        known_systems: tuple[str, ...] = (),
        connection: sqlite3.Connection | None = None,
    ) -> list[dict]:
        limit = min(max(int(limit), 1), 500)
        query = "SELECT * FROM agent_tasks WHERE user_subject = ?"
        parameters: list[Any] = [user_subject]
        scope_sql, args = _workspace_task_scope(task_scope)
        query += scope_sql
        parameters.extend(args)
        if endpoint_id:
            query += " AND origin_endpoint_id = ?"
            parameters.append(endpoint_id)
        if active_only:
            query += " AND status IN ('active', 'waiting_user', 'running')"
        if terminal_only:
            if active_only:
                raise ValueError("active_only and terminal_only are mutually exclusive")
            query += " AND status NOT IN ('active', 'waiting_user', 'running')"
        if title_query:
            # instr is literal: '%' and '_' are ordinary title characters.
            query += " AND instr(lower(title), lower(?)) > 0"
            parameters.append(title_query)
        if statuses is not None:
            if not statuses or any(status not in TASK_STATUSES for status in statuses):
                raise ValueError("invalid task status filter")
            query += " AND status IN (" + ",".join("?" for _ in statuses) + ")"
            parameters.extend(statuses)
        if updated_from:
            query += " AND updated_at >= ?"
            parameters.append(updated_from)
        if updated_before:
            query += " AND updated_at < ?"
            parameters.append(updated_before)
        if system_id:
            systems = known_systems if system_id == "other" else (system_id,)
            if not systems or (system_id != "other" and system_id not in known_systems):
                raise ValueError("invalid task system filter")
            placeholders = ",".join("?" for _ in systems)
            # Use owned ledger associations, never display titles or summaries.
            # CapabilitySpec.system is the capability name's first component.
            database_marker = ("OR coalesce(json_extract(agent_tasks.summary_json, '$.workspaceQueryGroup.toolName'), '') "
                               "IN ('database_capabilities', 'database_execute')") if "database" in systems else ""
            source = f"""(
                EXISTS (SELECT 1 FROM task_operations AS link JOIN operations AS op
                    ON op.operation_id = link.operation_id
                    AND op.user_subject = link.user_subject
                    WHERE link.task_id = agent_tasks.task_id
                    AND link.user_subject = agent_tasks.user_subject
                    AND substr(op.capability_name, 1, instr(op.capability_name, '.') - 1) IN ({placeholders}))
                OR EXISTS (SELECT 1 FROM task_interactions AS link JOIN interactions AS interaction
                    ON interaction.interaction_id = link.interaction_id
                    AND interaction.user_subject = link.user_subject
                    WHERE link.task_id = agent_tasks.task_id
                    AND link.user_subject = agent_tasks.user_subject
                    AND interaction.system_id IN ({placeholders}))
                OR EXISTS (SELECT 1 FROM task_batches AS batch
                    WHERE batch.parent_task_id = agent_tasks.task_id
                    AND batch.user_subject = agent_tasks.user_subject
                    AND batch.system_id IN ({placeholders}))
                {database_marker}
            )"""
            query += " AND " + ("NOT " if system_id == "other" else "") + source
            parameters.extend((*systems, *systems, *systems))
        if (before_updated_at is None) != (before_task_id is None):
            raise ValueError("both task cursor fields are required")
        if before_updated_at is not None:
            query += " AND (updated_at < ? OR (updated_at = ? AND task_id < ?))"
            parameters.extend((before_updated_at, before_updated_at, before_task_id))
        parameters.append(limit)
        if connection is not None and not connection.in_transaction:
            raise ValueError("an explicit task connection requires an active transaction")
        with self._connect() if connection is None else nullcontext(connection) as connection:
            self._expire_orphan_task_shells(connection)
            if private_only:
                query += private_tasks(connection, "agent_tasks")
            query += " ORDER BY updated_at DESC, task_id DESC LIMIT ?"
            rows = connection.execute(query, parameters).fetchall()
        return [_task_from_row(row) for row in rows]

    def workspace_task_ids(self, *, user_subject: str, task_ids, task_scope) -> set[str]:
        scope_sql, args = _workspace_task_scope(task_scope)
        with self._connect() as db:
            return {row[0] for row in db.execute("SELECT task_id FROM agent_tasks WHERE user_subject=? "
                    "AND task_id IN (SELECT value FROM json_each(?))" + scope_sql,
                    (user_subject, json.dumps(task_ids), *args))}

    def list_task_page(self, *, user_subject: str, **filters) -> dict:
        # Listing already performs orphan maintenance. Keep that maintenance,
        # the page and the unfiltered active badge on one consistent snapshot.
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = self.list_tasks(user_subject=user_subject, connection=connection, **filters)
            scope_sql, args = _workspace_task_scope(filters.get("task_scope"))
            active_count = connection.execute("SELECT count(*) FROM agent_tasks WHERE user_subject = ? "
                "AND status IN ('active', 'waiting_user', 'running')" + scope_sql, (user_subject, *args)).fetchone()[0]
        return {"items": rows, "activeCount": active_count}

    def continuation_candidates(
        self,
        *,
        user_subject: str,
        agent_host: str,
        endpoint_id: str,
        active_only: bool = False,
        cross_endpoint_only: bool = False,
        source_client_type: str | None = None,
        max_age_minutes: int = 1_440,
        limit: int = 8,
    ) -> list[dict]:
        limit = min(max(int(limit), 1), 20)
        max_age_minutes = min(max(int(max_age_minutes), 1), 10_080)
        cutoff = _utc_before(minutes=max_age_minutes)
        normalized_source = _optional_text(
            source_client_type,
            "source_client_type",
            80,
        )
        source_types = _client_type_family(normalized_source)
        query = """
            SELECT task.*
            FROM agent_tasks AS task
            JOIN client_endpoints AS origin
              ON origin.endpoint_id = task.origin_endpoint_id
            WHERE task.user_subject = ? AND task.agent_host = ?
              AND task.updated_at >= ?
        """
        parameters: list[Any] = [user_subject, agent_host, cutoff]
        if active_only:
            query += " AND task.status IN ('active', 'waiting_user', 'running')"
        if cross_endpoint_only:
            query += " AND task.origin_endpoint_id <> ?"
            parameters.append(endpoint_id)
        if source_types:
            placeholders = ", ".join("?" for _ in source_types)
            query += f" AND LOWER(origin.client_type) IN ({placeholders})"
            parameters.extend(source_types)
        parameters.append(limit)

        with self._connect() as connection:
            self._expire_orphan_task_shells(connection)
            endpoint = self._select_endpoint(connection, endpoint_id)
            if (
                endpoint["user_subject"] != user_subject
                or endpoint["agent_host"] != agent_host
                or endpoint["state"] != "active"
            ):
                raise TaskNotFound("client endpoint not found")
            query += private_tasks(connection, "task")
            query += " ORDER BY task.updated_at DESC, task.created_at DESC LIMIT ?"
            rows = connection.execute(query, parameters).fetchall()
            candidates = []
            for row in rows:
                origin = self._select_endpoint(
                    connection,
                    row["origin_endpoint_id"],
                )
                candidates.append(
                    {
                        "task": _task_from_row(row),
                        "origin_endpoint": _endpoint_from_row(origin),
                    }
                )
        return candidates

    def set_continuation_candidates(
        self,
        *,
        user_subject: str,
        agent_host: str,
        endpoint_id: str,
        candidate_task_ids: list[str],
        reason: str | None = None,
        ttl_seconds: int = 600,
    ) -> tuple[dict, bool]:
        normalized_ids = list(
            dict.fromkeys(
                _required_text(value, "candidate_task_id", 128)
                for value in candidate_task_ids
            )
        )
        if not normalized_ids or len(normalized_ids) > 20:
            raise ValueError("candidate_task_ids are invalid")
        normalized_reason = _optional_text(reason, "reason", 120)
        candidate_json = _canonical_json(normalized_ids)
        now = _utc_now()
        expires_at = _utc_after(min(max(int(ttl_seconds), 60), 3_600))

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            endpoint = self._select_endpoint(connection, endpoint_id)
            if (
                endpoint["user_subject"] != user_subject
                or endpoint["agent_host"] != agent_host
                or endpoint["state"] != "active"
            ):
                raise TaskNotFound("client endpoint not found")
            for task_id in normalized_ids:
                task = self._select_owned_task(connection, task_id, user_subject)
                if task["agent_host"] != agent_host:
                    raise TaskNotFound(f"task not found: {task_id}")
            existing = connection.execute(
                "SELECT * FROM task_continuations WHERE endpoint_id = ?",
                (endpoint_id,),
            ).fetchone()
            reused = bool(
                existing is not None
                and existing["state"] == "awaiting_selection"
                and existing["candidate_task_ids_json"] == candidate_json
                and existing["reason"] == normalized_reason
                and existing["expires_at"] > now
            )
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO task_continuations (
                        endpoint_id, user_subject, agent_host,
                        selected_task_id, candidate_task_ids_json, state,
                        execution_mode, reason, expires_at, version,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, NULL, ?, 'awaiting_selection',
                              'observe_only', ?, ?, 1, ?, ?)
                    """,
                    (
                        endpoint_id,
                        user_subject,
                        agent_host,
                        candidate_json,
                        normalized_reason,
                        expires_at,
                        now,
                        now,
                    ),
                )
            else:
                connection.execute(
                    """
                    UPDATE task_continuations
                    SET selected_task_id = NULL,
                        candidate_task_ids_json = ?,
                        state = 'awaiting_selection',
                        execution_mode = 'observe_only', reason = ?,
                        expires_at = ?, updated_at = ?,
                        version = version + ?
                    WHERE endpoint_id = ?
                    """,
                    (
                        candidate_json,
                        normalized_reason,
                        expires_at,
                        now,
                        0 if reused else 1,
                        endpoint_id,
                    ),
                )
            row = connection.execute(
                "SELECT * FROM task_continuations WHERE endpoint_id = ?",
                (endpoint_id,),
            ).fetchone()
        return _continuation_from_row(row), reused

    def select_continuation(
        self,
        *,
        user_subject: str,
        agent_host: str,
        endpoint_id: str,
        task_id: str,
        execution_mode: str,
        reason: str | None = None,
        ttl_seconds: int = 21_600,
    ) -> tuple[dict, dict, dict, bool]:
        task_id = _required_text(task_id, "task_id", 128)
        if execution_mode not in CONTINUATION_EXECUTION_MODES:
            raise ValueError("execution_mode is invalid")
        normalized_reason = _optional_text(reason, "reason", 120)
        now = _utc_now()
        expires_at = _utc_after(min(max(int(ttl_seconds), 300), 86_400))

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            endpoint = self._select_endpoint(connection, endpoint_id)
            if (
                endpoint["user_subject"] != user_subject
                or endpoint["agent_host"] != agent_host
                or endpoint["state"] != "active"
            ):
                raise TaskNotFound("client endpoint not found")
            task = self._select_owned_task(connection, task_id, user_subject)
            if task["agent_host"] != agent_host:
                raise TaskNotFound(f"task not found: {task_id}")
            existing = connection.execute(
                "SELECT * FROM task_continuations WHERE endpoint_id = ?",
                (endpoint_id,),
            ).fetchone()
            reused = bool(
                existing is not None
                and existing["state"] == "selected"
                and existing["selected_task_id"] == task_id
                and existing["execution_mode"] == execution_mode
                and existing["reason"] == normalized_reason
                and existing["expires_at"] > now
            )
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO task_continuations (
                        endpoint_id, user_subject, agent_host,
                        selected_task_id, candidate_task_ids_json, state,
                        execution_mode, reason, expires_at, version,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, '[]', 'selected', ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        endpoint_id,
                        user_subject,
                        agent_host,
                        task_id,
                        execution_mode,
                        normalized_reason,
                        expires_at,
                        now,
                        now,
                    ),
                )
            else:
                connection.execute(
                    """
                    UPDATE task_continuations
                    SET selected_task_id = ?, candidate_task_ids_json = '[]',
                        state = 'selected', execution_mode = ?, reason = ?,
                        expires_at = ?, updated_at = ?,
                        version = version + ?
                    WHERE endpoint_id = ?
                    """,
                    (
                        task_id,
                        execution_mode,
                        normalized_reason,
                        expires_at,
                        now,
                        0 if reused else 1,
                        endpoint_id,
                    ),
                )
            if task["active_conversation_ref"] != endpoint["conversation_ref"]:
                connection.execute(
                    """
                    UPDATE agent_tasks
                    SET active_conversation_ref = ?, version = version + 1,
                        updated_at = ?
                    WHERE task_id = ?
                    """,
                    (endpoint["conversation_ref"], now, task_id),
                )
            if not reused:
                self._append_event(
                    connection,
                    task_id=task_id,
                    user_subject=user_subject,
                    event_type="task.continuation.selected",
                    payload={
                        "endpointId": endpoint_id,
                        "executionMode": execution_mode,
                    },
                    causation_ref=endpoint_id,
                    created_at=now,
                )
            row = connection.execute(
                "SELECT * FROM task_continuations WHERE endpoint_id = ?",
                (endpoint_id,),
            ).fetchone()
            selected_task = self._select_task(connection, task_id)
        return (
            _continuation_from_row(row),
            _task_from_row(selected_task),
            _endpoint_from_row(endpoint),
            reused,
        )

    def select_continuation_candidate(
        self,
        *,
        user_subject: str,
        agent_host: str,
        endpoint_id: str,
        ordinal: int,
        execution_mode: str,
        reason: str | None = None,
        ttl_seconds: int = 21_600,
    ) -> tuple[dict, dict, dict, bool]:
        continuation = self.get_continuation(
            user_subject=user_subject,
            agent_host=agent_host,
            endpoint_id=endpoint_id,
        )
        if continuation is None or continuation["state"] != "awaiting_selection":
            raise TaskNotFound("task continuation choices not found")
        candidates = continuation["candidate_task_ids"]
        index = int(ordinal) - 1
        if index < 0 or index >= len(candidates):
            raise TaskNotFound("task continuation choice not found")
        return self.select_continuation(
            user_subject=user_subject,
            agent_host=agent_host,
            endpoint_id=endpoint_id,
            task_id=candidates[index],
            execution_mode=execution_mode,
            reason=reason,
            ttl_seconds=ttl_seconds,
        )

    def get_continuation(
        self,
        *,
        user_subject: str,
        agent_host: str,
        endpoint_id: str,
    ) -> dict | None:
        now = _utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            endpoint = self._select_endpoint(connection, endpoint_id)
            if (
                endpoint["user_subject"] != user_subject
                or endpoint["agent_host"] != agent_host
                or endpoint["state"] != "active"
            ):
                raise TaskNotFound("client endpoint not found")
            row = connection.execute(
                "SELECT * FROM task_continuations WHERE endpoint_id = ?",
                (endpoint_id,),
            ).fetchone()
            if row is None:
                return None
            if row["state"] in {"awaiting_selection", "selected"} and row[
                "expires_at"
            ] <= now:
                connection.execute(
                    """
                    UPDATE task_continuations
                    SET state = 'expired', selected_task_id = NULL,
                        candidate_task_ids_json = '[]', updated_at = ?,
                        version = version + 1
                    WHERE endpoint_id = ?
                    """,
                    (now, endpoint_id),
                )
                row = connection.execute(
                    "SELECT * FROM task_continuations WHERE endpoint_id = ?",
                    (endpoint_id,),
                ).fetchone()
        return _continuation_from_row(row)

    def list_endpoints(
        self,
        *,
        user_subject: str,
        active_only: bool = True,
        limit: int = 100,
    ) -> list[dict]:
        limit = min(max(int(limit), 1), 500)
        query = "SELECT * FROM client_endpoints WHERE user_subject = ?"
        parameters: list[Any] = [user_subject]
        if active_only:
            query += " AND state = 'active'"
        query += " ORDER BY updated_at DESC LIMIT ?"
        parameters.append(limit)
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [_endpoint_from_row(row) for row in rows]

    def list_continuations(
        self,
        *,
        user_subject: str,
        limit: int = 100,
    ) -> list[dict]:
        limit = min(max(int(limit), 1), 500)
        now = _utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE task_continuations
                SET state = 'expired', selected_task_id = NULL,
                    candidate_task_ids_json = '[]', updated_at = ?,
                    version = version + 1
                WHERE user_subject = ?
                  AND state IN ('awaiting_selection', 'selected')
                  AND expires_at <= ?
                """,
                (now, user_subject, now),
            )
            rows = connection.execute(
                """
                SELECT * FROM task_continuations
                WHERE user_subject = ?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (user_subject, limit),
            ).fetchall()
        return [_continuation_from_row(row) for row in rows]

    def runtime_diagnostics(self) -> dict[str, Any]:
        return self.inspect_runtime(self.db_path)

    @staticmethod
    def inspect_runtime(db_path: Path | str) -> dict[str, Any]:
        """Read task-hub health without exposing message or business payloads."""
        from .workspace_sync_diagnostics import snapshot as workspace_sync_snapshot
        from .task_expiry import admin_stage

        resolved = Path(db_path).resolve().as_posix()
        now = _utc_now()
        connection = sqlite3.connect(
            f"file:{quote(resolved, safe='/:')}?mode=ro",
            uri=True,
            timeout=10,
        )
        connection.row_factory = sqlite3.Row
        try:
            # Local completion evidence must be read from one committed snapshot.
            connection.execute("BEGIN")
            users = {
                str(row["user_subject"])
                for table in (
                    "client_endpoints",
                    "agent_tasks",
                    "task_artifacts",
                    "user_timeline",
                    "notification_outbox",
                    "task_continuations",
                )
                for row in connection.execute(
                    f"SELECT DISTINCT user_subject FROM {table}"
                ).fetchall()
            }
            has_workspace_accounts = connection.execute(
                """
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = 'workspace_accounts'
                """
            ).fetchone() is not None
            has_identity_tokens = connection.execute(
                """
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = 'mcp_identity_tokens'
                """
            ).fetchone() is not None
            has_host_dispatches = connection.execute(
                """
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = 'agent_host_dispatches'
                """
            ).fetchone() is not None
            if has_workspace_accounts:
                users.update(
                    str(row["user_subject"])
                    for row in connection.execute(
                        "SELECT DISTINCT user_subject FROM workspace_accounts"
                    ).fetchall()
                )
            if has_host_dispatches:
                users.update(
                    str(row["user_subject"])
                    for row in connection.execute(
                        "SELECT DISTINCT user_subject FROM agent_host_dispatches"
                    ).fetchall()
                )

            user_records = []
            stage = admin_stage(connection)
            for user_subject in sorted(users):
                endpoint_rows = connection.execute(
                    """
                    SELECT client_type, state, COUNT(*) AS count,
                           MAX(last_seen_at) AS last_seen_at
                    FROM client_endpoints
                    WHERE user_subject = ?
                    GROUP BY client_type, state
                    ORDER BY client_type, state
                    """,
                    (user_subject,),
                ).fetchall()
                task_rows = connection.execute(
                    f"""
                    SELECT {stage} AS status, COUNT(*) AS count
                    FROM agent_tasks t
                    WHERE t.user_subject = ?
                    GROUP BY 1 ORDER BY 1
                    """,
                    (user_subject,),
                ).fetchall()
                counts = {row["status"]: int(row["count"]) for row in task_rows}
                expired_inputs = counts.pop("input_expired", 0)
                if expired_inputs:
                    counts["expired"] = counts.get("expired", 0) + expired_inputs
                outbox_rows = connection.execute(
                    """
                    SELECT state, COUNT(*) AS count
                    FROM notification_outbox
                    WHERE user_subject = ?
                    GROUP BY state ORDER BY state
                    """,
                    (user_subject,),
                ).fetchall()
                continuation_rows = connection.execute(
                    """
                    SELECT state, execution_mode, COUNT(*) AS count FROM (
                        SELECT
                            CASE
                                WHEN state IN ('awaiting_selection', 'selected')
                                 AND expires_at <= ?
                                THEN 'expired'
                                ELSE state
                            END AS state,
                            execution_mode
                        FROM task_continuations
                        WHERE user_subject = ?
                    )
                    GROUP BY state, execution_mode
                    ORDER BY state, execution_mode
                    """,
                    (now, user_subject),
                ).fetchall()
                artifact_rows = connection.execute(
                    """
                    SELECT state, COUNT(*) AS count
                    FROM task_artifacts
                    WHERE user_subject = ?
                    GROUP BY state ORDER BY state
                    """,
                    (user_subject,),
                ).fetchall()
                timeline = connection.execute(
                    """
                    SELECT COUNT(*) AS count, MAX(sequence) AS latest_sequence,
                           MAX(created_at) AS latest_at
                    FROM user_timeline WHERE user_subject = ?
                    """,
                    (user_subject,),
                ).fetchone()
                oldest_outstanding = connection.execute(
                    """
                    SELECT MIN(created_at) AS oldest_at
                    FROM notification_outbox
                    WHERE user_subject = ?
                      AND state IN ('pending', 'delivering', 'deferred')
                    """,
                    (user_subject,),
                ).fetchone()
                workspace_count = 0
                host_dispatch_states: dict[str, int] = {}
                oldest_host_wait_at = None
                if has_workspace_accounts:
                    workspace_count = int(
                        connection.execute(
                            """
                            SELECT COUNT(*) AS count FROM workspace_accounts
                            WHERE user_subject = ? AND state = 'active'
                            """,
                            (user_subject,),
                        ).fetchone()["count"]
                    )
                if has_host_dispatches:
                    host_dispatch_states = {
                        str(row["state"]): int(row["count"])
                        for row in connection.execute(
                            """
                            SELECT state, COUNT(*) AS count
                            FROM agent_host_dispatches
                            WHERE user_subject = ?
                            GROUP BY state ORDER BY state
                            """,
                            (user_subject,),
                        ).fetchall()
                    }
                    oldest_host_wait_at = connection.execute(
                        """
                        SELECT MIN(created_at) AS oldest_at
                        FROM agent_host_dispatches
                        WHERE user_subject = ? AND state IN (
                            'queued', 'waiting_host', 'dispatching',
                            'reconciling_acceptance'
                        )
                        """,
                        (user_subject,),
                    ).fetchone()["oldest_at"]
                user_records.append(
                    {
                        "user_subject": user_subject,
                        "endpoints": [
                            {
                                "client_type": row["client_type"],
                                "state": row["state"],
                                "count": int(row["count"]),
                                "last_seen_at": row["last_seen_at"],
                            }
                            for row in endpoint_rows
                        ],
                        "active_workspace_accounts": workspace_count,
                        "host_dispatch_states": host_dispatch_states,
                        "oldest_host_dispatch_wait_at": oldest_host_wait_at,
                        "task_statuses": counts,
                        "expired_inputs": expired_inputs,
                        "timeline_entries": int(timeline["count"] or 0),
                        "latest_timeline_sequence": int(
                            timeline["latest_sequence"] or 0
                        ),
                        "latest_timeline_at": timeline["latest_at"],
                        "outbox_states": {
                            str(row["state"]): int(row["count"])
                            for row in outbox_rows
                        },
                        "workspace_sync": workspace_sync_snapshot(connection, user_subject, now),
                        "task_continuations": [
                            {
                                "state": str(row["state"]),
                                "execution_mode": str(row["execution_mode"]),
                                "count": int(row["count"]),
                            }
                            for row in continuation_rows
                        ],
                        "artifact_states": {
                            str(row["state"]): int(row["count"])
                            for row in artifact_rows
                        },
                        "oldest_outstanding_delivery_at": oldest_outstanding[
                            "oldest_at"
                        ],
                    }
                )

            violation_queries = {
                "task_origin_user_mismatch": """
                    SELECT COUNT(*) AS count
                    FROM agent_tasks AS task
                    LEFT JOIN client_endpoints AS endpoint
                      ON endpoint.endpoint_id = task.origin_endpoint_id
                    WHERE endpoint.endpoint_id IS NULL
                       OR endpoint.user_subject <> task.user_subject
                """,
                "task_event_user_mismatch": """
                    SELECT COUNT(*) AS count
                    FROM task_events AS event
                    LEFT JOIN agent_tasks AS task ON task.task_id = event.task_id
                    WHERE task.task_id IS NULL
                       OR task.user_subject <> event.user_subject
                """,
                "task_operation_user_mismatch": """
                    SELECT COUNT(*) AS count
                    FROM task_operations AS link
                    LEFT JOIN agent_tasks AS task ON task.task_id = link.task_id
                    WHERE task.task_id IS NULL
                       OR task.user_subject <> link.user_subject
                """,
                "task_interaction_user_mismatch": """
                    SELECT COUNT(*) AS count
                    FROM task_interactions AS link
                    LEFT JOIN agent_tasks AS task ON task.task_id = link.task_id
                    WHERE task.task_id IS NULL
                       OR task.user_subject <> link.user_subject
                """,
                "task_artifact_user_mismatch": """
                    SELECT COUNT(*) AS count
                    FROM task_artifacts AS artifact
                    LEFT JOIN agent_tasks AS task
                      ON task.task_id = artifact.task_id
                    WHERE task.task_id IS NULL
                       OR task.user_subject <> artifact.user_subject
                """,
                "subscription_user_mismatch": """
                    SELECT COUNT(*) AS count
                    FROM task_subscriptions AS subscription
                    LEFT JOIN agent_tasks AS task
                      ON task.task_id = subscription.task_id
                    LEFT JOIN client_endpoints AS endpoint
                      ON endpoint.endpoint_id = subscription.endpoint_id
                    WHERE task.task_id IS NULL OR endpoint.endpoint_id IS NULL
                       OR task.user_subject <> subscription.user_subject
                       OR endpoint.user_subject <> subscription.user_subject
                """,
                "outbox_user_mismatch": """
                    SELECT COUNT(*) AS count
                    FROM notification_outbox AS delivery
                    LEFT JOIN agent_tasks AS task
                      ON task.task_id = NULLIF(delivery.task_id, '')
                    LEFT JOIN client_endpoints AS endpoint
                      ON endpoint.endpoint_id = delivery.endpoint_id
                    WHERE endpoint.endpoint_id IS NULL
                       OR endpoint.user_subject <> delivery.user_subject
                       OR (
                           delivery.task_id <> ''
                           AND (
                               task.task_id IS NULL
                               OR task.user_subject <> delivery.user_subject
                           )
                       )
                """,
                "timeline_user_mismatch": """
                    SELECT COUNT(*) AS count
                    FROM user_timeline AS timeline
                    LEFT JOIN client_endpoints AS endpoint
                      ON endpoint.endpoint_id = timeline.source_endpoint_id
                    LEFT JOIN agent_tasks AS task ON task.task_id = timeline.task_id
                    WHERE (
                        timeline.source_endpoint_id IS NOT NULL
                        AND (
                            endpoint.endpoint_id IS NULL
                            OR endpoint.user_subject <> timeline.user_subject
                        )
                    ) OR (
                        timeline.task_id IS NOT NULL
                        AND (
                            task.task_id IS NULL
                            OR task.user_subject <> timeline.user_subject
                        )
                    )
                """,
                "continuation_binding_mismatch": """
                    SELECT COUNT(*) AS count
                    FROM task_continuations AS continuation
                    LEFT JOIN client_endpoints AS endpoint
                      ON endpoint.endpoint_id = continuation.endpoint_id
                    LEFT JOIN agent_tasks AS selected_task
                      ON selected_task.task_id = continuation.selected_task_id
                    WHERE endpoint.endpoint_id IS NULL
                       OR endpoint.user_subject <> continuation.user_subject
                       OR endpoint.agent_host <> continuation.agent_host
                       OR (
                           continuation.selected_task_id IS NOT NULL
                           AND (
                               selected_task.task_id IS NULL
                               OR selected_task.user_subject <>
                                  continuation.user_subject
                               OR selected_task.agent_host <>
                                  continuation.agent_host
                           )
                       )
                       OR EXISTS (
                           SELECT 1
                           FROM json_each(
                               continuation.candidate_task_ids_json
                           ) AS candidate
                           LEFT JOIN agent_tasks AS candidate_task
                             ON candidate_task.task_id = candidate.value
                           WHERE candidate_task.task_id IS NULL
                              OR candidate_task.user_subject <>
                                 continuation.user_subject
                              OR candidate_task.agent_host <>
                                 continuation.agent_host
                       )
                """,
            }
            if has_identity_tokens:
                violation_queries["endpoint_token_user_mismatch"] = """
                    SELECT COUNT(*) AS count
                    FROM client_endpoints AS endpoint
                    LEFT JOIN mcp_identity_tokens AS token
                      ON token.token_id = endpoint.token_id
                    WHERE endpoint.token_id NOT LIKE 'workspace-account:%'
                      AND (
                          token.token_id IS NULL
                          OR token.user_subject <> endpoint.user_subject
                      )
                """
            if has_workspace_accounts:
                violation_queries["workspace_endpoint_user_mismatch"] = """
                    SELECT COUNT(*) AS count
                    FROM workspace_accounts AS account
                    LEFT JOIN client_endpoints AS endpoint
                      ON endpoint.endpoint_id = account.endpoint_id
                    WHERE account.endpoint_id IS NULL
                       OR endpoint.endpoint_id IS NULL
                       OR endpoint.user_subject <> account.user_subject
                """
            if has_host_dispatches:
                violation_queries["host_dispatch_user_mismatch"] = """
                    SELECT COUNT(*) AS count
                    FROM agent_host_dispatches AS dispatch
                    LEFT JOIN workspace_accounts AS account
                      ON account.account_id = dispatch.account_id
                    LEFT JOIN client_endpoints AS endpoint
                      ON endpoint.endpoint_id = dispatch.origin_endpoint_id
                    WHERE account.account_id IS NULL
                       OR endpoint.endpoint_id IS NULL
                       OR account.user_subject <> dispatch.user_subject
                       OR endpoint.user_subject <> dispatch.user_subject
                """
            violations = {
                name: int(connection.execute(query).fetchone()["count"])
                for name, query in violation_queries.items()
            }
            if has_host_dispatches:
                from agentbridge.workspace.work_log_recovery import verified_local_completion

                missing = connection.execute("""
                    SELECT * FROM agent_host_dispatches
                    WHERE (state IN ('accepted', 'completed') AND accepted_run_id IS NULL)
                       OR (accepted_run_id IS NOT NULL AND accepted_at IS NULL)
                """)
                violations["host_dispatch_acceptance_mismatch"] = sum(
                    not verified_local_completion(connection, dispatch) for dispatch in missing
                )
            totals = connection.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM client_endpoints
                     WHERE state = 'active') AS active_endpoints,
                    (SELECT COUNT(*) FROM agent_tasks
                     WHERE status IN ('active', 'waiting_user', 'running'))
                        AS active_tasks,
                    (SELECT COUNT(*) FROM notification_outbox
                     WHERE state IN ('pending', 'delivering', 'deferred'))
                        AS outstanding_deliveries,
                    (SELECT COUNT(*) FROM notification_outbox
                     WHERE state = 'deferred') AS deferred_deliveries,
                    (SELECT COUNT(*) FROM notification_outbox
                     WHERE state = 'failed') AS failed_deliveries,
                    (SELECT COUNT(*) FROM task_continuations
                     WHERE state IN ('awaiting_selection', 'selected')
                       AND expires_at > ?)
                        AS active_task_continuations,
                    (SELECT COUNT(*) FROM task_artifacts
                     WHERE state = 'ready'
                       AND datetime(expires_at) > datetime('now'))
                        AS ready_artifacts,
                    (SELECT COUNT(*) FROM task_artifacts
                     WHERE state = 'expired'
                        OR datetime(expires_at) <= datetime('now'))
                        AS expired_artifacts,
                    (SELECT COUNT(*) FROM user_timeline) AS timeline_entries
                """,
                (now,),
            ).fetchone()
            host_dispatch_totals = {
                "active_host_dispatches": 0,
                "waiting_host_dispatches": 0,
                "acceptance_unknown_dispatches": 0,
            }
            if has_host_dispatches:
                row = connection.execute(
                    """
                    SELECT
                        SUM(CASE WHEN state IN (
                            'queued', 'waiting_host', 'dispatching',
                            'reconciling_acceptance', 'accepted'
                        ) THEN 1 ELSE 0 END) AS active_count,
                        SUM(CASE WHEN state = 'waiting_host'
                            THEN 1 ELSE 0 END) AS waiting_count,
                        SUM(CASE WHEN state = 'acceptance_unknown'
                            THEN 1 ELSE 0 END) AS unknown_count
                    FROM agent_host_dispatches
                    """
                ).fetchone()
                host_dispatch_totals = {
                    "active_host_dispatches": int(row["active_count"] or 0),
                    "waiting_host_dispatches": int(row["waiting_count"] or 0),
                    "acceptance_unknown_dispatches": int(
                        row["unknown_count"] or 0
                    ),
                }
        finally:
            connection.close()

        violation_count = sum(violations.values())
        return {
            "generated_at": _utc_now(),
            "summary": {
                "users": len(user_records),
                "active_endpoints": int(totals["active_endpoints"]),
                "active_tasks": int(totals["active_tasks"]),
                "outstanding_deliveries": int(totals["outstanding_deliveries"]),
                "deferred_deliveries": int(totals["deferred_deliveries"]),
                "failed_deliveries": int(totals["failed_deliveries"]),
                "active_task_continuations": int(
                    totals["active_task_continuations"]
                ),
                "ready_artifacts": int(totals["ready_artifacts"]),
                "expired_artifacts": int(totals["expired_artifacts"]),
                "timeline_entries": int(totals["timeline_entries"]),
                **host_dispatch_totals,
                "isolation_violation_count": violation_count,
            },
            "users": user_records,
            "isolation": {
                "passed": violation_count == 0,
                "violations": violations,
            },
        }

    def list_user_events(
        self,
        *,
        user_subject: str,
        after_event_id: str | None = None,
        task_scope=None,
        limit: int = 100,
    ) -> list[dict]:
        limit = min(max(int(limit), 1), 500)
        with self._connect() as connection:
            parameters: list[Any] = [user_subject]
            query = "SELECT * FROM task_events WHERE user_subject = ?"
            if task_scope is not None:
                task_filter, args = _workspace_task_scope(task_scope)
                query += (" AND EXISTS (SELECT 1 FROM agent_tasks WHERE agent_tasks.task_id=task_events.task_id "
                          "AND agent_tasks.user_subject=task_events.user_subject" + task_filter + ")")
                parameters.extend(args)
            if after_event_id:
                if after_event_id.startswith("time:"):
                    cursor_time = after_event_id.removeprefix("time:")
                    try:
                        parsed = datetime.fromisoformat(cursor_time)
                    except ValueError as exc:
                        raise TaskNotFound(
                            f"task event cursor is invalid: {after_event_id}"
                        ) from exc
                    if parsed.tzinfo is None:
                        raise TaskNotFound(
                            f"task event cursor is invalid: {after_event_id}"
                        )
                    query += " AND created_at > ?"
                    parameters.append(parsed.isoformat())
                else:
                    cursor = connection.execute(
                        """
                        SELECT created_at, rowid FROM task_events
                        WHERE event_id = ? AND user_subject = ?
                        """,
                        (after_event_id, user_subject),
                    ).fetchone()
                    if cursor is None:
                        raise TaskNotFound(
                            f"task event not found: {after_event_id}"
                        )
                    query += (
                        " AND (created_at > ? OR "
                        "(created_at = ? AND rowid > ?))"
                    )
                    parameters.extend(
                        [
                            cursor["created_at"],
                            cursor["created_at"],
                            cursor["rowid"],
                        ]
                    )
            query += " ORDER BY created_at, rowid LIMIT ?"
            parameters.append(limit)
            rows = connection.execute(query, parameters).fetchall()
        return [_event_from_row(row) for row in rows]

    def latest_user_event_id(self, *, user_subject: str, task_scope=None) -> str | None:
        task_filter, args = _workspace_task_scope(task_scope)
        visible = (" AND EXISTS (SELECT 1 FROM agent_tasks WHERE agent_tasks.task_id=task_events.task_id "
                   "AND agent_tasks.user_subject=task_events.user_subject" + task_filter + ")") if task_scope is not None else ""
        with self._connect() as connection:
            row = connection.execute(
                f"""
                SELECT event_id FROM task_events
                WHERE user_subject = ?{visible}
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (user_subject, *args),
            ).fetchone()
        return str(row["event_id"]) if row is not None else None

    def current_user_event_cursor(self, *, user_subject: str, task_scope=None) -> str:
        return (
            self.latest_user_event_id(user_subject=user_subject, task_scope=task_scope)
            or f"time:{_utc_now()}"
        )

    def list_events(
        self,
        *,
        task_id: str,
        user_subject: str,
        limit: int = 100,
    ) -> list[dict]:
        limit = min(max(int(limit), 1), 500)
        with self._connect() as connection:
            self._select_owned_task(connection, task_id, user_subject)
            rows = connection.execute(
                """
                SELECT event.*, timeline.sequence
                FROM task_events AS event
                LEFT JOIN user_timeline AS timeline
                  ON timeline.entry_id = event.event_id
                WHERE event.task_id = ? AND event.user_subject = ?
                ORDER BY COALESCE(timeline.sequence, 0), event.created_at,
                         event.rowid
                LIMIT ?
                """,
                (task_id, user_subject, limit),
            ).fetchall()
        return [_event_from_row(row) for row in rows]

    def list_outbox(
        self,
        *,
        user_subject: str,
        endpoint_id: str | None = None,
        limit: int = 100,
        newest_first: bool = False,
    ) -> list[dict]:
        limit = min(max(int(limit), 1), 500)
        query = "SELECT * FROM notification_outbox WHERE user_subject = ?"
        parameters: list[Any] = [user_subject]
        if endpoint_id:
            query += " AND endpoint_id = ?"
            parameters.append(endpoint_id)
        direction = "DESC" if newest_first else "ASC"
        query += f" ORDER BY created_at {direction}, rowid {direction} LIMIT ?"
        parameters.append(limit)
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [_outbox_from_row(row) for row in rows]

    def claim_outbox(
        self,
        *,
        user_subject: str,
        endpoint_id: str,
        limit: int = 10,
        lease_seconds: int = 30,
        host_instance_id: str | None = None,
        include_workspace_chat: bool = False,
        include_business_watch: bool = False,
        include_task_files: bool = False,
        include_oa_digest: bool = False,
        include_workspace_result_views: bool = False,
        quiet_pairing_ref: str | None = None,
        quiet_token_id: str | None = None,
        audit_quiet: Callable[[sqlite3.Connection, sqlite3.Row, sqlite3.Row], None] | None = None,
        pairing_token_id: str | None = None,
        pairing_protocol: int | None = None,
    ) -> list[dict]:
        if quiet_pairing_ref is not None and audit_quiet is None:
            raise ValueError("A quiet claim requires its transactional delivery audit")
        limit = min(max(int(limit), 1), 100)
        lease_seconds = min(max(int(lease_seconds), 5), 300)
        now = _utc_now()
        lease_until = _utc_after(lease_seconds)
        with self._connect() as connection:
            endpoint = self._select_endpoint(connection, endpoint_id)
            if (
                endpoint["user_subject"] != user_subject
                or endpoint["state"] != "active"
            ):
                raise TaskNotFound("client endpoint not found")
            if host_instance_id and endpoint_instances(connection, user_subject).get(endpoint_id) != instance_key(
                    endpoint["agent_host"], host_instance_id):
                raise TaskNotFound("client endpoint does not belong to this host instance")
            # Old Telegram consumers cannot interpret newer payloads. Apply their negotiated
            # types before both the cheap pending probe and the durable lease reservation.
            consumer_clause = ""
            consumer_params = []
            if not include_workspace_result_views or endpoint["agent_host"] != "pi":
                consumer_clause += " AND payload_type <> 'workspace_result_view'"
            if endpoint["agent_host"] in PRIVATE_BOT_HOSTS:
                if not include_task_files:
                    consumer_clause += " AND json_type(payload_json, '$.artifactPairProof') IS NULL"
                if not include_business_watch:
                    consumer_clause += " AND json_type(payload_json, '$.watchPairProof') IS NULL"
                if not include_oa_digest:
                    consumer_clause += " AND json_extract(payload_json, '$.mirrorKind') IS NOT ?"
                    consumer_params.append(private_bot_digest_kind(endpoint["agent_host"]))
                if not include_workspace_chat:
                    # Original-task events, explicitly supported daily reports and watch events
                    # remain independent of ordinary cross-endpoint Workspace mirroring.
                    consumer_clause += """ AND (
                        (payload_type <> 'timeline_message' AND EXISTS (
                             SELECT 1 FROM agent_tasks t WHERE t.task_id=notification_outbox.task_id
                             AND t.origin_endpoint_id=notification_outbox.endpoint_id))
                        OR payload_type='workspace_result_view'
                        OR json_extract(payload_json, '$.mirrorKind')=?
                        OR json_type(payload_json, '$.watchPairProof')='text')"""
                    consumer_params.append(private_bot_digest_kind(endpoint["agent_host"]))
            candidate = connection.execute(
                f"""
                SELECT 1 FROM notification_outbox
                WHERE user_subject = ? AND endpoint_id = ?
                  AND (
                    (
                      attempt_count < 5
                      AND (
                        state IN ('pending', 'delivering')
                        AND next_attempt_at <= ?
                      )
                    )
                    OR (
                      state = 'delivering'
                      AND attempt_count >= 5
                      AND next_attempt_at <= ?
                    )
                  )
                {consumer_clause}
                LIMIT 1
                """,
                (user_subject, endpoint_id, now, now, *consumer_params),
            ).fetchone()
            if candidate is None:
                return []

            connection.execute("BEGIN IMMEDIATE")
            endpoint = self._select_endpoint(connection, endpoint_id)
            if (
                endpoint["user_subject"] != user_subject
                or endpoint["state"] != "active"
            ):
                raise TaskNotFound("client endpoint not found")
            ownership = endpoint_instances(connection, user_subject)
            destination = ownership.get(endpoint_id)
            if host_instance_id and destination != instance_key(endpoint["agent_host"], host_instance_id):
                raise TaskNotFound("client endpoint does not belong to this host instance")
            if destination and endpoint["agent_host"] == "nanobot" and endpoint["client_type"] == "telegram":
                from agentbridge.workspace.telegram_pair_migration import permits_delivery
                if not permits_delivery(connection, "nanobot", user_subject, destination[1],
                                        endpoint["endpoint_key"], pairing_token_id, pairing_protocol):
                    return []
            predicate, parameters = _delivery_scope(connection, ownership, endpoint)
            # A lost lease after the host received watch text is ambiguous.
            # Do not issue a second send. Unopened claims remain recoverable.
            connection.execute("""
                UPDATE notification_outbox SET state='failed', updated_at=?,
                    payload_json=json_set(payload_json,'$.watchOutcome','delivery_unknown')
                WHERE user_subject=? AND endpoint_id=? AND state='delivering' AND next_attempt_at<=?
                    AND payload_type='task_event'
                    AND json_extract(payload_json,'$.eventType') IN ('business_watch.changed','business_watch.completed')
                    AND json_extract(payload_json,'$.watchDispatchAttempt')=attempt_count
                """, (now, user_subject, endpoint_id, now))
            connection.execute(f"""
                UPDATE notification_outbox AS d SET state='failed', updated_at=?
                WHERE d.user_subject=? AND d.endpoint_id=? AND d.state IN ('pending','deferred','delivering')
                    AND NOT (({predicate}) IS TRUE)
                """, (now, user_subject, endpoint_id, *parameters))
            connection.execute(
                """
                UPDATE notification_outbox
                SET state = 'failed', updated_at = ?
                WHERE user_subject = ? AND endpoint_id = ?
                  AND state = 'delivering'
                  AND attempt_count >= 5
                  AND next_attempt_at <= ?
                """,
                (now, user_subject, endpoint_id, now),
            )
            rows = connection.execute(
                f"""
                SELECT * FROM notification_outbox
                WHERE user_subject = ? AND endpoint_id = ?
                  AND attempt_count < 5
                  AND (
                    state IN ('pending', 'delivering')
                    AND next_attempt_at <= ?
                  )
                {consumer_clause}
                ORDER BY created_at, rowid
                LIMIT ?
                """,
                (user_subject, endpoint_id, now, *consumer_params, limit),
            ).fetchall()
            quiet = set()
            if quiet_pairing_ref is not None:
                from agentbridge.core.pi_quiet_notifications import quiet_claims
                quiet = quiet_claims(connection, rows, endpoint=endpoint, ownership=ownership, subject=user_subject,
                    instance=host_instance_id, token_id=quiet_token_id, pairing_ref=quiet_pairing_ref)
            claimed = []
            for row in rows:
                silent = row["delivery_id"] in quiet
                cursor = connection.execute(
                    """
                    UPDATE notification_outbox
                    SET state = ?, acknowledged_at = ?,
                        attempt_count = attempt_count + 1,
                        next_attempt_at = ?, updated_at = ?
                    WHERE delivery_id = ? AND attempt_count = ?
                      AND attempt_count < 5
                      AND (
                        state IN ('pending', 'delivering')
                        AND next_attempt_at <= ?
                      )
                    """,
                    ("acknowledged" if silent else "delivering", now if silent else row["acknowledged_at"], lease_until,
                     now, row["delivery_id"], row["attempt_count"], now),
                )
                if cursor.rowcount == 1:
                    updated = connection.execute(
                        "SELECT * FROM notification_outbox WHERE delivery_id = ?", (row["delivery_id"],)
                    ).fetchone()
                    if silent:
                        audit_quiet(connection, updated, endpoint)
                    claimed.append(updated)
        return [_outbox_from_row(row) for row in claimed]

    def notification_route_allowed(self, *, user_subject, endpoint_id, delivery_id, host_instance_id=None):
        with self._connect() as db:
            db.execute("BEGIN")
            endpoint = self._select_endpoint(db, endpoint_id)
            ownership = endpoint_instances(db, user_subject)
            if (endpoint["state"] != "active" or endpoint["user_subject"] != user_subject or
                    (host_instance_id and ownership.get(endpoint_id) != instance_key(endpoint["agent_host"], host_instance_id))):
                return False
            predicate, parameters = _delivery_scope(db, ownership, endpoint)
            return db.execute(f"""SELECT 1 FROM notification_outbox d
                WHERE delivery_id=? AND user_subject=? AND endpoint_id=? AND ({predicate})""",
                (delivery_id, user_subject, endpoint_id, *parameters)).fetchone() is not None

    def acknowledge_outbox(
        self,
        *,
        user_subject: str,
        endpoint_id: str,
        delivery_id: str,
        succeeded: bool,
        retry_after_seconds: int = 5,
        defer_until_activity: bool = False,
        expected_attempt_count: int | None = None,
        terminal_failure: bool = False,
        service_message_id: int | None = None,
        watch_ack: str | None = None,
    ) -> dict:
        if expected_attempt_count is not None and (type(expected_attempt_count) is not int or not 1 <= expected_attempt_count <= 5):
            raise ValueError("notification attempt count is invalid")
        if succeeded and defer_until_activity:
            raise ValueError(
                "successful delivery cannot be deferred until endpoint activity"
            )
        retry_after_seconds = min(max(int(retry_after_seconds), 1), 300)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            now = _utc_now()
            row = connection.execute(
                """
                SELECT * FROM notification_outbox
                WHERE delivery_id = ? AND user_subject = ? AND endpoint_id = ?
                """,
                (delivery_id, user_subject, endpoint_id),
            ).fetchone()
            if row is None:
                raise TaskNotFound("notification delivery not found")
            if expected_attempt_count is not None and (
                row["state"] != "delivering" or row["attempt_count"] != expected_attempt_count
                or datetime.fromisoformat(row["next_attempt_at"]) <= datetime.fromisoformat(now)
            ):
                # A delayed worker never acknowledges, defers or reschedules
                # the lease now owned by another attempt. Legacy callers keep
                # their existing behavior when no attempt fence is supplied.
                return _outbox_from_row(row)
            if watch_ack is not None:
                issued = json.loads(row["payload_json"]).get("watchDispatchAttempt") == expected_attempt_count
                if succeeded and not issued:
                    # A no-op after revocation is not a confirmed delivery.
                    succeeded, watch_ack = False, "revoked"
                if watch_ack == "legacy":
                    watch_ack = ("sent" if succeeded else "not_sent" if defer_until_activity or not issued
                                 else "delivery_unknown")
                terminal_failure = watch_ack in ("revoked", "delivery_unknown")
                connection.execute("""UPDATE notification_outbox
                    SET payload_json=json_set(payload_json,'$.watchOutcome',?) WHERE delivery_id=?""",
                    (watch_ack, delivery_id))
            if succeeded:
                connection.execute(
                    """
                    UPDATE notification_outbox
                    SET state = 'acknowledged', updated_at = ?,
                        acknowledged_at = ?
                    WHERE delivery_id = ?
                    """,
                    (now, now, delivery_id),
                )
                if service_message_id is not None and expected_attempt_count is not None:
                    from .service_events import record_receipt
                    record_receipt(connection, delivery_id, service_message_id, expected_attempt_count)
            elif defer_until_activity:
                connection.execute(
                    """
                    UPDATE notification_outbox
                    SET state = 'deferred', next_attempt_at = ?, updated_at = ?,
                        acknowledged_at = NULL
                    WHERE delivery_id = ?
                    """,
                    (now, now, delivery_id),
                )
            elif terminal_failure or int(row["attempt_count"]) >= 5:
                connection.execute(
                    """
                    UPDATE notification_outbox
                    SET state = 'failed', updated_at = ?,
                        acknowledged_at = NULL
                    WHERE delivery_id = ?
                    """,
                    (now, delivery_id),
                )
            else:
                connection.execute(
                    """
                    UPDATE notification_outbox
                    SET state = 'pending', next_attempt_at = ?, updated_at = ?,
                        acknowledged_at = NULL
                    WHERE delivery_id = ?
                    """,
                    (_utc_after(retry_after_seconds), now, delivery_id),
                )
            updated = connection.execute(
                """
                SELECT * FROM notification_outbox WHERE delivery_id = ?
                """,
                (delivery_id,),
            ).fetchone()
        return _outbox_from_row(updated)

    def reactivate_deferred_outbox(
        self,
        *,
        user_subject: str,
        endpoint_id: str,
        delay_seconds: int = 5,
    ) -> int:
        delay_seconds = min(max(int(delay_seconds), 0), 300)
        now = _utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            endpoint = self._select_endpoint(connection, endpoint_id)
            if (
                endpoint["user_subject"] != user_subject
                or endpoint["state"] != "active"
            ):
                raise TaskNotFound("client endpoint not found")
            # Missed chat synchronization remains readable in the timeline.
            # An inbound WeChat query must not replay a backlog of old chats.
            if str(endpoint["client_type"]).lower() in {
                "openclaw-weixin", "wechat", "weixin"
            }:
                connection.execute(
                    """
                    UPDATE notification_outbox
                    SET state = 'archived', updated_at = ?
                    WHERE user_subject = ? AND endpoint_id = ?
                      AND state = 'deferred' AND payload_type = 'timeline_message'
                    """,
                    (now, user_subject, endpoint_id),
                )
                # Closed tasks are still available in Task Hub. Do not replay
                # obsolete status notices when a new conversation starts.
                statuses = sorted(TERMINAL_TASK_STATUSES)
                placeholders = ",".join("?" for _ in statuses)
                connection.execute(
                    f"""
                    UPDATE notification_outbox
                    SET state = 'archived', updated_at = ?
                    WHERE user_subject = ? AND endpoint_id = ?
                      AND state = 'deferred' AND payload_type = 'task_event'
                      AND json_extract(payload_json, '$.eventType') IN
                        ('task.operation.failed', 'task.operation.succeeded',
                         'task.completed', 'task.canceled', 'plan.completed')
                      AND task_id IN (
                        SELECT task_id FROM agent_tasks
                        WHERE user_subject = ? AND status IN ({placeholders})
                      )
                    """,
                    (now, user_subject, endpoint_id, user_subject, *statuses),
                )
            cursor = connection.execute(
                """
                UPDATE notification_outbox
                SET state = 'pending', attempt_count = 0,
                    next_attempt_at = ?, updated_at = ?,
                    acknowledged_at = NULL
                WHERE user_subject = ? AND endpoint_id = ?
                  AND state = 'deferred'
                """,
                (
                    _utc_after(delay_seconds),
                    now,
                    user_subject,
                    endpoint_id,
                ),
            )
        return int(cursor.rowcount)

    def get_delivery(self, delivery_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM notification_outbox WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
        if row is None:
            raise TaskNotFound("notification delivery not found")
        return _outbox_from_row(row)

    def requeue_delivery(self, delivery_id: str) -> dict[str, Any]:
        now = _utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM notification_outbox WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
            if row is None:
                raise TaskNotFound("notification delivery not found")
            if row["state"] not in {"failed", "deferred", "archived"}:
                raise TaskIntegrityError(
                    "only failed, deferred, or archived delivery can be requeued"
                )
            connection.execute(
                """
                UPDATE notification_outbox
                SET state = 'pending', attempt_count = 0,
                    next_attempt_at = ?, updated_at = ?, acknowledged_at = NULL
                WHERE delivery_id = ?
                """,
                (now, now, delivery_id),
            )
            updated = connection.execute(
                "SELECT * FROM notification_outbox WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
        return _outbox_from_row(updated)

    def archive_delivery(self, delivery_id: str) -> dict[str, Any]:
        now = _utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM notification_outbox WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
            if row is None:
                raise TaskNotFound("notification delivery not found")
            if row["state"] not in {"failed", "acknowledged"}:
                raise TaskIntegrityError(
                    "only failed or acknowledged delivery can be archived"
                )
            connection.execute(
                """
                UPDATE notification_outbox
                SET state = 'archived', updated_at = ?
                WHERE delivery_id = ?
                """,
                (now, delivery_id),
            )
            updated = connection.execute(
                "SELECT * FROM notification_outbox WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
        return _outbox_from_row(updated)

    def _subscribe_companion_endpoints(
        self,
        connection: sqlite3.Connection,
        *,
        task_id: str,
        user_subject: str,
        created_at: str,
    ) -> None:
        if managed(connection, user_subject, task_id):
            return
        task_row = connection.execute(
            "SELECT origin_endpoint_id, agent_host FROM agent_tasks WHERE task_id = ? AND user_subject = ?",
            (task_id, user_subject),
        ).fetchone()
        ownership = endpoint_instances(connection, user_subject) if task_row else {}
        if task_row and task_row["agent_host"] in PRIVATE_BOT_HOSTS:
            scope = ownership.get(task_row["origin_endpoint_id"])
            if scope and scope[0] in PRIVATE_BOT_HOSTS:
                from agentbridge.workspace.telegram_pilot_links import mirror_binding, mirror_destinations
                binding = mirror_binding(connection, user_subject, scope[1], ownership)
                if binding and binding["endpoint_id"] == task_row["origin_endpoint_id"]:
                    if mirror_destinations(connection, self, user_subject, binding):
                        ownership = endpoint_instances(connection, user_subject)
        endpoints = connection.execute(
            """
            SELECT e.endpoint_id, e.client_type, e.capabilities_json, e.account_id, e.external_subject,
                   t.origin_endpoint_id, e.agent_host
            FROM client_endpoints e JOIN agent_tasks t ON t.user_subject = e.user_subject
            WHERE t.task_id = ? AND t.user_subject = ? AND e.state = 'active'
              AND t.agent_host = e.agent_host
            """,
            (task_id, user_subject),
        ).fetchall()
        for endpoint in endpoints:
            scope = ownership.get(endpoint["origin_endpoint_id"])
            standalone_origin = (scope is None and endpoint["agent_host"] not in {"openclaw", *PRIVATE_BOT_HOSTS}
                                 and endpoint["endpoint_id"] == endpoint["origin_endpoint_id"])
            if not standalone_origin and (scope is None or ownership.get(endpoint["endpoint_id"]) != scope):
                continue
            if _is_pull_based_endpoint(endpoint):
                continue
            if (
                endpoint["agent_host"] in PRIVATE_BOT_HOSTS
                and endpoint["endpoint_id"] != endpoint["origin_endpoint_id"]
            ):
                if str(endpoint["client_type"] or "").lower() != "telegram" or not scope:
                    continue
                from agentbridge.workspace.telegram_pilot_links import mirror_binding, mirror_sender_ids
                binding = mirror_binding(connection, user_subject, scope[1], ownership)
                if (
                    not binding
                    or binding["endpoint_id"] != endpoint["origin_endpoint_id"]
                    or endpoint["account_id"] != binding["bot"]
                    or mirror_sender_ids(connection, user_subject, binding) != [endpoint["external_subject"]]
                ):
                    continue
            capabilities = set(json.loads(endpoint["capabilities_json"]))
            if not capabilities.intersection(
                {
                    "direct_status",
                    "trusted_interaction",
                    "workspace.task.read",
                }
            ):
                continue
            connection.execute(
                """
                INSERT INTO task_subscriptions (
                    subscription_id, task_id, endpoint_id, user_subject,
                    event_filters_json, state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)
                ON CONFLICT(task_id, endpoint_id) DO UPDATE SET
                    event_filters_json = excluded.event_filters_json,
                    state = 'active',
                    updated_at = excluded.updated_at
                """,
                (
                    str(uuid4()),
                    task_id,
                    endpoint["endpoint_id"],
                    user_subject,
                    _canonical_json(
                        [
                            "task.created",
                            "task.operation.linked",
                            "task.operation.running",
                            "task.interaction.waiting",
                            "task.interaction.completed",
                            "task.interaction.expired",
                            "task.interaction.failed",
                            "task.interaction.superseded",
                            "task.canceled",
                            "task.artifact.ready",
                            "task.completed",
                            "task.operation.succeeded",
                            "task.operation.failed",
                            "task.failed",
                            "task.operation.outcome_unknown",
                            "plan.result.ready",
                            "plan.step.waiting",
                            "plan.authorization.waiting",
                            "plan.completed",
                            "plan.canceled",
                            "plan.step.failed",
                            "plan.outcome_unknown",
                        ]
                    ),
                    created_at,
                    created_at,
                ),
            )

    def _append_event(
        self,
        connection: sqlite3.Connection,
        *,
        task_id: str,
        user_subject: str,
        event_type: str,
        payload: dict[str, Any],
        causation_ref: str | None,
        created_at: str,
        watch_pair_proofs: dict[str, str] | None = None,
        companion_closure_only: bool = False,
    ) -> str:
        event_id = str(uuid4())
        payload_json = _canonical_json(payload)
        connection.execute(
            """
            INSERT INTO task_events (
                event_id, task_id, user_subject, event_type, payload_json,
                causation_ref, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                task_id,
                user_subject,
                event_type,
                payload_json,
                causation_ref,
                created_at,
            ),
        )
        # Shared cards may reach only the original, currently paired destination.
        # Keep them out of the private timeline and subscription outbox.
        if managed(connection, user_subject, task_id):
            from . import conversation_notifications
            conversation_notifications.publish(connection, task_id, event_id, event_type, payload, created_at)
            mark_transaction_change(connection, user_subject=user_subject)
            return event_id
        connection.execute(
            """
            INSERT OR IGNORE INTO user_timeline (
                entry_id, user_subject, entry_type, dedupe_key,
                source_endpoint_id, task_id, role, text,
                payload_json, created_at
            ) VALUES (?, ?, 'task_event', ?, NULL, ?, NULL, NULL, ?, ?)
            """,
            (
                event_id,
                user_subject,
                f"task-event:{event_id}",
                task_id,
                _canonical_json(
                    {
                        "eventId": event_id,
                        "eventType": event_type,
                        "payload": payload,
                    }
                ),
                created_at,
            ),
        )
        subscriptions = connection.execute(
            """
            SELECT * FROM task_subscriptions
            WHERE task_id = ? AND user_subject = ? AND state = 'active'
            """,
            (task_id, user_subject),
        ).fetchall()
        ownership = endpoint_instances(connection, user_subject) if subscriptions else {}
        task_source = connection.execute(
            """SELECT t.origin_endpoint_id,t.agent_host,t.created_at FROM agent_tasks t JOIN client_endpoints e
               ON e.endpoint_id=t.origin_endpoint_id AND e.user_subject=t.user_subject AND e.agent_host=t.agent_host
               WHERE t.task_id=? AND t.user_subject=? AND e.state='active'""",
            (task_id, user_subject),
        ).fetchone()
        origin_scope = ownership.get(task_source[0]) if task_source else None
        for subscription in subscriptions:
            watch_proof = (watch_pair_proofs or {}).get(subscription["endpoint_id"])
            standalone_origin = (task_source and not origin_scope and task_source[1] not in {"openclaw", *PRIVATE_BOT_HOSTS}
                                 and subscription["endpoint_id"] == task_source[0])
            if not watch_proof and not standalone_origin and (not origin_scope or origin_scope[0] != task_source[1]
                    or ownership.get(subscription["endpoint_id"]) != origin_scope):
                continue
            filters = json.loads(subscription["event_filters_json"])
            if "*" not in filters and event_type not in filters:
                continue
            envelope = {"eventId": event_id, "taskId": task_id, "eventType": event_type, "payload": payload}
            if origin_scope and origin_scope[0] == "nanobot":
                from agentbridge.workspace.telegram_pair_migration import grant_generation
                endpoint = self._select_endpoint(connection, subscription["endpoint_id"])
                if endpoint["client_type"] == "telegram":
                    grant = grant_generation(connection, user_subject, origin_scope[1], endpoint["account_id"], endpoint["external_subject"])
                    if grant and datetime.fromisoformat(task_source["created_at"]).timestamp() > grant["confirmed_at"]:
                        envelope["pairGeneration"] = grant["generation"]
            if watch_proof:
                envelope["watchPairProof"] = watch_proof
            if (event_type == "task.artifact.ready" and origin_scope and origin_scope[0] in PRIVATE_BOT_HOSTS
                    and subscription["endpoint_id"] == task_source[0]):
                from agentbridge.core.telegram_artifacts import ARTIFACT_TYPES, origin_pair_proof
                if payload.get("artifactType") in ARTIFACT_TYPES:
                    source_endpoint = self._select_endpoint(connection, task_source[0])
                    proof = origin_pair_proof(connection, user_subject, source_endpoint, ownership)
                    if proof:
                        envelope["artifactPairProof"] = proof
            if not watch_proof and telegram_notification_delivery.enqueue(connection, subject=user_subject,
                    source=task_source[0], endpoint=subscription["endpoint_id"], event=envelope,
                    ownership=ownership, created_at=created_at):
                continue
            if companion_closure_only:
                continue
            connection.execute(
                """
                INSERT OR IGNORE INTO notification_outbox (
                    delivery_id, event_id, task_id, endpoint_id, user_subject,
                    payload_type, payload_json, state, attempt_count,
                    next_attempt_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'task_event', ?, 'pending', 0, ?, ?, ?)
                """,
                (
                    str(uuid4()),
                    event_id,
                    task_id,
                    subscription["endpoint_id"],
                    user_subject,
                    _canonical_json(envelope),
                    created_at,
                    created_at,
                    created_at,
                ),
            )
        if not companion_closure_only and event_type in {"task.completed", "task.failed", "task.operation.succeeded",
                          "task.operation.failed", "task.operation.outcome_unknown","task.canceled"}:
            workspace_query_delivery.project(connection, self._select_owned_task(connection, task_id, user_subject))
        mark_transaction_change(connection, user_subject=user_subject)
        return event_id

    def _enqueue_timeline_message(
        self,
        connection: sqlite3.Connection,
        *,
        entry: sqlite3.Row | dict[str, Any],
        source_endpoint_id: str,
        notify_source: bool = False,
        target_endpoint_id: str | None = None,
        target_endpoint_binding: str | None = None,
        timeline_visible: bool = True,
        workspace_chat: bool = False,
    ) -> None:
        if target_endpoint_binding is not None and target_endpoint_id is None:
            raise ValueError("target binding requires an exact endpoint")
        if not timeline_visible and not target_endpoint_binding:
            raise ValueError("a private notification requires an exact bound endpoint")
        mark_transaction_change(
            connection, user_subject=entry["user_subject"],
            topics=("timeline", "notifications") if timeline_visible else ("notifications",),
        )
        ownership = None
        if workspace_chat and timeline_visible and not target_endpoint_id and not notify_source:
            ownership = endpoint_instances(connection, entry["user_subject"])
            scope = ownership.get(source_endpoint_id)
            if scope and scope[0] in PRIVATE_BOT_HOSTS:
                self._enqueue_private_bot_chat(connection, entry, ownership, scope)
                return
        source = connection.execute(
            """
            SELECT endpoint_id, client_type, label
            FROM client_endpoints
            WHERE endpoint_id = ?
            """,
            (source_endpoint_id,),
        ).fetchone()
        endpoints = connection.execute(
            """
            SELECT endpoint_id, client_type, capabilities_json
            FROM client_endpoints
            WHERE user_subject = ? AND state = 'active'
              AND (endpoint_id != ? OR ?)
              AND (? IS NULL OR endpoint_id = ?)
            """,
            (entry["user_subject"], source_endpoint_id, notify_source,
             target_endpoint_id, target_endpoint_id),
        ).fetchall()
        entry_payload = json.loads(entry["payload_json"] or "{}")
        mirrored_text = entry["text"]
        truncated = len(mirrored_text) > TIMELINE_TEXT_MAX_CHARACTERS
        if truncated:
            notice = "\n\n（回复较长，此处仅显示部分内容；完整回复请回 Workspace 查看。）"
            mirrored_text = mirrored_text[:TIMELINE_TEXT_MAX_CHARACTERS - len(notice)] + notice
        payload = _canonical_json(
            {
                "entryId": entry["entry_id"],
                "sequence": entry["sequence"],
                "role": entry["role"],
                "text": mirrored_text,
                **({"textTruncated": True, "originalTextLength": len(entry["text"])} if truncated else {}),
                "attachments": list(entry_payload.get("attachments") or []),
                "createdAt": entry["created_at"],
                **({"targetEndpointBinding": target_endpoint_binding} if target_endpoint_binding is not None else {}),
                "source": {
                    "endpointId": source_endpoint_id,
                    "clientType": source["client_type"] if source else "unknown",
                    "label": source["label"] if source else None,
                },
            }
        )
        if ownership is None:
            ownership = endpoint_instances(connection, entry["user_subject"]) if endpoints else {}
        origin_scope = ownership.get(source_endpoint_id)
        if origin_scope is None or origin_scope[0] in PRIVATE_BOT_HOSTS:
            return
        for endpoint in endpoints:
            if ownership.get(endpoint["endpoint_id"]) != origin_scope:
                continue
            capabilities = set(json.loads(endpoint["capabilities_json"]))
            if endpoint["client_type"] in {"web", "webchat"}:
                continue
            if not capabilities.intersection(
                {"direct_status", "timeline_message"}
            ):
                continue
            connection.execute(
                """
                INSERT OR IGNORE INTO notification_outbox (
                    delivery_id, event_id, task_id, endpoint_id, user_subject,
                    payload_type, payload_json, state, attempt_count,
                    next_attempt_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'timeline_message', ?,
                          'pending', 0, ?, ?, ?)
                """,
                (
                    str(uuid4()),
                    entry["entry_id"],
                    entry["task_id"] or "",
                    endpoint["endpoint_id"],
                    entry["user_subject"],
                    payload,
                    entry["created_at"],
                    entry["created_at"],
                    entry["created_at"],
                ),
            )

    def _enqueue_private_bot_chat(self, db, entry, ownership, scope):
        from agentbridge.core.chat_mirror import public_mirror_text
        from agentbridge.workspace.telegram_pilot_links import mirror_binding, mirror_destinations

        host, instance = scope
        mirror_kind = private_bot_chat_kind(host)
        role, subject, source = entry["role"], entry["user_subject"], entry["source_endpoint_id"]
        metadata = json.loads(entry["payload_json"])
        quick_question = role == "user" and entry["dedupe_key"].startswith("message:workspace:quick-query:user:")
        if (role not in {"user", "assistant"} or entry["task_id"] or set(metadata) - {"attachments"}
                or metadata.get("attachments")
                or not (entry["dedupe_key"].startswith(f"message:workspace:{role}:") or quick_question)):
            return
        text = public_mirror_text(entry["text"])
        if not text or text != entry["text"]:
            return
        binding = mirror_binding(db, subject, instance, ownership)
        if not binding or binding["endpoint_id"] != source:
            return
        if quick_question and not workspace_query_delivery.registered(db, subject, host, scope, None):
            return
        if role == "assistant":
            # Require the original admitted plain question and keep private interactions
            # on their original endpoint. A verified OA read can finish after a login card.
            run_id = entry["dedupe_key"].removeprefix("message:workspace:assistant:")
            original = db.execute("""SELECT u.entry_id, d.conversation_ref, d.dispatch_id,
                (EXISTS (SELECT 1 FROM agent_host_dispatch_events e
                  WHERE e.dispatch_id=d.dispatch_id AND e.event_name='host_progress'
                    AND json_extract(e.payload_json,'$.kind')='private_interaction')
                OR (d.agent_host='pi' AND EXISTS (SELECT 1 FROM agent_tasks t
                  JOIN task_interactions c ON c.task_id=t.task_id AND c.user_subject=t.user_subject
                  WHERE t.user_subject=d.user_subject AND t.agent_host=d.agent_host
                    AND t.host_task_key=d.accepted_run_id AND t.origin_endpoint_id=d.origin_endpoint_id
                    AND t.active_conversation_ref=d.conversation_ref))) AS had_card
                FROM agent_host_dispatches d JOIN user_timeline u
                ON u.user_subject=d.user_subject AND u.dedupe_key='message:'||d.message_key
                AND u.source_endpoint_id=d.origin_endpoint_id AND u.role='user'
                WHERE d.user_subject=? AND d.origin_endpoint_id=? AND d.agent_host=?
                AND d.accepted_run_id=?""",
                (subject, source, host, run_id)).fetchone()
            if not original:
                return
            if original["had_card"] and (host != "pi" or not self._workspace_oa_read_after_login(
                    db, subject, source, original, run_id, host)):
                return
        payload = {"mirrorKind": mirror_kind, "entryId": entry["entry_id"],
            "sequence": entry["sequence"], "role": role, "text": text, "createdAt": entry["created_at"],
            "source": {"endpointId": source, "clientType": "web"}}
        for endpoint_id, proof in mirror_destinations(db, self, subject, binding):
            if role == "assistant" and not db.execute("""SELECT 1 FROM notification_outbox
                WHERE event_id=? AND endpoint_id=? AND user_subject=? AND payload_type='timeline_message'
                AND json_extract(payload_json,'$.mirrorKind')=? AND json_extract(payload_json,'$.pairProof')=?""",
                (original[0], endpoint_id, subject, mirror_kind, proof)).fetchone():
                continue
            db.execute("""INSERT OR IGNORE INTO notification_outbox
                (delivery_id,event_id,task_id,endpoint_id,user_subject,payload_type,payload_json,state,
                 attempt_count,next_attempt_at,created_at,updated_at)
                VALUES (?,?,'',?,?,'timeline_message',?,'pending',0,?,?,?)""",
                (str(uuid4()), entry["entry_id"], endpoint_id, subject, _canonical_json({**payload, "pairProof": proof}),
                 entry["created_at"], entry["created_at"], entry["created_at"]))
            if host == "pi" and role == "assistant" and not db.execute(
                    "SELECT 1 FROM workspace_query_destinations WHERE question_id=?", (original[0],)).fetchone():
                from agentbridge.core.workspace_result_views import enqueue
                enqueue(db, entry, original, run_id, endpoint_id, proof)

    @staticmethod
    def _workspace_oa_read_after_login(db, subject, endpoint, original, run_id, host):
        card_events = db.execute("""
            SELECT json_extract(payload_json,'$.status') AS status,
                   json_extract(payload_json,'$.cardRevision') AS revision
            FROM agent_host_dispatch_events
            WHERE dispatch_id=? AND event_name='host_progress'
                AND json_extract(payload_json,'$.kind')='private_interaction'
            ORDER BY sequence
            """, (original["dispatch_id"],)).fetchall()
        # Recovery can read the final reply without first observing card progress.
        # When progress was observed, require the same card to have been closed.
        if card_events and (len(card_events) != 2 or card_events[0]["status"] != "waiting_private"
                or card_events[1]["status"] != "closed" or not card_events[0]["revision"]
                or card_events[0]["revision"] != card_events[1]["revision"]):
            return False
        return db.execute("""
            SELECT 1 FROM agent_tasks t
            JOIN task_operations l ON l.task_id=t.task_id AND l.user_subject=t.user_subject
                AND l.operation_id=t.current_operation_id
            JOIN operations o ON o.operation_id=l.operation_id AND o.user_subject=t.user_subject
            JOIN task_interactions c ON c.task_id=t.task_id AND c.user_subject=t.user_subject
            JOIN interactions i ON i.interaction_id=c.interaction_id AND i.user_subject=t.user_subject
            JOIN auth_challenges a ON a.challenge_id=json_extract(i.resume_json,'$.challengeId')
                AND a.user_subject=i.user_subject AND a.system_id=i.system_id AND a.session_id=i.session_id
            WHERE t.user_subject=? AND t.agent_host=? AND t.host_task_key=?
                AND t.origin_endpoint_id=? AND t.active_conversation_ref=? AND t.status='succeeded'
                AND o.capability_name='oa.workflow.pending.list' AND o.status='succeeded'
                AND i.interaction_type='credential' AND i.system_id='oa' AND c.last_state='completed'
                AND json_extract(i.resume_json,'$.kind')='session_ready'
                AND json_type(i.resume_json,'$.continueAfterLogin')='true'
                AND json_extract(i.resume_json,'$.taskId')=t.task_id
                AND a.state='succeeded' AND julianday(a.completed_at)<=julianday(o.created_at)
                AND NOT EXISTS (SELECT 1 FROM task_interactions other
                    WHERE other.task_id=t.task_id AND other.interaction_id<>c.interaction_id)
                AND NOT EXISTS (SELECT 1 FROM task_operations other
                    WHERE other.task_id=t.task_id AND other.operation_id<>o.operation_id)
            """, (subject, host, run_id, endpoint, original["conversation_ref"])).fetchone() is not None

    def _select_owned_batch_for_task(
        self,
        connection: sqlite3.Connection,
        parent_task_id: str,
        user_subject: str,
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT * FROM task_batches
            WHERE parent_task_id = ? AND user_subject = ?
            """,
            (parent_task_id, user_subject),
        ).fetchone()
        if row is None:
            raise TaskNotFound("batch task not found")
        return row

    @staticmethod
    def _select_current_batch_item(
        connection: sqlite3.Connection,
        batch: sqlite3.Row,
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT * FROM task_batch_items
            WHERE batch_id = ? AND ordinal = ?
            """,
            (batch["batch_id"], batch["current_ordinal"]),
        ).fetchone()
        if row is None:
            raise TaskIntegrityError("batch current item is missing")
        return row

    def _batch_snapshot(
        self,
        connection: sqlite3.Connection,
        batch: sqlite3.Row,
        *,
        include_resource_refs: bool,
    ) -> dict:
        rows = connection.execute(
            """
            SELECT * FROM task_batch_items
            WHERE batch_id = ?
            ORDER BY ordinal
            """,
            (batch["batch_id"],),
        ).fetchall()
        value = _batch_from_row(batch)
        value["items"] = [
            _batch_item_from_row(
                row,
                include_resource_ref=include_resource_refs,
            )
            for row in rows
        ]
        return value

    def _sync_batch_task_summary(
        self,
        connection: sqlite3.Connection,
        task: sqlite3.Row,
        batch: sqlite3.Row,
        *,
        now: str,
        task_status: str | None = None,
        current_operation_id: str | None = None,
        current_interaction_id: str | None = None,
    ) -> None:
        current_item = self._select_current_batch_item(connection, batch)
        summary = batch_task_summary(task, batch, current_item)
        connection.execute(
            "UPDATE agent_tasks SET summary_json = ? WHERE task_id = ?",
            (_canonical_json(summary), task["task_id"]),
        )
        if task_status is None:
            task_status = batch_task_status(batch["state"])
        self._update_task_state(
            connection,
            task_id=task["task_id"],
            status=task_status,
            current_operation_id=(
                current_operation_id
                if current_operation_id is not None
                else task["current_operation_id"]
            ),
            current_interaction_id=(
                current_interaction_id
                if current_interaction_id is not None
                else task["current_interaction_id"]
            ),
            now=now,
        )

    @staticmethod
    def _update_task_state(
        connection: sqlite3.Connection,
        *,
        task_id: str,
        status: str,
        current_operation_id: str | None,
        current_interaction_id: str | None,
        now: str,
    ) -> None:
        finished_at = task_finished_at(status, now)
        connection.execute(
            """
            UPDATE agent_tasks
            SET status = ?, current_operation_id = ?,
                current_interaction_id = ?, version = version + 1,
                updated_at = ?, finished_at = ?
            WHERE task_id = ?
            """,
            (
                status,
                current_operation_id,
                current_interaction_id,
                now,
                finished_at,
                task_id,
            ),
        )

    @staticmethod
    def _select_endpoint(
        connection: sqlite3.Connection,
        endpoint_id: str,
    ) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM client_endpoints WHERE endpoint_id = ?",
            (endpoint_id,),
        ).fetchone()
        if row is None:
            raise TaskNotFound(f"client endpoint not found: {endpoint_id}")
        return row

    @staticmethod
    def _select_task(
        connection: sqlite3.Connection,
        task_id: str,
    ) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM agent_tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        if row is None:
            raise TaskNotFound(f"task not found: {task_id}")
        return row

    def _select_owned_task(
        self,
        connection: sqlite3.Connection,
        task_id: str,
        user_subject: str,
    ) -> sqlite3.Row:
        row = self._select_task(connection, task_id)
        if row["user_subject"] != user_subject:
            raise TaskNotFound(f"task not found: {task_id}")
        return row


def _safe_object(value: dict[str, Any] | None) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TypeError("value must be an object")
    return value


def _required_text(value: Any, name: str, maximum: int) -> str:
    normalized = str(value or "").strip()
    if (
        not normalized
        or len(normalized) > maximum
        or any(ord(character) < 32 for character in normalized)
    ):
        raise ValueError(f"{name} is invalid")
    return normalized


def _optional_text(value: Any, name: str, maximum: int) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip()
    if not normalized:
        return None
    return _required_text(normalized, name, maximum)


def _required_future_time(value: Any, name: str) -> str:
    normalized = _required_text(value, name, 80)
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"{name} is invalid") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{name} is invalid")
    parsed = parsed.astimezone(timezone.utc)
    if parsed <= datetime.now(timezone.utc):
        raise ValueError(f"{name} is expired")
    return parsed.isoformat()


def _artifact_download_url(value: Any) -> str:
    normalized = _required_text(value, "download_url", 2_048)
    parsed = urlparse(normalized)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise ValueError("download_url is invalid")
    return normalized


def _timeline_text(value: Any, *, maximum: int = TIMELINE_TEXT_MAX_CHARACTERS) -> str:
    normalized = str(value or "").replace("\0", "").strip()
    if not normalized or len(normalized) > maximum:
        raise ValueError("timeline text is invalid")
    return normalized


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utc_after(seconds: int) -> str:
    return (
        datetime.now(timezone.utc) + timedelta(seconds=seconds)
    ).isoformat()


def _utc_before(*, minutes: int) -> str:
    return (
        datetime.now(timezone.utc) - timedelta(minutes=minutes)
    ).isoformat()


def _client_type_family(value: str | None) -> tuple[str, ...]:
    normalized = str(value or "").strip().lower()
    if normalized in {"web", "webchat"}:
        return ("web", "webchat")
    if normalized in {"wechat", "weixin", "openclaw-weixin"}:
        return ("wechat", "weixin", "openclaw-weixin")
    if normalized:
        return (normalized,)
    return ()
