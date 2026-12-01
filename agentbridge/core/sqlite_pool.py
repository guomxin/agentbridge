"""Bounded process-local SQLite connection pool for Central ledgers.

Reusing connections avoids re-parsing hundreds of sqlite_master DDL objects on
every call and prevents closing the final WAL connection (which forces a full
checkpoint plus -wal/-shm unlink/recreate) between back-to-back requests.

Connections are strictly exclusively borrowed by one caller at a time, checked
against the current file identity (dev, ino), discarded on any error, and
bounded globally so isolated tests never accumulate file descriptors.
"""
from __future__ import annotations

import atexit
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator

from agentbridge.core.commit_notifications import (
    track_transaction,
    transaction_closed,
    transaction_committed,
)

_ORIGINAL_SQLITE_CONNECT = sqlite3.connect
_VALID_SYNCHRONOUS = frozenset({"OFF", "NORMAL", "FULL", "EXTRA"})
_DEFAULT_SYNCHRONOUS = "NORMAL"
_DEFAULT_CACHE_KB = 8000
_MAX_IDLE_PER_PATH = 16
_MAX_TOTAL_IDLE = 32


@dataclass
class _Entry:
    connection: sqlite3.Connection
    file_id: tuple[int, int] | None
    timeout: float
    sync_mode: str
    foreign_keys: bool = False


_LOCK = threading.Lock()
_POOLS: OrderedDict[str, list[_Entry]] = OrderedDict()
_TOTAL_IDLE = 0
_INITIALIZED_SCHEMAS: set[tuple[str, int, int, str]] = set()
_MAX_INITIALIZED_SCHEMAS = 512


def _pool_enabled() -> bool:
    if sqlite3.connect is not _ORIGINAL_SQLITE_CONNECT:
        return False
    return os.environ.get("AGENTBRIDGE_SQLITE_POOL", "1").strip().lower() not in {"0", "false", "off"}


def _synchronous_mode() -> str:
    configured = os.environ.get("AGENTBRIDGE_SQLITE_SYNCHRONOUS", _DEFAULT_SYNCHRONOUS).strip().upper()
    return configured if configured in _VALID_SYNCHRONOUS else _DEFAULT_SYNCHRONOUS


def _cache_size_kib() -> int:
    raw = os.environ.get("AGENTBRIDGE_SQLITE_CACHE_KB", str(_DEFAULT_CACHE_KB)).strip()
    try:
        value = int(raw)
        if 1000 <= value <= 262144:
            return value
    except ValueError:
        pass
    return _DEFAULT_CACHE_KB


def _file_id(path: str) -> tuple[int, int] | None:
    try:
        info = os.stat(path)
        return (info.st_dev, info.st_ino)
    except OSError:
        return None


def _can_pool_path(db_path: Path | str) -> str | None:
    raw = str(db_path)
    if not raw or raw == ":memory:" or raw.startswith("file:"):
        return None
    return str(Path(db_path).resolve())


def _safe_close(connection: sqlite3.Connection) -> None:
    try:
        connection.close()
    except Exception:
        pass


def _configure_connection(connection: sqlite3.Connection, *, timeout: float, sync_mode: str) -> None:
    busy_ms = max(int(round(float(timeout) * 1000)), 0)
    connection.execute(f"PRAGMA busy_timeout={busy_ms}")
    connection.execute(f"PRAGMA synchronous={sync_mode}")
    connection.execute(f"PRAGMA cache_size=-{_cache_size_kib()}")
    connection.execute("PRAGMA temp_store=MEMORY")


def _pop_idle(key: str, current_id: tuple[int, int] | None) -> _Entry | None:
    global _TOTAL_IDLE
    stale: list[sqlite3.Connection] = []
    chosen: _Entry | None = None
    with _LOCK:
        bucket = _POOLS.get(key)
        if bucket:
            if current_id is None:
                stale.extend(item.connection for item in bucket)
                _TOTAL_IDLE -= len(bucket)
                _POOLS.pop(key, None)
            else:
                kept: list[_Entry] = []
                while bucket:
                    item = bucket.pop()
                    _TOTAL_IDLE -= 1
                    if chosen is None and item.file_id == current_id and not item.connection.in_transaction:
                        chosen = item
                    elif item.file_id != current_id or item.connection.in_transaction:
                        stale.append(item.connection)
                    else:
                        kept.append(item)
                if kept:
                    kept.reverse()
                    bucket.extend(kept)
                    _TOTAL_IDLE += len(kept)
                    _POOLS.move_to_end(key)
                else:
                    _POOLS.pop(key, None)
    for connection in stale:
        _safe_close(connection)
    return chosen


def _return_idle(key: str, entry: _Entry) -> None:
    global _TOTAL_IDLE
    evicted: list[sqlite3.Connection] = []
    with _LOCK:
        bucket = _POOLS.get(key)
        if bucket is None:
            bucket = []
            _POOLS[key] = bucket
        else:
            _POOLS.move_to_end(key)
        if len(bucket) >= _MAX_IDLE_PER_PATH:
            evicted.append(entry.connection)
        else:
            bucket.append(entry)
            _TOTAL_IDLE += 1
            while _TOTAL_IDLE > _MAX_TOTAL_IDLE and _POOLS:
                oldest_key, oldest_bucket = next(iter(_POOLS.items()))
                if oldest_key == key and len(oldest_bucket) <= 1:
                    break
                popped = oldest_bucket.pop(0)
                _TOTAL_IDLE -= 1
                evicted.append(popped.connection)
                if not oldest_bucket:
                    _POOLS.pop(oldest_key, None)
    for connection in evicted:
        _safe_close(connection)


