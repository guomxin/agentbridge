from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import cached_property
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import sqlite3
from typing import TYPE_CHECKING, Callable, Iterator
from uuid import uuid4

from agentbridge.core.timeline_attachments import public_attachment
from agentbridge.core.commit_notifications import (
    mark_transaction_change,
    track_transaction,
    transaction_closed,
    transaction_committed,
)
from agentbridge.workspace.host_instances import LEGACY_INSTANCE_ID, WorkspaceHostInstances

if TYPE_CHECKING:
    from agentbridge.core.tasks import TaskHubStore
    from agentbridge.core.timeline_attachments import TimelineAttachmentStore


_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{2,63}$")
_LINK_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_LINK_CODE_RE = re.compile(r"^[A-HJ-NP-Z2-9]{8}$")
_PASSWORD_MIN_LENGTH = 12
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_HOST_DISPATCH_ACTIVE_STATES = {
    "queued",
    "waiting_host",
    "dispatching",
    "reconciling_acceptance",
    "accepted",
}
_HOST_DISPATCH_TERMINAL_STATES = {
    "completed",
    "failed",
    "expired",
    "failed_before_accept",
    "acceptance_unknown",
    "result_unknown",
    "stopped",
    "canceled",
}


class WorkspaceConflictError(RuntimeError):
    pass


class WorkspaceLinkError(RuntimeError):
    pass


