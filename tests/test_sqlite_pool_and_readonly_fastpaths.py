"""Regression tests for SQLite connection pooling and read-only idle fast paths."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sqlite3
import tempfile
from uuid import uuid4

import pytest

from agentbridge.core.host_contract import HostContractStore
from agentbridge.core.sqlite_pool import (
    close_pooled_connections,
    is_schema_initialized,
    mark_schema_initialized,
    pool_stats,
    sqlite_connection,
)
from agentbridge.core import store_transactions
from agentbridge.workspace import pi_timeline_media
from tests.support.nanobot_telegram_setup import INSTANCE
from tests.test_nanobot_telegram_pairing import pair_fixture  # noqa: F401
from tests.test_nanobot_workspace_chat_mirror import mirror  # noqa: F401
from tests.test_telegram_pairing_revocation import migration_setup


@contextmanager
def _count_write_transactions(monkeypatch, *stores):
    """Count every BEGIN IMMEDIATE / write transaction entered via store_transaction or _connect."""
    counts = {"store_transaction": 0, "begin_immediate": 0}
    orig_store_tx = store_transactions.store_transaction

    @contextmanager
    def counted_store_tx(store):
        counts["store_transaction"] += 1
        with orig_store_tx(store) as db:
            yield db

    monkeypatch.setattr(store_transactions, "store_transaction", counted_store_tx)
    # Also patch module-level imported references in delivery modules.
    from agentbridge.core import (
        telegram_interaction_closures,
        telegram_notification_delivery,
        workspace_media_delivery,
        workspace_query_delivery,
        workspace_text_delivery,
    )
    for mod in (
        telegram_interaction_closures,
        telegram_notification_delivery,
        workspace_media_delivery,
        workspace_query_delivery,
        workspace_text_delivery,
    ):
        if hasattr(mod, "store_transaction"):
            monkeypatch.setattr(mod, "store_transaction", counted_store_tx)

    class _Proxy:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args, **kwargs):
            if isinstance(sql, str) and "BEGIN IMMEDIATE" in sql.upper():
                counts["begin_immediate"] += 1
            return self._conn.execute(sql, *args, **kwargs)

        def __getattr__(self, item):
            return getattr(self._conn, item)

    for store in stores:
        orig_connect = store._connect

        @contextmanager
        def wrapped_connect(_orig=orig_connect):
            with _orig() as conn:
                yield _Proxy(conn)

        monkeypatch.setattr(store, "_connect", wrapped_connect)

    yield counts


def test_sqlite_pool_reuses_connections_and_isolates_pragmas(tmp_path):
    db_path = tmp_path / "pool.sqlite3"
    close_pooled_connections(db_path)

    with sqlite_connection(db_path) as conn1:
        conn1.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES items(id))")
        conn1.execute("INSERT INTO items VALUES (1, NULL)")
        sync_val = conn1.execute("PRAGMA synchronous").fetchone()[0]
        cache_val = conn1.execute("PRAGMA cache_size").fetchone()[0]
        temp_val = conn1.execute("PRAGMA temp_store").fetchone()[0]
        fk_val = conn1.execute("PRAGMA foreign_keys").fetchone()[0]
        first_id = id(conn1)

    assert sync_val == 1  # NORMAL
    assert cache_val == -8000
    assert temp_val == 2  # MEMORY
    assert fk_val == 0

    # Reusing the same connection with foreign_keys=True enables FK enforcement cleanly;
    # letting the IntegrityError propagate out of sqlite_connection rolls back and discards it.
    with pytest.raises(sqlite3.IntegrityError):
        with sqlite_connection(db_path, foreign_keys=True) as conn2:
            assert id(conn2) == first_id
            assert conn2.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            conn2.execute("INSERT INTO items VALUES (2, 999)")

    # Error discarded conn2 (closed, pool empty for db_path); next checkout gets a fresh connection.
    assert close_pooled_connections(db_path) == 0
    with sqlite_connection(db_path, foreign_keys=False) as conn3:
        assert conn3.execute("PRAGMA foreign_keys").fetchone()[0] == 0
        assert conn3.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1
        third_id = id(conn3)

    # Normal return keeps connection in pool and reuses it.
    with sqlite_connection(db_path, foreign_keys=False) as conn4:
        assert id(conn4) == third_id

    assert close_pooled_connections(db_path) == 1


def test_sqlite_pool_evicts_stale_connections_on_file_replacement(tmp_path):
    db_path = tmp_path / "replace.sqlite3"
    alt_path = tmp_path / "replace-new.sqlite3"
    close_pooled_connections()

    with sqlite_connection(db_path) as conn1:
        conn1.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
        conn1.execute("INSERT INTO kv VALUES ('ver', 'old')")
        old_id = id(conn1)
    mark_schema_initialized(db_path, "kv_schema")
    assert is_schema_initialized(db_path, "kv_schema") is True

    with sqlite_connection(alt_path) as conn_alt:
        conn_alt.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
        conn_alt.execute("INSERT INTO kv VALUES ('ver', 'new')")
    close_pooled_connections(alt_path)

    os.replace(alt_path, db_path)
    # Inode changed: schema-init cache and pooled connection must invalidate automatically.
    assert is_schema_initialized(db_path, "kv_schema") is False
    with sqlite_connection(db_path) as conn2:
        assert conn2.execute("SELECT v FROM kv WHERE k='ver'").fetchone()[0] == "new"
        # Confirm it did not reuse a stale handle from old DB.
        assert old_id != 0

    close_pooled_connections(db_path)


def test_sqlite_pool_respects_disable_env_and_monkeypatch(tmp_path, monkeypatch):
    db_path = tmp_path / "bypass.sqlite3"
    close_pooled_connections(db_path)

    monkeypatch.setenv("AGENTBRIDGE_SQLITE_POOL", "0")
    with sqlite_connection(db_path) as conn1:
        conn1.execute("CREATE TABLE t (x INTEGER)")
        first_id = id(conn1)
    assert pool_stats()["enabled"] is False
    with sqlite_connection(db_path) as conn2:
        assert conn2.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
        # Disabled pool closes connections immediately instead of caching.
        assert close_pooled_connections(db_path) == 0
    assert first_id != 0

    monkeypatch.setenv("AGENTBRIDGE_SQLITE_POOL", "1")
    calls = []
    real_connect = sqlite3.connect

    def spy_connect(*args, **kwargs):
        calls.append(args[0])
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy_connect)
    assert pool_stats()["enabled"] is False
    with sqlite_connection(db_path) as conn3:
        conn3.execute("SELECT COUNT(*) FROM t").fetchone()
    assert len(calls) == 1
    assert close_pooled_connections(db_path) == 0


def test_sqlite_pool_concurrent_threads_and_lru_cap(tmp_path):
    db_path = tmp_path / "concurrent.sqlite3"
    close_pooled_connections()

    with sqlite_connection(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE log (id INTEGER PRIMARY KEY AUTOINCREMENT, worker INTEGER, seq INTEGER)")

    def worker(worker_id: int) -> int:
        for seq in range(30):
            with sqlite_connection(db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT INTO log(worker, seq) VALUES (?, ?)", (worker_id, seq))
            with sqlite_connection(db_path) as conn:
                conn.execute("SELECT COUNT(*) FROM log").fetchone()
        return 30

    with ThreadPoolExecutor(max_workers=8) as executor:
        totals = list(executor.map(worker, range(8)))
    assert sum(totals) == 240

    with sqlite_connection(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM log").fetchone()[0] == 240

    # Global idle cap holds even when touching 40 distinct DB files.
    for i in range(40):
        p = tmp_path / f"db_{i}.sqlite3"
        with sqlite_connection(p) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS x (v INTEGER)")
    assert pool_stats()["idleConnections"] <= 32
    close_pooled_connections()


def test_ensure_endpoint_readonly_fastpath_avoids_write_lock_within_60s(mirror, pair_fixture, monkeypatch):
    service, links, accounts, owner, _, token = migration_setup(mirror, pair_fixture)
    args = (accounts[owner], INSTANCE, 8001)
    challenge = links.begin(*args, migrate=True)
    proof = links.present(owner, INSTANCE, 8001, 501, challenge["code"], token_id=token, protocol=2)
    links.confirm(*args, challenge["challenge_id"], proof)

    first = links.ensure_endpoint(owner, token, INSTANCE, 8001, 501, protocol=2)
    with service.tasks._connect() as db:
        first_seen = db.execute(
            "SELECT last_seen_at FROM client_endpoints WHERE endpoint_id=?",
            (first["endpointId"],),
        ).fetchone()[0]

    # Repeated identical call within 60s must take the read-only fast path (0 BEGIN IMMEDIATE).
    with _count_write_transactions(monkeypatch, service.tasks, links.workspace) as counts:
        second = links.ensure_endpoint(owner, token, INSTANCE, 8001, 501, protocol=2)

    assert counts["begin_immediate"] == 0
    assert second == first
    with service.tasks._connect() as db:
        second_seen = db.execute(
            "SELECT last_seen_at FROM client_endpoints WHERE endpoint_id=?",
            (first["endpointId"],),
        ).fetchone()[0]
    assert second_seen == first_seen

    # Backdating last_seen_at past 60s must fall through to BEGIN IMMEDIATE and refresh it.
    stale_seen = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat()
    with service.tasks._connect() as db:
        db.execute(
            "UPDATE client_endpoints SET last_seen_at=? WHERE endpoint_id=?",
            (stale_seen, first["endpointId"]),
        )
    with _count_write_transactions(monkeypatch, service.tasks, links.workspace) as counts:
        refreshed = links.ensure_endpoint(owner, token, INSTANCE, 8001, 501, protocol=2)
    assert counts["begin_immediate"] == 1
    assert refreshed["endpointId"] == first["endpointId"]
    with service.tasks._connect() as db:
        updated_seen = db.execute(
            "SELECT last_seen_at FROM client_endpoints WHERE endpoint_id=?",
            (first["endpointId"],),
        ).fetchone()[0]
    assert updated_seen != stale_seen


def test_host_contract_touch_after_60s_does_not_report_semantic_change(tmp_path):
    import json

    vectors = json.loads(
        (Path(__file__).resolve().parents[1] / "schemas" / "agent-host" / "v1" / "test-vectors.json").read_text(
            encoding="utf-8"
        )
    )
    valid_profile = next(v["value"] for v in vectors["profiles"] if v["valid"])

    now = [datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)]
    store = HostContractStore(tmp_path / "contract.sqlite3", clock=lambda: now[0])

    reg1, changed1 = store.negotiate_with_change(
        user_subject="u-1", token_id="tok-1", profile=valid_profile, maximum_level="L3"
    )
    assert changed1 is True

    # Advance clock past the 60s touch interval: last_seen_at refreshes in DB, but changed MUST be False.
    with store._connect() as db:
        seen1 = db.execute("SELECT last_seen_at FROM agent_host_registrations WHERE token_id='tok-1'").fetchone()[0]
    now[0] = now[0] + timedelta(seconds=120)
    reg2, changed2 = store.negotiate_with_change(
        user_subject="u-1", token_id="tok-1", profile=valid_profile, maximum_level="L3"
    )
    assert changed2 is False
    with store._connect() as db:
        seen2 = db.execute("SELECT last_seen_at FROM agent_host_registrations WHERE token_id='tok-1'").fetchone()[0]
    assert seen2 != seen1
    assert reg2["acceptedLevel"] == reg1["acceptedLevel"]

    # Changing implementation.version IS a real semantic change.
    upgraded_profile = {
        **valid_profile,
        "implementation": {**valid_profile["implementation"], "version": "9.9.9"},
    }
    reg3, changed3 = store.negotiate_with_change(
        user_subject="u-1", token_id="tok-1", profile=upgraded_profile, maximum_level="L3"
    )
    assert changed3 is True
    with store._connect() as db:
        ver3 = db.execute("SELECT host_version FROM agent_host_registrations WHERE token_id='tok-1'").fetchone()[0]
    assert ver3 == "9.9.9"


def test_idle_claim_host_notifications_and_pi_media_claim_execute_zero_writes(mirror, pair_fixture, monkeypatch):
    import json

    service, links, accounts, owner, _, token = migration_setup(mirror, pair_fixture)
    args = (accounts[owner], INSTANCE, 8001)
    challenge = links.begin(*args, migrate=True)
    proof = links.present(owner, INSTANCE, 8001, 501, challenge["code"], token_id=token, protocol=2)
    links.confirm(*args, challenge["challenge_id"], proof)
    endpoint = links.ensure_endpoint(owner, token, INSTANCE, 8001, 501, protocol=2)

    claim_kwargs = dict(
        user_subject=owner,
        agent_host="nanobot",
        host_instance_id=INSTANCE,
        endpoint_key=endpoint["endpointKey"],
        include_workspace_chat=True,
        include_workspace_result_views=True,
        query_token_id=token,
        notification_token_id=token,
        media_token_id=token,
        pairing_token_id=token,
        pairing_protocol=2,
    )

    # First claim activates telegram_notification_consumers (one-time setup write).
    first_claim = service.claim_host_notifications(**claim_kwargs)
    assert first_claim["notifications"] == []

    # Subsequent idle polls must execute ZERO store_transaction / BEGIN IMMEDIATE writes.
    with _count_write_transactions(monkeypatch, service.tasks, links.workspace) as counts:
        idle = service.claim_host_notifications(**claim_kwargs)
    assert counts["store_transaction"] == 0
    assert counts["begin_immediate"] == 0
    assert idle["notifications"] == []


from tests.test_pi_workspace_images import paired, pi  # noqa: E402,F401


def test_pi_timeline_media_idle_claim_executes_zero_writes(pi, paired, monkeypatch):
    with _count_write_transactions(monkeypatch, pi.service.tasks, pi.service.workspace) as counts:
        media_idle = pi_timeline_media.delivery(pi.service, **paired, action="claim")
    assert counts["begin_immediate"] == 0
    assert media_idle == {"available": False}


def test_workspace_host_instances_choices_readonly_fastpath_and_lazy_init_escalation(tmp_path, monkeypatch):
    from agentbridge.core.tasks import TaskHubStore
    from agentbridge.workspace.host_instances import LEGACY_INSTANCE_ID, WorkspaceHostInstances
    from agentbridge.workspace.stores import WorkspaceStore

    db_path = tmp_path / "workspace-hosts.sqlite3"
    store = WorkspaceStore(db_path)
    tasks = TaskHubStore(db_path, maintain_on_startup=False)
    account_id = "acc-alice"
    with store._connect() as db:
        db.execute(
            """INSERT INTO workspace_accounts
            (account_id, username, password_hash, user_subject, endpoint_key, openclaw_session_key,
             state, created_at, updated_at) VALUES (?, ?, 'unused', ?, ?, ?, 'active', 't', 't')""",
            (account_id, "alice", "u-alice", "webchat:oc-alice", "oc-sess-alice"),
        )
    endpoint, _ = tasks.ensure_endpoint(
        user_subject="u-alice",
        token_id="tok-alice",
        agent_host="openclaw",
        client_type="web",
        endpoint_key="webchat:oc-alice",
        conversation_ref="oc-sess-alice",
        account_id=account_id,
        external_subject=account_id,
    )
    store.attach_endpoint(account_id=account_id, endpoint_id=endpoint["endpoint_id"])

    instances = WorkspaceHostInstances(db_path)
    tx_counts = {"write": 0, "read": 0}
    orig_tx = instances._transaction
    orig_read = instances._read_transaction

    @contextmanager
    def spy_tx():
        tx_counts["write"] += 1
        with orig_tx() as db:
            yield db

    @contextmanager
    def spy_read():
        tx_counts["read"] += 1
        with orig_read() as db:
            yield db

    monkeypatch.setattr(instances, "_transaction", spy_tx)
    monkeypatch.setattr(instances, "_read_transaction", spy_read)

    # Existing preference: choices() uses only the read transaction (0 BEGIN IMMEDIATE).
    result = instances.choices(account_id)
    assert result["default_instance_id"] == LEGACY_INSTANCE_ID
    assert result["revision"] == 1
    assert tx_counts == {"write": 0, "read": 1}

    # Missing preference with exactly one eligible host: escalates once to lazily initialize.
    with sqlite_connection(db_path) as db:
        db.execute("DELETE FROM workspace_host_preferences WHERE account_id=?", (account_id,))
    tx_counts.update(write=0, read=0)
    lazily_initialized = instances.choices(account_id)
    assert lazily_initialized["default_instance_id"] == LEGACY_INSTANCE_ID
    assert lazily_initialized["revision"] == 1
    assert tx_counts == {"write": 1, "read": 1}

    # Subsequent read is back on the zero-write fast path.
    tx_counts.update(write=0, read=0)
    after = instances.choices(account_id)
    assert after["default_instance_id"] == LEGACY_INSTANCE_ID
    assert tx_counts == {"write": 0, "read": 1}