def close_pooled_connections(db_path: Path | str | None = None) -> int:
    """Close idle pooled connections for one database path, or all paths."""
    global _TOTAL_IDLE
    to_close: list[sqlite3.Connection] = []
    target = _can_pool_path(db_path) if db_path is not None else None
    with _LOCK:
        if target is None:
            for bucket in _POOLS.values():
                to_close.extend(item.connection for item in bucket)
            _POOLS.clear()
            _TOTAL_IDLE = 0
            _INITIALIZED_SCHEMAS.clear()
        else:
            bucket = _POOLS.pop(target, None)
            if bucket:
                to_close.extend(item.connection for item in bucket)
                _TOTAL_IDLE -= len(bucket)
            for item in list(_INITIALIZED_SCHEMAS):
                if item[0] == target:
                    _INITIALIZED_SCHEMAS.discard(item)
    for connection in to_close:
        _safe_close(connection)
    return len(to_close)


def is_schema_initialized(db_path: Path | str, schema_key: str) -> bool:
    key = _can_pool_path(db_path)
    if key is None or not _pool_enabled():
        return False
    current_id = _file_id(key)
    if current_id is None:
        return False
    with _LOCK:
        return (key, current_id[0], current_id[1], schema_key) in _INITIALIZED_SCHEMAS


def mark_schema_initialized(db_path: Path | str, schema_key: str) -> None:
    key = _can_pool_path(db_path)
    if key is None or not _pool_enabled():
        return
    current_id = _file_id(key)
    if current_id is None:
        return
    with _LOCK:
        if len(_INITIALIZED_SCHEMAS) >= _MAX_INITIALIZED_SCHEMAS:
            _INITIALIZED_SCHEMAS.clear()
        _INITIALIZED_SCHEMAS.add((key, current_id[0], current_id[1], schema_key))


def pool_stats() -> dict[str, Any]:
    with _LOCK:
        return {
            "enabled": _pool_enabled(),
            "synchronous": _synchronous_mode(),
            "cacheKb": _cache_size_kib(),
            "paths": len(_POOLS),
            "idleConnections": _TOTAL_IDLE,
        }


@contextmanager
def sqlite_connection(
    db_path: Path | str,
    *,
    timeout: float = 30.0,
    row_factory: Any = sqlite3.Row,
    track_commits: bool = False,
    foreign_keys: bool = False,
) -> Iterator[sqlite3.Connection]:
    """Borrow a pooled SQLite connection with per-checkout transaction lifecycle."""
    key = _can_pool_path(db_path) if _pool_enabled() else None
    entry: _Entry | None = None
    if key is not None:
        sync_mode = _synchronous_mode()
        current_id = _file_id(key)
        entry = _pop_idle(key, current_id)
        if entry is not None:
            connection = entry.connection
            if entry.timeout != timeout:
                busy_ms = max(int(round(float(timeout) * 1000)), 0)
                connection.execute(f"PRAGMA busy_timeout={busy_ms}")
                entry.timeout = timeout
            if entry.sync_mode != sync_mode:
                connection.execute(f"PRAGMA synchronous={sync_mode}")
                entry.sync_mode = sync_mode
            if entry.foreign_keys != foreign_keys:
                connection.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")
                entry.foreign_keys = foreign_keys
        else:
            connection = _ORIGINAL_SQLITE_CONNECT(key, timeout=timeout, check_same_thread=False)
            try:
                _configure_connection(connection, timeout=timeout, sync_mode=sync_mode)
                if foreign_keys:
                    connection.execute("PRAGMA foreign_keys=ON")
            except BaseException:
                _safe_close(connection)
                raise
            entry = _Entry(
                connection=connection,
                file_id=_file_id(key),
                timeout=timeout,
                sync_mode=sync_mode,
                foreign_keys=foreign_keys,
            )
    else:
        connection = sqlite3.connect(db_path, timeout=timeout)
        if foreign_keys:
            connection.execute("PRAGMA foreign_keys=ON")

    connection.row_factory = row_factory
    if track_commits:
        track_transaction(connection, db_path)
    healthy = True
    try:
        yield connection
        connection.commit()
        if track_commits:
            transaction_committed(connection)
    except BaseException:
        healthy = False
        try:
            connection.rollback()
        except Exception:
            pass
        raise
    finally:
        if track_commits:
            transaction_closed(connection)
        if key is not None and entry is not None and healthy and not connection.in_transaction:
            current_id = _file_id(key)
            if current_id is not None and (entry.file_id is None or entry.file_id == current_id):
                entry.file_id = current_id
                _return_idle(key, entry)
            else:
                _safe_close(connection)
        else:
            _safe_close(connection)


atexit.register(close_pooled_connections)