class WorkspaceStore:
    """Persistent accounts, browser sessions, and trusted endpoint linking."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        clock: Callable[[], datetime] | None = None,
        session_ttl_seconds: int = 30 * 24 * 3600,
        session_idle_seconds: int = 7 * 24 * 3600,
        link_ttl_seconds: int = 10 * 60,
        gateway_grant_ttl_seconds: int = 90,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.session_ttl_seconds = session_ttl_seconds
        self.session_idle_seconds = session_idle_seconds
        self.link_ttl_seconds = link_ttl_seconds
        self.gateway_grant_ttl_seconds = gateway_grant_ttl_seconds
        if session_idle_seconds < 60 or session_ttl_seconds < session_idle_seconds:
            raise ValueError("invalid workspace session lifetime")
        if link_ttl_seconds < 60 or gateway_grant_ttl_seconds < 15:
            raise ValueError("invalid workspace challenge lifetime")
        self._initialize()

    def initialize_host_directory(self) -> None:
        self.hosts = WorkspaceHostInstances(self.db_path)

    @cached_property
    def hosts(self) -> WorkspaceHostInstances:
        return WorkspaceHostInstances(self.db_path)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        from agentbridge.core.sqlite_pool import sqlite_connection

        with sqlite_connection(self.db_path, timeout=30, foreign_keys=True, track_commits=True) as connection:
            yield connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise RuntimeError("Workspace requires SQLite foreign key enforcement")
            connection.execute("PRAGMA journal_mode=WAL")
            from agentbridge.workspace.telegram_pilot_links import initialize_telegram_pilot_links
            initialize_telegram_pilot_links(connection)
            from agentbridge.workspace.pi_timeline_media import initialize as initialize_pi_media
            initialize_pi_media(connection)
            from agentbridge.core.conversations import initialize as initialize_conversations
            initialize_conversations(connection)
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS workspace_accounts (
                    account_id TEXT PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    user_subject TEXT NOT NULL UNIQUE,
                    endpoint_id TEXT,
                    endpoint_key TEXT NOT NULL UNIQUE,
                    openclaw_session_key TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_login_at TEXT
                );

                CREATE TABLE IF NOT EXISTS workspace_notification_reads (
                    account_id TEXT NOT NULL,
                    notice_id TEXT NOT NULL,
                    read_at TEXT NOT NULL,
                    PRIMARY KEY (account_id, notice_id)
                ) WITHOUT ROWID;

                CREATE TABLE IF NOT EXISTS workspace_sessions (
                    session_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    csrf_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    idle_expires_at TEXT NOT NULL,
                    revoked_at TEXT
                );

                CREATE INDEX IF NOT EXISTS workspace_sessions_account_state
                ON workspace_sessions (account_id, revoked_at, expires_at);

                CREATE TABLE IF NOT EXISTS workspace_link_challenges (
                    challenge_id TEXT PRIMARY KEY,
                    enrollment_hash TEXT NOT NULL UNIQUE,
                    code_hash TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL,
                    user_subject TEXT,
                    approver_endpoint_id TEXT,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    confirmed_at TEXT,
                    consumed_at TEXT
                );

                CREATE INDEX IF NOT EXISTS workspace_links_state_expiry
                ON workspace_link_challenges (state, expires_at);

                CREATE TABLE IF NOT EXISTS workspace_gateway_grants (
                    grant_id TEXT PRIMARY KEY,
                    grant_hash TEXT NOT NULL UNIQUE,
                    account_id TEXT NOT NULL,
                    user_subject TEXT NOT NULL,
                    endpoint_key TEXT NOT NULL,
                    openclaw_session_key TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    consumed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS workspace_gateway_turns (
                    user_subject TEXT NOT NULL,
                    endpoint_key TEXT NOT NULL,
                    openclaw_session_key TEXT NOT NULL,
                    turn_ref TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (user_subject, endpoint_key)
                );

                CREATE UNIQUE INDEX IF NOT EXISTS workspace_gateway_turns_session
                ON workspace_gateway_turns (user_subject, openclaw_session_key);

                CREATE TABLE IF NOT EXISTS agent_host_dispatches (
                    dispatch_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    user_subject TEXT NOT NULL,
                    agent_host TEXT NOT NULL,
                    host_binding_ref TEXT NOT NULL,
                    origin_endpoint_id TEXT NOT NULL,
                    conversation_ref TEXT NOT NULL,
                    message_key TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    attachment_refs_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    accepted_run_id TEXT,
                    attempt_count INTEGER NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    request_sent_at TEXT,
                    next_attempt_at TEXT NOT NULL,
                    deadline_at TEXT NOT NULL,
                    claim_owner TEXT,
                    claim_token TEXT,
                    claim_expires_at TEXT,
                    last_error_code TEXT,
                    had_tool_activity INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    accepted_at TEXT,
                    finished_at TEXT,
                    UNIQUE (user_subject, agent_host, idempotency_key)
                );

                CREATE INDEX IF NOT EXISTS agent_host_dispatches_account_state
                ON agent_host_dispatches (
                    account_id, state, next_attempt_at, created_at
                );

                CREATE INDEX IF NOT EXISTS agent_host_dispatches_subject_state
                ON agent_host_dispatches (user_subject, state, created_at);

                CREATE TABLE IF NOT EXISTS agent_host_dispatch_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    dispatch_id TEXT NOT NULL,
                    event_name TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS agent_host_dispatch_events_dispatch
                ON agent_host_dispatch_events (dispatch_id, sequence);

                CREATE INDEX IF NOT EXISTS agent_host_dispatch_events_created
                ON agent_host_dispatch_events (created_at);
                """
            )
            dispatch_columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(agent_host_dispatches)"
                )
            }
            if "instance_id" not in dispatch_columns:
                connection.execute("ALTER TABLE agent_host_dispatches ADD COLUMN instance_id TEXT "
                                   "NOT NULL DEFAULT 'openclaw-default'")
            connection.execute("CREATE INDEX IF NOT EXISTS workspace_dispatch_request "
                               "ON agent_host_dispatches(user_subject, idempotency_key)")
            if "retry_count" not in dispatch_columns:
                connection.execute(
                    "ALTER TABLE agent_host_dispatches "
                    "ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0"
                )

    def start_link(self) -> dict:
        now = self._now()
        expires = now + timedelta(seconds=self.link_ttl_seconds)
        for _attempt in range(8):
            challenge_id = str(uuid4())
            enrollment_token = f"abwe_{secrets.token_urlsafe(32)}"
            code = "".join(
                secrets.choice(_LINK_CODE_ALPHABET) for _ in range(8)
            )
            try:
                with self._connect() as connection:
                    connection.execute(
                        """
                        INSERT INTO workspace_link_challenges (
                            challenge_id, enrollment_hash, code_hash, state,
                            created_at, expires_at
                        ) VALUES (?, ?, ?, 'pending', ?, ?)
                        """,
                        (
                            challenge_id,
                            _sha256(enrollment_token),
                            _sha256(code),
                            _format_time(now),
                            _format_time(expires),
                        ),
                    )
                break
            except sqlite3.IntegrityError:
                continue
        else:
            raise RuntimeError("could not allocate a workspace link code")
        return {
            "challenge_id": challenge_id,
            "enrollment_token": enrollment_token,
            "link_code": code,
            "state": "pending",
            "expires_at": _format_time(expires),
        }

    def link_status(self, enrollment_token: str) -> dict | None:
        now = self._now()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM workspace_link_challenges
                WHERE enrollment_hash = ?
                """,
                (_sha256(enrollment_token),),
            ).fetchone()
            if row is None:
                return None
            if row["state"] in {"pending", "confirmed"} and _parse_time(
                row["expires_at"]
            ) <= now:
                connection.execute(
                    """
                    UPDATE workspace_link_challenges
                    SET state = 'expired'
                    WHERE challenge_id = ?
                    """,
                    (row["challenge_id"],),
                )
                return {
                    "challenge_id": row["challenge_id"],
                    "state": "expired",
                    "expires_at": row["expires_at"],
                }
        return _link_from_row(row)

    def confirm_link(
        self,
        *,
        link_code: str,
        user_subject: str,
        approver_endpoint_id: str,
        connection: sqlite3.Connection | None = None,
    ) -> dict:
        code = str(link_code or "").strip().upper().replace("-", "")
        if not _LINK_CODE_RE.fullmatch(code):
            raise WorkspaceLinkError("invalid workspace link code")
        user_subject = _required_text(user_subject, "user_subject", 256)
        approver_endpoint_id = _required_text(
            approver_endpoint_id,
            "approver_endpoint_id",
            128,
        )
        now = self._now()
        from agentbridge.core.store_transactions import store_transaction
        with store_transaction(self, connection) as connection:
            row = connection.execute(
                """
                SELECT * FROM workspace_link_challenges
                WHERE code_hash = ?
                """,
                (_sha256(code),),
            ).fetchone()
            if row is None:
                raise WorkspaceLinkError("workspace link code was not found")
            if row["state"] != "pending":
                raise WorkspaceLinkError(
                    f"workspace link is no longer pending: {row['state']}"
                )
            if _parse_time(row["expires_at"]) <= now:
                connection.execute(
                    """
                    UPDATE workspace_link_challenges
                    SET state = 'expired'
                    WHERE challenge_id = ?
                    """,
                    (row["challenge_id"],),
                )
                raise WorkspaceLinkError("workspace link code has expired")
            existing = connection.execute(
                """
                SELECT account_id FROM workspace_accounts
                WHERE user_subject = ? AND state = 'active'
                """,
                (user_subject,),
            ).fetchone()
            if existing is not None:
                raise WorkspaceConflictError(
                    "this AgentBridge identity already has a workspace account"
                )
            confirmed_at = _format_time(now)
            connection.execute(
                """
                UPDATE workspace_link_challenges
                SET state = 'confirmed', user_subject = ?,
                    approver_endpoint_id = ?, confirmed_at = ?
                WHERE challenge_id = ?
                """,
                (
                    user_subject,
                    approver_endpoint_id,
                    confirmed_at,
                    row["challenge_id"],
                ),
            )
            row = connection.execute(
                """
                SELECT * FROM workspace_link_challenges
                WHERE challenge_id = ?
                """,
                (row["challenge_id"],),
            ).fetchone()
        return _link_from_row(row)

    def create_account(
        self,
        *,
        enrollment_token: str,
        username: str,
        password: str,
    ) -> dict:
        username = _validate_username(username)
        password_hash = _hash_password(password)
        now = self._now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            link = connection.execute(
                """
                SELECT * FROM workspace_link_challenges
                WHERE enrollment_hash = ?
                """,
                (_sha256(enrollment_token),),
            ).fetchone()
            if link is None:
                raise WorkspaceLinkError(
                    "workspace identity link has not been confirmed"
                )
            if link["state"] == "consumed":
                existing = connection.execute(
                    """
                    SELECT * FROM workspace_accounts
                    WHERE user_subject = ? AND state = 'active'
                    """,
                    (link["user_subject"],),
                ).fetchone()
                if (
                    existing is not None
                    and existing["username"].casefold() == username.casefold()
                    and _verify_password(password, existing["password_hash"])
                ):
                    return _account_from_row(existing)
                raise WorkspaceConflictError(
                    "workspace enrollment was already consumed"
                )
            if link["state"] != "confirmed":
                raise WorkspaceLinkError(
                    "workspace identity link has not been confirmed"
                )
            if _parse_time(link["expires_at"]) <= now:
                connection.execute(
                    """
                    UPDATE workspace_link_challenges
                    SET state = 'expired'
                    WHERE challenge_id = ?
                    """,
                    (link["challenge_id"],),
                )
                raise WorkspaceLinkError("workspace identity link has expired")
            account_id = str(uuid4())
            endpoint_key = f"workspace:{account_id}"
            session_key = (
                f"agent:main:agentbridge-workspace:direct:{account_id}"
            )
            timestamp = _format_time(now)
            try:
                connection.execute(
                    """
                    INSERT INTO workspace_accounts (
                        account_id, username, password_hash, user_subject,
                        endpoint_key, openclaw_session_key, state,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (
                        account_id,
                        username,
                        password_hash,
                        link["user_subject"],
                        endpoint_key,
                        session_key,
                        timestamp,
                        timestamp,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise WorkspaceConflictError(
                    "workspace username or identity is already registered"
                ) from exc
            connection.execute(
                """
                UPDATE workspace_link_challenges
                SET state = 'consumed', consumed_at = ?
                WHERE challenge_id = ?
                """,
                (timestamp, link["challenge_id"]),
            )
        return self.get_account(account_id)

    def attach_endpoint(self, *, account_id: str, endpoint_id: str) -> dict:
        now = _format_time(self._now())
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE workspace_accounts
                SET endpoint_id = ?, updated_at = ?
                WHERE account_id = ? AND state = 'active'
                """,
                (endpoint_id, now, account_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"workspace account not found: {account_id}")
        return self.get_account(account_id)

    def authenticate(self, *, username: str, password: str) -> dict | None:
        username = str(username or "").strip()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM workspace_accounts
                WHERE username = ? COLLATE NOCASE
                """,
                (username,),
            ).fetchone()
        if row is None:
            _verify_password(
                password,
                _hash_password("AgentBridge-dummy-password"),
            )
            return None
        if row["state"] != "active":
            return None
        return (
            _account_from_row(row)
            if _verify_password(password, row["password_hash"])
            else None
        )

    def record_login(self, account_id: str) -> dict:
        now = _format_time(self._now())
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE workspace_accounts
                SET last_login_at = ?, updated_at = ?
                WHERE account_id = ? AND state = 'active'
                """,
                (now, now, account_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"workspace account not found: {account_id}")
        return self.get_account(account_id)

    def get_account(self, account_id: str) -> dict:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM workspace_accounts
                WHERE account_id = ?
                """,
                (account_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"workspace account not found: {account_id}")
        return _account_from_row(row)

    def resolve_gateway_session(
        self,
        *,
        user_subject: str,
        session_key: str,
    ) -> dict:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM workspace_accounts
                WHERE user_subject = ? AND openclaw_session_key = ?
                  AND state = 'active'
                """,
                (user_subject, session_key),
            ).fetchone()
        if row is None:
            raise WorkspaceLinkError(
                "workspace gateway session does not belong to this identity"
            )
        return _account_from_row(row)

    def create_session(self, account_id: str) -> dict:
        account = self.get_account(account_id)
        if account["state"] != "active":
            raise PermissionError("workspace account is disabled")
        now = self._now()
        session_token = f"abws_{secrets.token_urlsafe(32)}"
        csrf_token = secrets.token_urlsafe(32)
        session_id = str(uuid4())
        expires_at = now + timedelta(seconds=self.session_ttl_seconds)
        idle_expires_at = min(
            expires_at,
            now + timedelta(seconds=self.session_idle_seconds),
        )
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO workspace_sessions (
                    session_id, account_id, token_hash, csrf_hash,
                    created_at, last_seen_at, expires_at, idle_expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    account_id,
                    _sha256(session_token),
                    _sha256(csrf_token),
                    _format_time(now),
                    _format_time(now),
                    _format_time(expires_at),
                    _format_time(idle_expires_at),
                ),
            )
        return {
            "session_id": session_id,
            "session_token": session_token,
            "csrf_token": csrf_token,
            "account": account,
            "expires_at": _format_time(expires_at),
            "idle_expires_at": _format_time(idle_expires_at),
        }

    def verify_session(
        self,
        session_token: str | None,
        *,
        csrf_token: str | None = None,
        touch: bool = True,
    ) -> dict | None:
        if not session_token:
            return None
        now = self._now()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT
                    a.account_id,
                    a.username,
                    a.user_subject,
                    a.endpoint_id,
                    a.endpoint_key,
                    a.openclaw_session_key,
                    a.state,
                    a.created_at,
                    a.updated_at,
                    a.last_login_at,
                    s.session_id,
                    s.csrf_hash,
                    s.expires_at AS session_expires_at,
                    s.idle_expires_at AS session_idle_expires_at,
                    s.revoked_at
                FROM workspace_sessions AS s
                JOIN workspace_accounts AS a ON a.account_id = s.account_id
                WHERE s.token_hash = ?
                """,
                (_sha256(session_token),),
            ).fetchone()
            if (
                row is None
                or row["revoked_at"] is not None
                or row["state"] != "active"
                or _parse_time(row["session_expires_at"]) <= now
                or _parse_time(row["session_idle_expires_at"]) <= now
            ):
                return None
            if csrf_token is not None and not hmac.compare_digest(
                row["csrf_hash"],
                _sha256(csrf_token),
            ):
                return None
            if touch:
                idle_expires = min(
                    _parse_time(row["session_expires_at"]),
                    now + timedelta(seconds=self.session_idle_seconds),
                )
                connection.execute(
                    """
                    UPDATE workspace_sessions
                    SET last_seen_at = ?, idle_expires_at = ?
                    WHERE session_id = ?
                    """,
                    (
                        _format_time(now),
                        _format_time(idle_expires),
                        row["session_id"],
                    ),
                )
        account = _account_from_row(row)
        return {
            **account,
            "session_id": row["session_id"],
            "session_expires_at": row["session_expires_at"],
            "session_idle_expires_at": row["session_idle_expires_at"],
        }

    def revoke_session(self, session_token: str | None) -> None:
        if not session_token:
            return
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE workspace_sessions
                SET revoked_at = ?
                WHERE token_hash = ? AND revoked_at IS NULL
                """,
                (_format_time(self._now()), _sha256(session_token)),
            )

    def issue_gateway_grant(self, account_id: str) -> dict:
        account = self.get_account(account_id)
        if not account["endpoint_id"]:
            raise WorkspaceLinkError("workspace endpoint is not registered")
        now = self._now()
        expires = now + timedelta(seconds=self.gateway_grant_ttl_seconds)
        raw_grant = f"abwg_{secrets.token_urlsafe(32)}"
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO workspace_gateway_grants (
                    grant_id, grant_hash, account_id, user_subject,
                    endpoint_key, openclaw_session_key, state,
                    created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    str(uuid4()),
                    _sha256(raw_grant),
                    account["account_id"],
                    account["user_subject"],
                    account["endpoint_key"],
                    account["openclaw_session_key"],
                    _format_time(now),
                    _format_time(expires),
                ),
            )
        return {
            "grant": raw_grant,
            "endpoint_key": account["endpoint_key"],
            "session_key": account["openclaw_session_key"],
            "expires_at": _format_time(expires),
        }

    def redeem_gateway_grant(
        self,
        *,
        grant: str,
        user_subject: str,
        endpoint_key: str,
        session_key: str,
        turn_ref: str | None = None,
    ) -> dict:
        normalized_turn_ref = (
            _required_text(turn_ref, "turn_ref", 128)
            if turn_ref is not None
            else None
        )
        now = self._now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT * FROM workspace_gateway_grants
                WHERE grant_hash = ?
                """,
                (_sha256(grant),),
            ).fetchone()
            if row is None or row["state"] != "pending":
                raise WorkspaceLinkError("workspace gateway grant is invalid")
            if _parse_time(row["expires_at"]) <= now:
                connection.execute(
                    """
                    UPDATE workspace_gateway_grants
                    SET state = 'expired'
                    WHERE grant_id = ?
                    """,
                    (row["grant_id"],),
                )
                raise WorkspaceLinkError("workspace gateway grant has expired")
            if (
                row["user_subject"] != user_subject
                or row["endpoint_key"] != endpoint_key
                or row["openclaw_session_key"] != session_key
            ):
                raise PermissionError(
                    "workspace gateway grant belongs to another identity"
                )
            consumed_at = _format_time(now)
            connection.execute(
                """
                UPDATE workspace_gateway_grants
                SET state = 'consumed', consumed_at = ?
                WHERE grant_id = ?
                """,
                (consumed_at, row["grant_id"]),
            )
            if normalized_turn_ref is not None:
                connection.execute(
                    """
                    INSERT INTO workspace_gateway_turns (
                        user_subject, endpoint_key, openclaw_session_key,
                        turn_ref, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(user_subject, endpoint_key) DO UPDATE SET
                        openclaw_session_key = excluded.openclaw_session_key,
                        turn_ref = excluded.turn_ref,
                        updated_at = excluded.updated_at
                    """,
                    (
                        row["user_subject"],
                        row["endpoint_key"],
                        row["openclaw_session_key"],
                        normalized_turn_ref,
                        consumed_at,
                    ),
                )
        return {
            "status": "succeeded",
            "account_id": row["account_id"],
            "endpoint_key": row["endpoint_key"],
            "session_key": row["openclaw_session_key"],
            "turn_ref": normalized_turn_ref,
        }

    def resolve_gateway_turn(
        self,
        *,
        user_subject: str,
        endpoint_key: str,
        session_key: str,
    ) -> dict | None:
        user_subject = _required_text(user_subject, "user_subject", 256)
        endpoint_key = _required_text(endpoint_key, "endpoint_key", 768)
        session_key = _required_text(session_key, "session_key", 1024)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT t.*
                FROM workspace_gateway_turns AS t
                JOIN workspace_accounts AS a
                  ON a.user_subject = t.user_subject
                 AND a.endpoint_key = t.endpoint_key
                 AND a.openclaw_session_key = t.openclaw_session_key
                WHERE t.user_subject = ? AND t.endpoint_key = ?
                  AND t.openclaw_session_key = ? AND a.state = 'active'
                """,
                (user_subject, endpoint_key, session_key),
            ).fetchone()
        if row is None:
            return None
        return {
            "user_subject": row["user_subject"],
            "endpoint_key": row["endpoint_key"],
            "session_key": row["openclaw_session_key"],
            "turn_ref": row["turn_ref"],
            "updated_at": row["updated_at"],
        }

    def accept_chat_request(
        self,
        *,
        account_id: str,
        user_subject: str,
        message: str,
        idempotency_key: str,
        attachments: list[dict],
        tasks: TaskHubStore,
        attachment_store: TimelineAttachmentStore,
        media_base_url: str,
        skill_trial: dict | None = None,
        skill_choice: dict | None = None,
        validate_skill_choice: Callable[[dict], None] | None = None,
        expected_revision: int | None = None,
        instance_id: str | None = None,
        continuation_task_id: str | None = None,
        validate_skill_trial: Callable[[sqlite3.Connection, dict], dict] | None = None,
        conversation: dict | None = None,
        login_id: str | None = None,
        service=None,
    ) -> tuple[dict, bool]:
        """Atomically accept the message, media references, outbox and dispatch.

        Files are written before commit and only this attempt's new files are
        removed on rollback. A hard process exit leaves unreferenced cache files
        for attachment maintenance, never a partially accepted database record.
        """
        if any(
            store.db_path.resolve() != self.db_path.resolve()
            for store in (tasks, attachment_store)
        ):
            raise ValueError("workspace acceptance stores must share one database")
        hosts = self.hosts
        from agentbridge.core import conversation_context, conversation_turns
        shared_key = conversation_turns.web_key(idempotency_key)
        limits = {}
        if isinstance(conversation, dict) and "turnLimits" in conversation:
            conversation = dict(conversation)
            limits = conversation_context.turn_limits(conversation.pop("turnLimits"))
            if (not (conversation.get("id") or "create" in conversation) or skill_trial
                    or continuation_task_id or "digestSelection" in conversation):
                raise ValueError("本轮限制仅适用于会话提问。")
        message_key = f"workspace:user:{idempotency_key}"
        prepared_shared_files = None
        if (
            attachments
            and isinstance(conversation, dict)
            and (conversation.get("id") or "create" in conversation)
            and skill_trial is None
            and not continuation_task_id
        ):
            # Decode and validate shared uploads before acquiring the global SQLite writer lock.
            from agentbridge.core import conversation_media
            prepared_shared_files = conversation_media.prepare(attachments)
        created_paths: list[Path] = []
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                account = connection.execute(
                    """
                    SELECT * FROM workspace_accounts
                    WHERE account_id = ? AND user_subject = ? AND state = 'active'
                    """,
                    (account_id, user_subject),
                ).fetchone()
                if account is None:
                    raise WorkspaceLinkError("workspace dispatch identity is not active")
                from agentbridge.core import conversation_pages, conversation_heads, conversations
                page = conversation.get("webPage") if isinstance(conversation,dict) else None
                if page is not None:
                    conversation = {k:v for k,v in conversation.items() if k!="webPage"}
                page_host=bool(page and instance_id and (conversation.get("id") or "create" in conversation))
                with conversation_pages.activate(connection,user_subject,login_id,page):
                    previous = connection.execute(
                        "SELECT * FROM agent_host_dispatches WHERE user_subject=? AND idempotency_key IN (?,?) LIMIT 2",
                        (user_subject, idempotency_key, shared_key),
                    ).fetchall()
                    if len(previous) > 1 or previous and previous[0]["account_id"] != account_id:
                        raise WorkspaceConflictError("IDEMPOTENCY_PAYLOAD_MISMATCH")
                    unified = conversation_heads.enabled(connection, user_subject)
                    if continuation_task_id and not previous and (unified or
                            conversation_heads.pending(connection, user_subject) or
                            login_id and conversations.endpoints(connection, user_subject)):
                        # A legacy continuation cannot create a parallel private
                        # dispatch. Only recover already persisted dispatches.
                        conversations.changed()
                    if not unified and not (skill_trial or continuation_task_id) and (
                            conversation_heads.pending(connection, user_subject) or
                            login_id and (conversation_heads.waiting(connection, user_subject)
                                          or conversations.endpoints(connection, user_subject))):
                        conversations.changed()
                    digest_selection = None
                    if unified and not previous and not (skill_trial or continuation_task_id) and not page_host:
                        conversations.changed()
                    if previous and unified:
                        # Do not reroute an accepted retry to the new head. Payload
                        # and account are still checked by the dispatch ledger.
                        if previous[0]["idempotency_key"] == shared_key:
                            original_turn = connection.execute("""SELECT t.conversation,t.endpoint,b.surface
                                FROM conversation_turns t JOIN conversation_bound_turns b ON b.turn=t.id
                                JOIN conversations c ON c.id=t.conversation AND c.epoch=t.epoch AND c.subject=t.subject
                                WHERE t.subject=? AND t.dispatch=?""",
                                (user_subject, previous[0]["dispatch_id"])).fetchone()
                            if (not original_turn or original_turn["surface"] != conversation_pages.surface()
                                    or instance_id != previous[0]["instance_id"] or not conversation):
                                conversations.changed()
                            cid = original_turn["conversation"]
                            conversations.require(connection, user_subject, cid,
                                                  conversations.endpoints(connection, user_subject),
                                                  original_turn["endpoint"])
                        else:
                            if conversation:
                                conversations.changed()
                            cid = None
                    elif skill_trial is not None or continuation_task_id:
                        if conversation and (conversation.get("id") or "create" in conversation or
                                             "digestSelection" in conversation):
                            raise ValueError("请从专用试用页或原任务入口操作。")
                        cid = None
                    else:
                        selection = conversation
                        if isinstance(conversation, dict) and "digestSelection" in conversation:
                            digest = conversation["digestSelection"]
                            context = conversation.get("context")
                            if (not unified or not service or not isinstance(digest, dict)
                                    or not conversation.get("id") or "create" in conversation
                                    or message != "查询我的 OA 待办" or attachments or skill_choice
                                    or not isinstance(context, dict) or context.get("window")
                                    or {"reply", "focus", "quotation"}.intersection(context)
                                    or set(digest)!={"event","number"} or not isinstance(digest["event"],str)
                                    or type(digest["number"]) is not int or digest["number"]<1):
                                conversations.changed()
                            from agentbridge.core.service_events import web_digest_selection
                            digest_selection = web_digest_selection(service, connection, user_subject, account_id,
                                                                    digest["event"], digest["number"])
                            if not digest_selection:
                                conversations.changed()
                            selection = {k:v for k,v in conversation.items() if k != "digestSelection"}
                        if isinstance(selection, dict) and "create" in selection:
                            from agentbridge.core import conversation_directory
                            initial = hosts.resolve(connection, account_id, expected_revision=expected_revision,
                                                    instance_id=instance_id, existing=page_host)
                            cid = conversation_directory.birth(connection,user_subject,selection,
                                                               shared_key,initial["endpoint_id"])
                        else:
                            cid = conversation_turns.web_selection(
                                connection, user_subject, selection, uses_default=not (skill_choice or digest_selection))
                    shared_files=[]
                    if cid:
                        if limits:
                            conversation["turnLimits"] = limits  # Include canonical controls in the dispatch digest.
                        if attachments:
                            if prepared_shared_files is not None:
                                shared_files = prepared_shared_files
                            else:
                                from agentbridge.core import conversation_media
                                shared_files=conversation_media.prepare(attachments)
                            # The host receives only a text receipt request. No private
                            # timeline URL, mirrored upload or SDK attachment is created.
                            attachments=[]
                        idempotency_key = shared_key
                        message_key = "conversation:" + shared_key
                    if previous and previous[0]["idempotency_key"] != idempotency_key:
                        raise WorkspaceConflictError("IDEMPOTENCY_PAYLOAD_MISMATCH")
                    if previous:
                        original = previous[0]
                        host = dict(instance_id=original["instance_id"], host_type=original["agent_host"],
                                    endpoint_id=original["origin_endpoint_id"], endpoint_key=original["host_binding_ref"],
                                    session_key=original["conversation_ref"])
                    elif continuation_task_id:
                        host = self._task_host(connection, account_id, user_subject, continuation_task_id)
                        selected = connection.execute("""SELECT c.expires_at, t.title, t.status FROM task_continuations c
                            JOIN agent_tasks t ON t.task_id=c.selected_task_id AND t.user_subject=c.user_subject
                            WHERE c.endpoint_id=? AND c.user_subject=? AND c.state='selected' AND c.selected_task_id=?""",
                            (host["endpoint_id"], user_subject, continuation_task_id)).fetchone()
                        if (not selected or _parse_time(selected["expires_at"]) <= self._now()
                                or selected["status"] == "outcome_unknown" or attachments or skill_trial
                                or message != f"继续刚才选择的“{selected['title']}”任务。"):
                            raise WorkspaceConflictError("原任务的继续操作已变更，请重新选择。")
                    else:
                        host = hosts.resolve(connection, account_id, expected_revision=expected_revision,
                                                  instance_id=instance_id, existing=page_host,
                                                  allow_selected=bool(skill_trial and instance_id))
                    stored_attachments = attachment_store._create_many_in_connection(
                        connection,
                        user_subject=user_subject,
                        message_key=message_key,
                        attachments=attachments,
                        media_base_url=media_base_url,
                        created_paths=created_paths,
                    )
                    dispatch, reused = self._create_host_dispatch_in_connection(
                        connection,
                        account_id=account_id,
                        user_subject=user_subject,
                        agent_host=host["host_type"],
                        instance_id=host["instance_id"],
                        host_binding_ref=host["endpoint_key"],
                        origin_endpoint_id=host["endpoint_id"],
                        conversation_ref=host["session_key"],
                        message_key=message_key,
                        payload_hash=_host_dispatch_payload_hash(
                            message, shared_files or stored_attachments, skill_trial, continuation_task_id, skill_choice,
                            conversation if cid else None),
                        idempotency_key=idempotency_key,
                        attachment_refs=[item["attachment_id"] for item in stored_attachments],
                        deadline_seconds=60,
                    )
                    # An accepted retry must remain reusable even after attachment
                    # expiration or while a different request fills the queue.
                    if reused:
                        if cid:
                            saved = connection.execute("SELECT id,input_hash FROM conversation_turns WHERE dispatch=?",
                                                       (dispatch["dispatch_id"],)).fetchone()
                            if not saved or conversation_context.options_for(connection, saved).get("turnLimits", {}) != limits:
                                raise WorkspaceConflictError("IDEMPOTENCY_PAYLOAD_MISMATCH")
                        return dispatch, True
                    if cid:
                        if skill_choice is not None:
                            if validate_skill_choice is None:
                                raise ValueError("助手选择未核验。")
                            validate_skill_choice(skill_choice)
                        conversation_turns.enqueue_web(connection, user_subject, cid, dispatch, message, skill_choice,
                                                       context=conversation.get("context"),files=shared_files,
                                                       digest_selection=digest_selection, turn_limits=limits)
                        return dispatch, False
                if skill_choice is not None:
                    if skill_trial or continuation_task_id or validate_skill_choice is None:
                        raise ValueError("不能在试用或续办时更换助手。")
                    validate_skill_choice(skill_choice)
                trial_snapshot = None
                if skill_trial is not None:
                    if validate_skill_trial is None:
                        raise ValueError('短试用需要验证草稿')
                    trial_snapshot = validate_skill_trial(connection, skill_trial)
                timeline_attachments = [public_attachment(item) for item in stored_attachments]
                entry, _ = tasks._append_timeline_message_in_connection(
                    connection,
                    user_subject=user_subject,
                    source_endpoint_id=host["endpoint_id"],
                    message_key=message_key,
                    role="user",
                    _workspace_chat=not (skill_trial or continuation_task_id),
                    text=message,
                    payload={"attachments": timeline_attachments,
                             **({'skillTrial': trial_snapshot} if trial_snapshot else {}),
                             **({'skillChoice': skill_choice} if skill_choice else {})},
                )
                # Older releases could leave a timeline message without a
                # dispatch. Never attach a new payload hash to different text.
                if (
                    entry["role"] != "user"
                    or entry["text"] != message.replace("\0", "").strip()
                    or (entry["payload"].get("attachments") or []) != timeline_attachments
                    or entry["payload"].get("skillTrial") != trial_snapshot
                    or entry["payload"].get("skillChoice") != skill_choice
                ):
                    raise WorkspaceConflictError("IDEMPOTENCY_PAYLOAD_MISMATCH")
                if not (stored_attachments or skill_trial or skill_choice or continuation_task_id):
                    from agentbridge.workspace.work_log_recovery import FOUND_REPLY, NOT_FOUND_REPLY, request, candidates
                    target = request(message)
                    matches = candidates(connection, user_subject, host["endpoint_id"], entry["created_at"], target) if target else []
                    if target and (matches or target[1] is None):
                        # Finish locally in this same transaction, before any worker can claim it.
                        # Only the private Workspace projection may resolve the original task ID.
                        text = FOUND_REPLY if matches else NOT_FOUND_REPLY
                        tasks._append_timeline_message_in_connection(connection, user_subject=user_subject,
                            source_endpoint_id=host["endpoint_id"], role="assistant", text=text,
                            message_key="workspace:assistant:" + idempotency_key, enqueue_notifications=False)
                        self._finish_host_dispatch_in_connection(connection, row=dispatch, state="completed",
                            event={"type": "chat", "runId": idempotency_key, "state": "final", "text": text},
                            error_code=None, now=_format_time(self._now()))
                        return {**dispatch, "state": "completed"}, False
                if host["host_type"] == "pi" and stored_attachments and not (skill_trial or continuation_task_id):
                    from agentbridge.workspace.pi_timeline_media import enqueue
                    enqueue(connection, tasks, dispatch, entry, stored_attachments)
                if stored_attachments and not (skill_trial or continuation_task_id):
                    from agentbridge.core.workspace_media_delivery import enqueue as enqueue_media
                    enqueue_media(connection, dispatch, entry, stored_attachments)
            return dispatch, False
        except BaseException:
            attachment_store._discard_created_files(created_paths)
            raise

    def _task_host(self, db, account_id: str, subject: str, task_id: str) -> dict:
        from agentbridge.core.endpoint_instances import endpoint_instances, instance_key

        task = db.execute("""SELECT t.agent_host,t.origin_endpoint_id,
            l.host_instance_id AS coordinator,l.agent_host AS lease_host FROM agent_tasks t
            LEFT JOIN agent_task_coordinator_leases l ON l.task_id=t.task_id AND l.user_subject=t.user_subject
            WHERE t.task_id=? AND t.user_subject=?""", (task_id, subject)).fetchone()
        if not task:
            raise KeyError("未找到原任务")
        origin = endpoint_instances(db, subject).get(task["origin_endpoint_id"])
        if not origin or origin[0] != task["agent_host"]:
            raise PermissionError("原任务与该账号的端点绑定不符。")
        _, instance_id = origin
        coordinator = task["coordinator"]
        if coordinator and (
            task["lease_host"] != task["agent_host"] or
            (instance_key(task["lease_host"], coordinator) != origin and
             (task["agent_host"] != "openclaw" or instance_id != LEGACY_INSTANCE_ID or
              db.execute("SELECT 1 FROM workspace_host_instances WHERE instance_id=?", (coordinator,)).fetchone()))
        ):
            raise PermissionError("原任务的协调实例与端点不符。")
        host = self.hosts.resolve(db, account_id, instance_id=instance_id, existing=True)
        if host["host_type"] != task["agent_host"] or host["user_subject"] != subject:
            raise PermissionError("原任务与该账号的宿主绑定不符。")
        return host

    def task_host(self, account: dict, task_id: str) -> dict:
        with self._connect() as db:
            db.execute("BEGIN")
            return self._task_host(db, account["account_id"], account["user_subject"], task_id)

    def current_host(self, account_id: str) -> dict:
        hosts = self.hosts
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return hosts.resolve(db, account_id)

    def view_host(self, account: dict) -> dict:
        with self._connect() as db:
            db.execute("BEGIN")
            binding = self._view_host(db, account)
            if binding is None:
                raise PermissionError("当前工作台宿主不可用。")
            return binding

    def _view_host(self, db, account: dict) -> dict | None:
        current = db.execute("SELECT instance_id FROM workspace_host_preferences WHERE account_id=?",
                             (account["account_id"],)).fetchone()
        if "_workspace_view_instance" in account:
            instance = account["_workspace_view_instance"]
        elif current is None:
            # Older single-host accounts may not yet have materialized a preference.
            owned = self.hosts._account(db, account["account_id"])
            eligible = [row["instance_id"] for row in self.hosts._visible(db, owned)
                        if row["state"] == "enabled" and self.hosts._binding(db, owned, row)]
            instance = eligible[0] if len(eligible) == 1 else None
        else:
            instance = current["instance_id"]
        if not instance:
            return None
        try:
            selected = self.hosts.resolve(db, account["account_id"], instance_id=instance, existing=True)
        except PermissionError:
            return None
        return selected if selected["user_subject"] == account["user_subject"] else None

    def _view_instance_id(self, db, account: dict) -> str | None:
        binding = self._view_host(db, account)
        return binding["instance_id"] if binding else None

    def view_instance_id(self, account: dict) -> str | None:
        with self._connect() as db:
            db.execute("BEGIN")
            return self._view_instance_id(db, account)

    def view_task_scope(self, account: dict) -> tuple[str | None, list[str]]:
        from agentbridge.core.endpoint_instances import endpoint_instances

        with self._connect() as db:
            db.execute("BEGIN")
            instance = self._view_instance_id(db, account)
            if not instance:
                return None, []
            endpoints = endpoint_instances(db, account["user_subject"])
            return instance, [key for key, origin in endpoints.items() if origin[1] == instance]

    def endpoint_host_names(self, account_id: str) -> dict:
        with self._connect() as db:
            rows = db.execute("""SELECT b.endpoint_id, i.instance_id, i.display_name
                FROM workspace_host_bindings b JOIN workspace_host_instances i USING(instance_id)
                WHERE b.account_id=?""", (account_id,)).fetchall()
            if not rows:
                return {}
            legacy = db.execute("""SELECT a.endpoint_id,i.instance_id,i.display_name FROM workspace_accounts a
                JOIN workspace_host_instances i ON i.instance_id=? WHERE a.account_id=?""",
                (LEGACY_INSTANCE_ID, account_id)).fetchone()
        return {row["endpoint_id"]: {"instance_id": row["instance_id"], "display_name": row["display_name"]}
                for row in [*rows, legacy] if row and row["endpoint_id"]}

    def task_origin_names(self, account: dict, task_ids: list[str]) -> dict:
        if not task_ids:
            return {}
        placeholders = ",".join("?" for _ in task_ids)
        with self._connect() as db:
            rows = db.execute(f"""SELECT t.task_id, COALESCE(h.display_name, legacy.display_name) AS display_name
                FROM agent_tasks t LEFT JOIN workspace_host_bindings b
                    ON b.endpoint_id=t.origin_endpoint_id AND b.account_id=?
                LEFT JOIN agent_task_coordinator_leases l ON l.task_id=t.task_id AND l.user_subject=t.user_subject
                LEFT JOIN workspace_host_instances h
                    ON h.instance_id=COALESCE(b.instance_id,l.host_instance_id) AND h.host_type=t.agent_host
                LEFT JOIN workspace_host_instances legacy ON legacy.instance_id=? AND t.agent_host='openclaw'
                WHERE t.user_subject=? AND t.task_id IN ({placeholders})""",
                (account["account_id"], LEGACY_INSTANCE_ID, account["user_subject"], *task_ids)).fetchall()
        return {row["task_id"]: row["display_name"] for row in rows if row["display_name"]}

    def visible_chat_endpoints(self, account: dict) -> list[str]:
        _, endpoint_ids = self.view_task_scope(account)
        return list(endpoint_ids)

    def host_chat_history(self, binding: dict, *, limit: int) -> dict:
        with self._connect() as db:
            rows = db.execute("""SELECT entry_id AS id, role, text, created_at AS timestamp
                FROM user_timeline WHERE user_subject=? AND source_endpoint_id=? AND entry_type='chat_message'
                AND role IN ('assistant', 'user') ORDER BY sequence DESC LIMIT ?""",
                (binding["user_subject"], binding["endpoint_id"], min(max(int(limit), 1), 200))).fetchall()
        return {"messages": [dict(row) for row in reversed(rows)], "sessionId": None}

    def dispatch_binding(self, dispatch: dict) -> dict:
        with self._connect() as db:
            db.execute("BEGIN")
            binding = self.hosts.resolve(db, dispatch["account_id"], instance_id=dispatch["instance_id"],
                                         existing=True)
        if any(binding[key] != dispatch[field] for key, field in (
                ("host_type", "agent_host"), ("user_subject", "user_subject"), ("endpoint_key", "host_binding_ref"),
                ("endpoint_id", "origin_endpoint_id"), ("session_key", "conversation_ref"))):
            raise PermissionError("原请求的宿主绑定已变更。")
        return binding

    def create_host_dispatch(
        self,
        *,
        account_id: str,
        user_subject: str,
        agent_host: str,
        instance_id: str = LEGACY_INSTANCE_ID,
        host_binding_ref: str,
        origin_endpoint_id: str,
        conversation_ref: str,
        message_key: str,
        payload_hash: str,
        idempotency_key: str,
        attachment_refs: list[str] | None = None,
        deadline_seconds: int = 60,
    ) -> tuple[dict, bool]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return self._create_host_dispatch_in_connection(
                connection,
                account_id=account_id,
                user_subject=user_subject,
                agent_host=agent_host,
                instance_id=instance_id,
                host_binding_ref=host_binding_ref,
                origin_endpoint_id=origin_endpoint_id,
                conversation_ref=conversation_ref,
                message_key=message_key,
                payload_hash=payload_hash,
                idempotency_key=idempotency_key,
                attachment_refs=attachment_refs,
                deadline_seconds=deadline_seconds,
            )

    def _create_host_dispatch_in_connection(
        self,
        connection: sqlite3.Connection,
        *,
        account_id: str,
        user_subject: str,
        agent_host: str,
        instance_id: str = LEGACY_INSTANCE_ID,
        host_binding_ref: str,
        origin_endpoint_id: str,
        conversation_ref: str,
        message_key: str,
        payload_hash: str,
        idempotency_key: str,
        attachment_refs: list[str] | None = None,
        deadline_seconds: int = 60,
    ) -> tuple[dict, bool]:
        """Write dispatch and events without taking ownership of the transaction."""
        if not connection.in_transaction:
            raise RuntimeError("host dispatch requires an active transaction")
        account_id = _required_text(account_id, "account_id", 128)
        user_subject = _required_text(user_subject, "user_subject", 256)
        agent_host = _required_text(agent_host, "agent_host", 80)
        host_binding_ref = _required_text(
            host_binding_ref,
            "host_binding_ref",
            1024,
        )
        origin_endpoint_id = _required_text(
            origin_endpoint_id,
            "origin_endpoint_id",
            128,
        )
        conversation_ref = _required_text(
            conversation_ref,
            "conversation_ref",
            1024,
        )
        message_key = _required_text(message_key, "message_key", 768)
        payload_hash = _required_text(payload_hash, "payload_hash", 128)
        idempotency_key = _required_text(
            idempotency_key,
            "idempotency_key",
            128,
        )
        refs = [
            _required_text(value, "attachment_ref", 128)
            for value in list(attachment_refs or [])
        ]
        deadline_seconds = min(max(int(deadline_seconds), 5), 600)
        now = self._now()
        now_text = _format_time(now)
        deadline_at = _format_time(
            now + timedelta(seconds=deadline_seconds)
        )
        account = connection.execute(
            """
            SELECT * FROM workspace_accounts
            WHERE account_id = ? AND user_subject = ? AND state = 'active'
            """,
            (account_id, user_subject),
        ).fetchone()
        if account is None:
            raise WorkspaceLinkError(
                "workspace dispatch identity is not active"
            )
        existing = connection.execute(
            """
            SELECT * FROM agent_host_dispatches
            WHERE user_subject = ? AND agent_host = ?
              AND idempotency_key = ?
            """,
            (user_subject, agent_host, idempotency_key),
        ).fetchone()
        if existing is not None:
            if not hmac.compare_digest(
                str(existing["payload_hash"]),
                payload_hash,
            ):
                raise WorkspaceConflictError(
                    "IDEMPOTENCY_PAYLOAD_MISMATCH"
                )
            return _host_dispatch_from_row(existing), True

        placeholders = ",".join("?" for _ in _HOST_DISPATCH_ACTIVE_STATES)
        conversation_count = connection.execute(
            f"""
            SELECT COUNT(*) AS count FROM agent_host_dispatches
            WHERE user_subject = ? AND agent_host = ?
              AND conversation_ref = ? AND state IN ({placeholders})
            """,
            (
                user_subject,
                agent_host,
                conversation_ref,
                *sorted(_HOST_DISPATCH_ACTIVE_STATES),
            ),
        ).fetchone()
        if int(conversation_count["count"] or 0) >= 3:
            raise WorkspaceConflictError(
                "WORKSPACE_HOST_QUEUE_CONVERSATION_LIMIT"
            )
        user_count = connection.execute(
            f"""
            SELECT COUNT(*) AS count FROM agent_host_dispatches
            WHERE user_subject = ? AND state IN ({placeholders})
            """,
            (user_subject, *sorted(_HOST_DISPATCH_ACTIVE_STATES)),
        ).fetchone()
        if int(user_count["count"] or 0) >= 10:
            raise WorkspaceConflictError("WORKSPACE_HOST_QUEUE_USER_LIMIT")

        dispatch_id = str(uuid4())
        connection.execute(
            """
            INSERT INTO agent_host_dispatches (
                dispatch_id, account_id, user_subject, agent_host,
                instance_id, host_binding_ref, origin_endpoint_id, conversation_ref,
                message_key, payload_hash, idempotency_key,
                attachment_refs_json, state, attempt_count,
                retry_count, next_attempt_at, deadline_at,
                had_tool_activity,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 0, 0,
                      ?, ?, 0, ?, ?)
            """,
            (
                dispatch_id,
                account_id,
                user_subject,
                agent_host,
                instance_id,
                host_binding_ref,
                origin_endpoint_id,
                conversation_ref,
                message_key,
                payload_hash,
                idempotency_key,
                json.dumps(refs, separators=(",", ":")),
                now_text,
                deadline_at,
                now_text,
                now_text,
            ),
        )
        self._append_host_dispatch_event(
            connection,
            dispatch_id=dispatch_id,
            event_name="host_dispatch_created",
            payload={
                "type": "progress",
                "runId": idempotency_key,
                "kind": "system",
                "phase": "queued",
                "label": "请求已保存，正在连接智能体",
            },
            created_at=now_text,
        )
        row = connection.execute(
            "SELECT * FROM agent_host_dispatches WHERE dispatch_id = ?",
            (dispatch_id,),
        ).fetchone()
        return _host_dispatch_from_row(row), False

    def dispatch_for_result(self, task, account):
        """Find the original accepted chat run for one signed-in account and result."""
        with self._connect() as db:
            rows = db.execute("""SELECT * FROM agent_host_dispatches
                WHERE account_id=? AND user_subject=? AND agent_host=? AND accepted_run_id=?
                AND origin_endpoint_id=? AND conversation_ref=? LIMIT 2""",
                (account["account_id"],account["user_subject"],task["agent_host"],task["host_task_key"],
                 task["origin_endpoint_id"],task["active_conversation_ref"])).fetchall()
        if len(rows) > 1:
            raise PermissionError("任务来源存在歧义。")
        return _host_dispatch_from_row(rows[0]) if rows else None

    def get_host_dispatch(
        self,
        dispatch_id: str,
        *,
        user_subject: str | None = None,
    ) -> dict:
        with self._connect() as connection:
            if user_subject is None:
                row = connection.execute(
                    "SELECT * FROM agent_host_dispatches WHERE dispatch_id = ?",
                    (dispatch_id,),
                ).fetchone()
            else:
                row = connection.execute(
                    """
                    SELECT * FROM agent_host_dispatches
                    WHERE dispatch_id = ? AND user_subject = ?
                    """,
                    (dispatch_id, user_subject),
                ).fetchone()
        if row is None:
            raise KeyError(f"host dispatch not found: {dispatch_id}")
        return _host_dispatch_from_row(row)

    def skill_trial_for_turn(self, *, account_id: str, user_subject: str, turn_ref: str) -> dict | None:
        """Resolve only this grant's account and explicit turn, never the latest turn."""
        with self._connect() as connection:
            row = connection.execute('''SELECT dispatch_id FROM agent_host_dispatches
                WHERE account_id=? AND user_subject=? AND agent_host='openclaw' AND idempotency_key=?''',
                (account_id, user_subject, turn_ref)).fetchone()
        if row is None:
            return None
        return self.skill_trial_for_dispatch(row['dispatch_id'], user_subject=user_subject, account_id=account_id)

    def skill_trial_for_dispatch(self, dispatch_id: str, *, user_subject: str, account_id: str | None = None) -> dict | None:
        with self._connect() as connection:
            row = connection.execute('''SELECT d.*, t.text AS prompt, t.payload_json AS trial_payload
                FROM agent_host_dispatches d JOIN user_timeline t
                  ON t.user_subject=d.user_subject AND t.dedupe_key='message:' || d.message_key
                WHERE d.dispatch_id=? AND d.user_subject=?''', (dispatch_id, user_subject)).fetchone()
        if row is None or (account_id is not None and row['account_id'] != account_id):
            return None
        payload = json.loads(row['trial_payload'])
        if 'skillTrial' not in payload:
            return None
        snapshot = payload['skillTrial']
        trial = normalize_skill_trial({key: snapshot.get(key) for key in ('draft_id', 'expected_revision', 'profile')})
        if (not trial or json.loads(row['attachment_refs_json']) or not row['prompt']
                or len(row['prompt']) > 3000
                or not hmac.compare_digest(row['payload_hash'], _host_dispatch_payload_hash(row['prompt'], [], trial))):
            raise ValueError('短试用派发内容不匹配')
        return {**trial, 'name': str(snapshot.get('name') or trial['draft_id']),
                'prompt': row['prompt'], 'dispatch_id': row['dispatch_id'],
                'request_key': 'workspace-sample:' + row['dispatch_id']}

    def list_host_dispatches(
        self,
        *,
        user_subject: str,
        active_only: bool = False,
        limit: int = 100,
        instance_id: str | None = None,
    ) -> list[dict]:
        limit = min(max(int(limit), 1), 500)
        clauses = ["d.user_subject = ?"]
        parameters = [user_subject]
        if instance_id is not None:
            clauses.append("d.instance_id = ?")
            parameters.append(instance_id)
        direction = "DESC"
        if active_only:
            states = sorted(_HOST_DISPATCH_ACTIVE_STATES)
            clauses.append("d.state IN (" + ",".join("?" for _ in states) + ")")
            parameters.extend(states)
            direction = "ASC"
        with self._connect() as db:
            rows = db.execute(f"""
                SELECT d.*, (
                    SELECT CASE WHEN json_extract(e.payload_json,'$.status')='closed' THEN NULL
                        ELSE COALESCE(json_extract(e.payload_json,'$.cardRevision'),0) END
                    FROM agent_host_dispatch_events e WHERE e.dispatch_id=d.dispatch_id
                    AND e.event_name='host_progress' AND json_extract(e.payload_json,'$.kind')='private_interaction'
                    ORDER BY e.sequence DESC LIMIT 1
                ) AS private_card_revision FROM agent_host_dispatches d
                WHERE {" AND ".join(clauses)}
                ORDER BY d.created_at {direction} LIMIT ?
                """, (*parameters, limit)).fetchall()
        return [_host_dispatch_from_row(row) for row in rows]

    def list_host_dispatch_events(
        self,
        dispatch_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 200,
    ) -> list[dict]:
        after_sequence = max(int(after_sequence), 0)
        limit = min(max(int(limit), 1), 1000)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM agent_host_dispatch_events
                WHERE dispatch_id = ? AND sequence > ?
                ORDER BY sequence
                LIMIT ?
                """,
                (dispatch_id, after_sequence, limit),
            ).fetchall()
        return [_host_dispatch_event_from_row(row) for row in rows]

    def recover_host_dispatches(self) -> list[tuple[str, str]]:
        now = _format_time(self._now())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            stale = connection.execute(
                """
                SELECT * FROM agent_host_dispatches
                WHERE state IN (
                    'queued', 'waiting_host', 'dispatching',
                    'reconciling_acceptance', 'accepted'
                )
                ORDER BY created_at
                """
            ).fetchall()
            for row in stale:
                state = row["state"]
                if state == "dispatching":
                    state = (
                        "reconciling_acceptance"
                        if row["request_sent_at"]
                        else "waiting_host"
                    )
                connection.execute(
                    """
                    UPDATE agent_host_dispatches
                    SET state = ?, claim_owner = NULL, claim_token = NULL,
                        claim_expires_at = NULL, updated_at = ?
                    WHERE dispatch_id = ?
                    """,
                    (state, now, row["dispatch_id"]),
                )
                self._append_host_dispatch_event(
                    connection,
                    dispatch_id=row["dispatch_id"],
                    event_name="host_dispatch_recovered",
                    payload={
                        "type": "progress",
                        "runId": row["accepted_run_id"]
                        or row["idempotency_key"],
                        "kind": "system",
                        "phase": "recovered",
                        "label": "服务已恢复，正在继续原请求",
                    },
                    created_at=now,
                )
        return sorted({(row["account_id"], row["instance_id"]) for row in stale})

    def claim_next_host_dispatch(
        self,
        *,
        account_id: str,
        claim_owner: str,
        instance_id: str | None = None,
        lease_seconds: int = 360,
    ) -> dict | None:
        now_value = self._now()
        now = _format_time(now_value)
        expires = _format_time(
            now_value + timedelta(seconds=max(int(lease_seconds), 30))
        )
        scope = " AND instance_id = ?" if instance_id is not None else ""
        parameters = (account_id, instance_id) if instance_id is not None else (account_id,)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                f"""
                SELECT * FROM agent_host_dispatches
                WHERE account_id = ?{scope} AND state IN (
                    'queued', 'waiting_host', 'dispatching',
                    'reconciling_acceptance', 'accepted'
                )
                ORDER BY created_at, rowid
                LIMIT 1
                """,
                parameters,
            ).fetchone()
            if row is None:
                return None
            if (
                row["claim_token"]
                and row["claim_expires_at"]
                and _parse_time(row["claim_expires_at"]) > now_value
            ):
                return None
            if (
                row["state"] in {"waiting_host", "reconciling_acceptance", "accepted"}
                and _parse_time(row["next_attempt_at"]) > now_value
            ):
                return None
            token = str(uuid4())
            next_state = (
                "dispatching"
                if row["state"] in {"queued", "waiting_host"}
                else row["state"]
            )
            connection.execute(
                """
                UPDATE agent_host_dispatches
                SET state = ?, claim_owner = ?, claim_token = ?,
                    claim_expires_at = ?, updated_at = ?
                WHERE dispatch_id = ?
                """,
                (
                    next_state,
                    claim_owner,
                    token,
                    expires,
                    now,
                    row["dispatch_id"],
                ),
            )
            if next_state == "dispatching" and row["state"] != "dispatching":
                self._append_host_dispatch_event(
                    connection,
                    dispatch_id=row["dispatch_id"],
                    event_name="host_dispatching",
                    payload={
                        "type": "progress",
                        "runId": row["idempotency_key"],
                        "kind": "system",
                        "phase": "dispatching",
                        "label": "正在交给智能体处理",
                    },
                    created_at=now,
                )
            claimed = connection.execute(
                "SELECT * FROM agent_host_dispatches WHERE dispatch_id = ?",
                (row["dispatch_id"],),
            ).fetchone()
        return _host_dispatch_from_row(claimed)

    def record_host_dispatch_attempt(
        self,
        dispatch_id: str,
        *,
        claim_token: str,
    ) -> dict:
        now = _format_time(self._now())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_claimed_host_dispatch(
                connection,
                dispatch_id,
                claim_token,
            )
            connection.execute(
                """
                UPDATE agent_host_dispatches
                SET state = 'dispatching',
                    attempt_count = attempt_count + 1,
                    request_sent_at = ?, updated_at = ?
                WHERE dispatch_id = ? AND claim_token = ?
                """,
                (now, now, dispatch_id, claim_token),
            )
            self._append_host_dispatch_event(
                connection,
                dispatch_id=dispatch_id,
                event_name="host_dispatch_attempted",
                payload={
                    "type": "progress",
                    "runId": row["idempotency_key"],
                    "kind": "system",
                    "phase": "dispatching",
                    "label": "正在交给智能体处理",
                },
                created_at=now,
            )
            updated = connection.execute(
                "SELECT * FROM agent_host_dispatches WHERE dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
        return _host_dispatch_from_row(updated)

    def append_host_dispatch_stream_event(
        self,
        dispatch_id: str,
        *,
        claim_token: str,
        event_name: str,
        payload: dict,
        had_tool_activity: bool = False,
    ) -> dict:
        now = _format_time(self._now())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._select_claimed_host_dispatch(
                connection,
                dispatch_id,
                claim_token,
            )
            if had_tool_activity:
                connection.execute(
                    """
                    UPDATE agent_host_dispatches
                    SET had_tool_activity = 1, updated_at = ?
                    WHERE dispatch_id = ? AND claim_token = ?
                    """,
                    (now, dispatch_id, claim_token),
                )
            self._append_host_dispatch_event(
                connection,
                dispatch_id=dispatch_id,
                event_name=event_name,
                payload=payload,
                created_at=now,
            )
            row = connection.execute(
                "SELECT * FROM agent_host_dispatches WHERE dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
            if row is not None:
                mark_transaction_change(connection, user_subject=row["user_subject"], topics=("dispatch",))
        return _host_dispatch_from_row(row)

    def mark_host_dispatch_waiting(
        self,
        dispatch_id: str,
        *,
        claim_token: str,
        error_code: str,
        delay_seconds: float,
    ) -> dict:
        now_value = self._now()
        now = _format_time(now_value)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_claimed_host_dispatch(
                connection,
                dispatch_id,
                claim_token,
            )
            if _parse_time(row["deadline_at"]) <= now_value:
                self._finish_host_dispatch_in_connection(
                    connection,
                    row=row,
                    state="expired",
                    error_code="HOST_ACCEPT_TIMEOUT",
                    event={
                        "type": "chat",
                        "runId": row["idempotency_key"],
                        "state": "error",
                        "text": (
                            "连接暂未恢复，本次请求未进入业务系统，"
                            "请稍后重试。"
                        ),
                        "safeToRetry": True,
                    },
                    now=now,
                )
            else:
                next_attempt = _format_time(
                    min(
                        _parse_time(row["deadline_at"]),
                        now_value
                        + timedelta(seconds=max(float(delay_seconds), 0.1)),
                    )
                )
                connection.execute(
                    """
                    UPDATE agent_host_dispatches
                    SET state = 'waiting_host', retry_count = retry_count + 1,
                        next_attempt_at = ?,
                        claim_owner = NULL, claim_token = NULL,
                        claim_expires_at = NULL, last_error_code = ?,
                        request_sent_at = NULL, updated_at = ?
                    WHERE dispatch_id = ? AND claim_token = ?
                    """,
                    (
                        next_attempt,
                        str(error_code or "HOST_TRANSPORT_UNAVAILABLE")[:128],
                        now,
                        dispatch_id,
                        claim_token,
                    ),
                )
                self._append_host_dispatch_event(
                    connection,
                    dispatch_id=dispatch_id,
                    event_name="host_waiting",
                    payload={
                        "type": "progress",
                        "runId": row["idempotency_key"],
                        "kind": "system",
                        "phase": "waiting_host",
                        "label": (
                            "智能体连接正在恢复，恢复后会自动继续"
                        ),
                    },
                    created_at=now,
                )
            updated = connection.execute(
                "SELECT * FROM agent_host_dispatches WHERE dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
        return _host_dispatch_from_row(updated)

    def mark_host_dispatch_reconciling(
        self,
        dispatch_id: str,
        *,
        claim_token: str,
        error_code: str,
    ) -> dict:
        now = _format_time(self._now())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_claimed_host_dispatch(
                connection,
                dispatch_id,
                claim_token,
            )
            connection.execute(
                """
                UPDATE agent_host_dispatches
                SET state = 'reconciling_acceptance', last_error_code = ?,
                    updated_at = ?
                WHERE dispatch_id = ? AND claim_token = ?
                """,
                (str(error_code or "HOST_ACCEPTANCE_UNKNOWN")[:128], now,
                 dispatch_id, claim_token),
            )
            self._append_host_dispatch_event(
                connection,
                dispatch_id=dispatch_id,
                event_name="host_acceptance_reconciling",
                payload={
                    "type": "progress",
                    "runId": row["idempotency_key"],
                    "kind": "system",
                    "phase": "reconciling_acceptance",
                    "label": "正在确认智能体是否已接收",
                },
                created_at=now,
            )
            updated = connection.execute(
                "SELECT * FROM agent_host_dispatches WHERE dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
        return _host_dispatch_from_row(updated)

    def defer_host_dispatch_reconciliation(
        self,
        dispatch_id: str,
        *,
        claim_token: str,
        error_code: str,
        delay_seconds: float,
    ) -> dict:
        now_value = self._now()
        now = _format_time(now_value)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_claimed_host_dispatch(
                connection,
                dispatch_id,
                claim_token,
            )
            if _parse_time(row["deadline_at"]) <= now_value:
                self._finish_host_dispatch_in_connection(
                    connection,
                    row=row,
                    state="acceptance_unknown",
                    error_code="HOST_ACCEPTANCE_UNKNOWN",
                    event={
                        "type": "chat",
                        "runId": row["idempotency_key"],
                        "state": "error",
                        "text": (
                            "无法确认智能体是否已接收，已停止重发，"
                            "请等待系统核对。"
                        ),
                        "safeToRetry": False,
                    },
                    now=now,
                )
            else:
                next_attempt = _format_time(
                    min(
                        _parse_time(row["deadline_at"]),
                        now_value
                        + timedelta(seconds=max(float(delay_seconds), 0.1)),
                    )
                )
                connection.execute(
                    """
                    UPDATE agent_host_dispatches
                    SET state = 'reconciling_acceptance',
                        next_attempt_at = ?, claim_owner = NULL,
                        claim_token = NULL, claim_expires_at = NULL,
                        last_error_code = ?, updated_at = ?
                    WHERE dispatch_id = ? AND claim_token = ?
                    """,
                    (
                        next_attempt,
                        str(error_code or "HOST_ACCEPTANCE_UNKNOWN")[:128],
                        now,
                        dispatch_id,
                        claim_token,
                    ),
                )
                self._append_host_dispatch_event(
                    connection,
                    dispatch_id=dispatch_id,
                    event_name="host_acceptance_reconciling",
                    payload={
                        "type": "progress",
                        "runId": row["idempotency_key"],
                        "kind": "system",
                        "phase": "reconciling_acceptance",
                        "label": "正在确认智能体是否已接收",
                    },
                    created_at=now,
                )
            updated = connection.execute(
                "SELECT * FROM agent_host_dispatches WHERE dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
        return _host_dispatch_from_row(updated)

    def mark_host_dispatch_accepted(
        self,
        dispatch_id: str,
        *,
        claim_token: str,
        run_id: str,
        status: str = "started",
        recovered_from_run_id: str | None = None,
    ) -> dict:
        run_id = _required_text(run_id, "run_id", 256)
        now = _format_time(self._now())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_claimed_host_dispatch(
                connection,
                dispatch_id,
                claim_token,
            )
            if row["accepted_run_id"] and row["accepted_run_id"] != run_id:
                # The gateway only emits this link after confirmed abort and
                # authoritative zero-tool evidence for the startup attempt.
                base = row["idempotency_key"]
                suffix = "-recovery-1-" + hashlib.sha256(f"{base}:1".encode()).hexdigest()[:12]
                expected_recovery = base[:128 - len(suffix)] + suffix
                if (recovered_from_run_id != row["accepted_run_id"]
                    or row["had_tool_activity"]
                    or run_id != expected_recovery):
                    raise WorkspaceConflictError("HOST_ACCEPT_DUPLICATE_RUN_VIOLATION")
            connection.execute(
                """
                UPDATE agent_host_dispatches
                SET state = 'accepted', accepted_run_id = ?, accepted_at = ?,
                    last_error_code = NULL, updated_at = ?
                WHERE dispatch_id = ? AND claim_token = ?
                """,
                (run_id, now, now, dispatch_id, claim_token),
            )
            self._append_host_dispatch_event(
                connection,
                dispatch_id=dispatch_id,
                event_name="host_accepted",
                payload={
                    "type": "accepted",
                    "runId": run_id,
                    "status": status,
                    **({"recoveredFromRunId": recovered_from_run_id} if recovered_from_run_id else {}),
                },
                created_at=now,
            )
            # A fast worker can finish an OA read before the gateway's acceptance arrives.
            # Join on the original run once it is authoritative; either event order may project it.
            if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_query_destinations'").fetchone():
                terminal = connection.execute("""SELECT t.* FROM agent_tasks t
                    JOIN workspace_query_destinations p ON p.subject=t.user_subject AND p.source=t.origin_endpoint_id
                    JOIN user_timeline q ON q.entry_id=p.question_id AND q.dedupe_key='message:'||?
                    WHERE t.user_subject=? AND t.agent_host=? AND t.origin_endpoint_id=? AND
                        t.active_conversation_ref=? AND t.host_task_key=?""", (row["message_key"], row["user_subject"],
                        row["agent_host"], row["origin_endpoint_id"], row["conversation_ref"], run_id)).fetchone()
                if terminal:
                    from agentbridge.core.commit_notifications import mark_transaction_change
                    from agentbridge.core.workspace_query_delivery import project
                    project(connection, terminal)
                    mark_transaction_change(connection, user_subject=row["user_subject"], topics=("notifications",))
            updated = connection.execute(
                "SELECT * FROM agent_host_dispatches WHERE dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
        return _host_dispatch_from_row(updated)

    def defer_host_dispatch_result(
        self, dispatch_id: str, *, claim_token: str,
        had_tool_activity: bool = False, delay_seconds: float = 10,
    ) -> dict:
        """Release the observation lease without making an accepted run resendable."""
        now_value = self._now()
        now = _format_time(now_value)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_claimed_host_dispatch(connection, dispatch_id, claim_token)
            if row["state"] != "accepted":
                raise WorkspaceConflictError("HOST_DISPATCH_NOT_ACCEPTED")
            connection.execute(
                """UPDATE agent_host_dispatches
                   SET next_attempt_at = ?, claim_owner = NULL, claim_token = NULL,
                       claim_expires_at = NULL, updated_at = ?,
                       last_error_code = 'HOST_RUN_RESULT_PENDING',
                       had_tool_activity = MAX(had_tool_activity, ?)
                   WHERE dispatch_id = ? AND claim_token = ?""",
                (_format_time(now_value + timedelta(seconds=max(delay_seconds, 0.1))),
                 now, int(had_tool_activity), dispatch_id, claim_token),
            )
            if row["last_error_code"] != "HOST_RUN_RESULT_PENDING":
                self._append_host_dispatch_event(
                    connection, dispatch_id=dispatch_id, event_name="host_result_reconciling",
                    payload={"type": "progress", "runId": row["accepted_run_id"],
                             "kind": "system", "phase": "reconciling_result",
                             "label": "请求已接收，正在恢复结果；不会重复执行"},
                    created_at=now,
                )
            updated = connection.execute(
                "SELECT * FROM agent_host_dispatches WHERE dispatch_id = ?", (dispatch_id,)
            ).fetchone()
        return _host_dispatch_from_row(updated)

    def host_dispatch_result_deadline_passed(self, dispatch: dict) -> bool:
        # The pre-accept deadline must not truncate a running host request.
        accepted = _parse_time(dispatch["accepted_at"] or dispatch["created_at"])
        return self._now() >= accepted + timedelta(minutes=30)

    def finish_host_dispatch(
        self,
        dispatch_id: str,
        *,
        claim_token: str,
        state: str,
        event: dict,
        error_code: str | None = None,
    ) -> dict:
        if state not in _HOST_DISPATCH_TERMINAL_STATES:
            raise ValueError("host dispatch terminal state is invalid")
        now = _format_time(self._now())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_claimed_host_dispatch(
                connection,
                dispatch_id,
                claim_token,
            )
            self._finish_host_dispatch_in_connection(
                connection,
                row=row,
                state=state,
                error_code=error_code,
                event=event,
                now=now,
            )
            # Transactional outbox: a crash after completion cannot lose opted-in
            # method capture. Standalone stores without the workbench stay compatible.
            source = None
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name='user_timeline'").fetchone():
                source = connection.execute('SELECT payload_json FROM user_timeline WHERE user_subject=? AND dedupe_key=?',
                                            (row['user_subject'], 'message:' + row['message_key'])).fetchone()
            is_skill_trial = source is not None and 'skillTrial' in json.loads(source['payload_json'])
            if state == 'completed' and event.get('text') and not is_skill_trial and connection.execute("SELECT 1 FROM sqlite_master WHERE name='skill_auto_capture'").fetchone():
                from agentbridge.core.skill_workbench import SkillWorkbench
                if SkillWorkbench._auto_allowed(connection, row['user_subject'], 'workspace:' + row['account_id']):
                    # Shared turns are revocable. The outbox carries only the dispatch reference.
                    answer = "" if row["idempotency_key"].startswith("shared:") else str(event["text"])[:12000]
                    connection.execute('INSERT OR IGNORE INTO skill_auto_capture VALUES (?,?,?,?,?)',
                        (dispatch_id, row['user_subject'], answer, 'queued', now))
            updated = connection.execute(
                "SELECT * FROM agent_host_dispatches WHERE dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
        return _host_dispatch_from_row(updated)

    def host_dispatch_work_pending(self, account_id: str, instance_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM agent_host_dispatches
                WHERE account_id = ? AND instance_id = ? AND state IN (
                    'queued', 'waiting_host', 'dispatching',
                    'reconciling_acceptance', 'accepted'
                )
                LIMIT 1
                """,
                (account_id, instance_id),
            ).fetchone()
        return row is not None

    def host_dispatch_deadline_passed(self, dispatch: dict) -> bool:
        return _parse_time(str(dispatch["deadline_at"])) <= self._now()

    def stop_shared_openclaw(self, dispatch: dict) -> str:
        """Close the exact shared Web run before contacting a potentially busy Gateway."""
        run = dispatch["accepted_run_id"]
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT * FROM agent_host_dispatches WHERE dispatch_id=? AND account_id=?
                   AND user_subject=? AND agent_host='openclaw' AND instance_id=?
                   AND origin_endpoint_id=? AND host_binding_ref=? AND conversation_ref=?
                   AND accepted_run_id=? AND idempotency_key=? AND request_sent_at IS NOT NULL""",
                (dispatch["dispatch_id"], dispatch["account_id"], dispatch["user_subject"], LEGACY_INSTANCE_ID,
                 dispatch["origin_endpoint_id"], dispatch["host_binding_ref"], dispatch["conversation_ref"], run, run),
            ).fetchone()
            if not row or not run.startswith("shared:") or row["state"] not in ("accepted", "completed"):
                raise WorkspaceConflictError("HOST_DISPATCH_CANCEL_NOT_ALLOWED")
            turns = db.execute("SELECT * FROM conversation_turns WHERE dispatch=?", (row["dispatch_id"],)).fetchall()
            if len(turns) != 1:
                raise WorkspaceConflictError("HOST_DISPATCH_CANCEL_NOT_ALLOWED")
            turn = turns[0]
            if (turn["channel"] != "web" or turn["host"] != "openclaw" or turn["instance"] != row["instance_id"]
                    or turn["endpoint"] != row["origin_endpoint_id"] or turn["subject"] != row["user_subject"]
                    or turn["request_key"] != run or turn["run"] not in (None, run)):
                raise WorkspaceConflictError("HOST_DISPATCH_CANCEL_NOT_ALLOWED")
            if turn["state"] == "answered" and turn["run"] == run:
                return "completed"
            if row["state"] != "accepted" or turn["state"] not in ("queued", "running"):
                raise WorkspaceConflictError("HOST_DISPATCH_CANCEL_NOT_ALLOWED")
            self._finish_host_dispatch_in_connection(
                db, row=row, state="stopped", error_code=None, now=_format_time(self._now()),
                event={"type": "chat", "runId": run, "state": "aborted", "safeToRetry": False},
            )
            mark_transaction_change(db, user_subject=row["user_subject"], topics=("conversation",))
        return "stopped"

    def cancel_host_dispatch(
        self,
        dispatch_id: str,
        *,
        user_subject: str,
    ) -> dict:
        now = _format_time(self._now())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT * FROM agent_host_dispatches
                WHERE dispatch_id = ? AND user_subject = ?
                """,
                (dispatch_id, user_subject),
            ).fetchone()
            if row is None:
                raise KeyError(f"host dispatch not found: {dispatch_id}")
            if row["state"] == "canceled":
                return _host_dispatch_from_row(row)
            if row["state"] not in {"queued", "waiting_host"}:
                raise WorkspaceConflictError(
                    "HOST_DISPATCH_CANCEL_NOT_ALLOWED"
                )
            self._finish_host_dispatch_in_connection(
                connection,
                row=row,
                state="canceled",
                error_code="HOST_DISPATCH_CANCELED",
                event={
                    "type": "chat",
                    "runId": row["idempotency_key"],
                    "state": "aborted",
                    "text": "已取消等待，本次请求未进入业务系统。",
                    "safeToRetry": True,
                },
                now=now,
            )
            updated = connection.execute(
                "SELECT * FROM agent_host_dispatches WHERE dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
        return _host_dispatch_from_row(updated)

    def _select_claimed_host_dispatch(
        self,
        connection: sqlite3.Connection,
        dispatch_id: str,
        claim_token: str,
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT * FROM agent_host_dispatches
            WHERE dispatch_id = ? AND claim_token = ?
            """,
            (dispatch_id, claim_token),
        ).fetchone()
        if row is None:
            raise WorkspaceConflictError("HOST_DISPATCH_CLAIM_LOST")
        return row

    def _finish_host_dispatch_in_connection(
        self,
        connection: sqlite3.Connection,
        *,
        row: sqlite3.Row,
        state: str,
        error_code: str | None,
        event: dict,
        now: str,
    ) -> None:
        connection.execute(
            """
            UPDATE agent_host_dispatches
            SET state = ?, last_error_code = ?, finished_at = ?,
                claim_owner = NULL, claim_token = NULL,
                claim_expires_at = NULL, updated_at = ?
            WHERE dispatch_id = ?
            """,
            (
                state,
                str(error_code)[:128] if error_code else None,
                now,
                now,
                row["dispatch_id"],
            ),
        )
        from agentbridge.workspace.workspace_dispatch_terminal import record
        if row["idempotency_key"].startswith("shared:"):
            from agentbridge.core.conversation_turns import terminal
            event = terminal(connection, row["dispatch_id"], event)
        else:
            event = record(connection, row, state, event, now, error_code=error_code)
        self._append_host_dispatch_event(
            connection,
            dispatch_id=row["dispatch_id"],
            event_name=f"host_dispatch_{state}",
            payload=event,
            created_at=now,
        )
        mark_transaction_change(connection, user_subject=row["user_subject"], topics=("dispatch",))

    def _append_host_dispatch_event(
        self,
        connection: sqlite3.Connection,
        *,
        dispatch_id: str,
        event_name: str,
        payload: dict,
        created_at: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO agent_host_dispatch_events (
                event_id, dispatch_id, event_name, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                dispatch_id,
                _required_text(event_name, "event_name", 128),
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                created_at,
            ),
        )

    def _now(self) -> datetime:
        value = self.clock()
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


def _account_from_row(row: sqlite3.Row) -> dict:
    return {
        "account_id": row["account_id"],
        "username": row["username"],
        "user_subject": row["user_subject"],
        "endpoint_id": row["endpoint_id"],
        "endpoint_key": row["endpoint_key"],
        "openclaw_session_key": row["openclaw_session_key"],
        "state": row["state"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_login_at": row["last_login_at"],
    }


def _link_from_row(row: sqlite3.Row) -> dict:
    return {
        "challenge_id": row["challenge_id"],
        "state": row["state"],
        "user_subject": row["user_subject"],
        "approver_endpoint_id": row["approver_endpoint_id"],
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "confirmed_at": row["confirmed_at"],
        "consumed_at": row["consumed_at"],
    }


def _host_dispatch_from_row(row: sqlite3.Row) -> dict:
    try:
        attachment_refs = json.loads(row["attachment_refs_json"])
    except (json.JSONDecodeError, TypeError):
        attachment_refs = []
    return {
        "dispatch_id": row["dispatch_id"],
        "account_id": row["account_id"],
        "user_subject": row["user_subject"],
        "agent_host": row["agent_host"],
        "instance_id": row["instance_id"],
        "has_private_card": "private_card_revision" in row.keys() and row["private_card_revision"] is not None,
        "card_revision": row["private_card_revision"] if "private_card_revision" in row.keys() else None,
        "host_binding_ref": row["host_binding_ref"],
        "origin_endpoint_id": row["origin_endpoint_id"],
        "conversation_ref": row["conversation_ref"],
        "message_key": row["message_key"],
        "payload_hash": row["payload_hash"],
        "idempotency_key": row["idempotency_key"],
        "attachment_refs": (
            attachment_refs if isinstance(attachment_refs, list) else []
        ),
        "state": row["state"],
        "accepted_run_id": row["accepted_run_id"],
        "attempt_count": int(row["attempt_count"]),
        "retry_count": int(row["retry_count"]),
        "request_sent_at": row["request_sent_at"],
        "next_attempt_at": row["next_attempt_at"],
        "deadline_at": row["deadline_at"],
        "claim_owner": row["claim_owner"],
        "claim_token": row["claim_token"],
        "claim_expires_at": row["claim_expires_at"],
        "last_error_code": row["last_error_code"],
        "had_tool_activity": bool(row["had_tool_activity"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "accepted_at": row["accepted_at"],
        "finished_at": row["finished_at"],
    }


def _host_dispatch_event_from_row(row: sqlite3.Row) -> dict:
    try:
        payload = json.loads(row["payload_json"])
    except (json.JSONDecodeError, TypeError):
        payload = {}
    return {
        "sequence": int(row["sequence"]),
        "event_id": row["event_id"],
        "dispatch_id": row["dispatch_id"],
        "event_name": row["event_name"],
        "payload": payload if isinstance(payload, dict) else {},
        "created_at": row["created_at"],
    }


def _validate_username(value: str) -> str:
    normalized = str(value or "").strip()
    if not _USERNAME_RE.fullmatch(normalized):
        raise ValueError(
            "username must start with a letter and contain 3-64 letters, digits, dots, underscores, or hyphens"
        )
    return normalized


def _hash_password(password: str) -> str:
    password = str(password or "")
    if len(password) < _PASSWORD_MIN_LENGTH:
        raise ValueError(
            f"password must contain at least {_PASSWORD_MIN_LENGTH} characters"
        )
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=32,
    )
    return "$".join(
        (
            "scrypt",
            str(_SCRYPT_N),
            str(_SCRYPT_R),
            str(_SCRYPT_P),
            base64.urlsafe_b64encode(salt).decode("ascii"),
            base64.urlsafe_b64encode(digest).decode("ascii"),
        )
    )


def _verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, n, r, p, salt, expected = encoded.split("$", 5)
        if algorithm != "scrypt":
            return False
        digest = hashlib.scrypt(
            str(password or "").encode("utf-8"),
            salt=base64.urlsafe_b64decode(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=32,
        )
        return hmac.compare_digest(
            digest,
            base64.urlsafe_b64decode(expected),
        )
    except (ValueError, TypeError):
        return False


def _required_text(value: object, name: str, maximum: int) -> str:
    if not isinstance(value, (str, int)):
        raise ValueError(f"{name} is required")
    normalized = str(value).strip()
    if not normalized or len(normalized) > maximum:
        raise ValueError(f"{name} is invalid")
    return normalized


def _sha256(value: str) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


def _format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(
        timezone.utc
    )


def _host_dispatch_payload_hash(
    message: str,
    attachments: list[dict],
    skill_trial: dict | None = None,
    continuation_task_id: str | None = None,
    skill_choice: dict | None = None,
    conversation: dict | None = None,
) -> str:
    canonical = {
        "message": message,
        "attachments": [
            {
                "attachmentId": item["attachment_id"],
                "contentHash": item["content_hash"],
                "mimeType": item["content_type"],
                "fileName": item["filename"],
            }
            for item in attachments
        ],
    }
    if conversation:
        canonical["conversation"] = conversation
    if continuation_task_id:
        canonical['continuationTaskId'] = continuation_task_id
    if skill_trial is not None:
        canonical['skillTrial'] = skill_trial
    if skill_choice is not None:
        canonical['skillChoice'] = skill_choice
    encoded = json.dumps(
        canonical,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def normalize_skill_trial(value: object) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {'draft_id', 'expected_revision', 'profile'}:
        raise ValueError('短试用参数无效')
    if type(value['expected_revision']) is not int or value['expected_revision'] < 1:
        raise ValueError('短试用需要有效修订号')
    if any(not isinstance(value[key], str) or not value[key].strip() or len(value[key]) > 128
           for key in ('draft_id', 'profile')):
        raise ValueError('短试用草稿或模式无效')
    return {'draft_id': value['draft_id'].strip(), 'expected_revision': value['expected_revision'],
            'profile': value['profile'].strip()}
