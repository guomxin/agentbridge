"""Recognize only the native publisher's audited, in-place L3 patch steps.

A directory revision normally invalidates a conversation member. A patch is
the one operation for which both independent audit rows prove that only the
adapter version changed. Recompute old proofs using *current* identity data.
Never alter stored members, revive a registration, or infer a grant from a log.
"""

from collections import OrderedDict
import json
import re
import sqlite3
import threading

# First adapters that registered shared conversation endpoints.
_HOSTS = {
    "pi": ("Pi", (0, 1, 25)),
    "nanobot": ("NanoBot", (0, 3, 17)),
    "openclaw": ("OpenClaw", (0, 4, 150)),
}
_SEMVER = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
_CACHE_LOCK = threading.Lock()
_CACHE: OrderedDict[tuple, tuple[int, ...]] = OrderedDict()
_CACHE_LIMIT = 256


def _semver(value):
    if not isinstance(value, str):
        return None
    match = _SEMVER.fullmatch(value)
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def _is_single_forward_step(before_ver, after_ver, minimum):
    if not before_ver or not after_ver or before_ver < minimum:
        return False
    if before_ver[0] != after_ver[0]:
        return False
    return after_ver in (
        (before_ver[0], before_ver[1], before_ver[2] + 1),
        (before_ver[0], before_ver[1] + 1, 0),
    )


def _allowed_reasons(label):
    return (
        f"发布已审核的 {label} 适配器补丁",
        f"发布已审核的 {label} 适配器版本",
    )


def _cache_key(db, instance, host, head, version):
    db_row = db.execute("PRAGMA database_list").fetchone()
    db_path = db_row[2] if db_row else ""
    if not db_path:
        return None
    data_version = db.execute("PRAGMA data_version").fetchone()[0]
    dir_count, max_dir_rev = db.execute(
        "SELECT count(*), coalesce(max(revision), 0) FROM workspace_host_directory_audit WHERE instance_id=?",
        (instance,),
    ).fetchone()
    audit_count, max_audit_rowid = db.execute(
        "SELECT count(*), coalesce(max(rowid), 0) FROM admin_audit_events"
    ).fetchone()
    return (
        db_path,
        host,
        instance,
        head,
        version,
        data_version,
        db.total_changes,
        dir_count,
        max_dir_rev,
        audit_count,
        max_audit_rowid,
    )


def previous(db, row):
    keys = set(row.keys())
    if not {"host", "instance", "revision", "all_subjects", "version", "adapter_version"} <= keys:
        return ()
    host = row["host"]
    if host not in _HOSTS or row["all_subjects"] or row["version"] != row["adapter_version"]:
        return ()
    label, minimum = _HOSTS[host]
    version = row["version"]
    current_ver = _semver(version)
    head = row["revision"]
    if not current_ver or current_ver <= minimum or type(head) is not int or head <= 1:
        return ()
    reasons = _allowed_reasons(label)
    try:
        key = _cache_key(db, row["instance"], host, head, version)
        if key is not None:
            with _CACHE_LOCK:
                cached = _CACHE.get(key)
                if cached is not None:
                    _CACHE.move_to_end(key)
                    return cached
        result = _continuous(db, row["instance"], head, reasons, current_ver, minimum)
        if key is not None:
            with _CACHE_LOCK:
                _CACHE[key] = result
                _CACHE.move_to_end(key)
                while len(_CACHE) > _CACHE_LIMIT:
                    _CACHE.popitem(last=False)
        return result
    except (sqlite3.Error, ValueError, TypeError, RecursionError):
        # An absent or unreadable audit trail cannot extend the current binding.
        return ()


def _continuous(db, instance, head, reasons, current_ver, minimum):
    chain = []
    expected_rev = head
    for revision, actor, action in db.execute(
        """SELECT revision,actor,reason FROM workspace_host_directory_audit
           WHERE instance_id=? AND revision<=? ORDER BY revision DESC LIMIT 256""",
        (instance, head),
    ):
        if revision != expected_rev or actor != "native-publish" or action not in reasons:
            break
        chain.append((revision, action))
        expected_rev -= 1
        if expected_rev < 1:
            break
    if not chain:
        return ()
    # Ambiguous or missing evidence, including another change at the same
    # directory revision, ends the chain. An older patch cannot bridge a gap.
    events = {}
    lowest = chain[-1][0]
    for event in db.execute(
        """SELECT rowid,actor_account_id,actor_username,actor_role,request_ip,action,
                  result,error,reason,before_json,after_json
           FROM admin_audit_events WHERE target_type='workspace_host' AND target_id=?""",
        (instance,),
    ):
        after = json.loads(event[-1] or "null")
        if not isinstance(after, dict):
            continue
        revision = after.get("revision")
        if type(revision) is int and lowest <= revision <= head:
            events[revision] = None if revision in events else (event, after)

    accepted = []
    newer = None
    expected_after = current_ver
    for revision, dir_reason in chain:
        pair = events.get(revision)
        if not pair:
            break
        event, after = pair
        if tuple(event[1:9]) != (
            None,
            "native-publish",
            "admin",
            "local-release",
            "workspace.host.adapter-version",
            "succeeded",
            None,
            dir_reason,
        ):
            break
        before = json.loads(event[-2])
        if not isinstance(before, dict) or set(before) != {"revision", "version"}:
            break
        before_ver = _semver(before.get("version"))
        after_ver = _semver(after.get("version"))
        if (
            type(before.get("revision")) is not int
            or before["revision"] != revision - 1
            or set(after) != {"revision", "version", "candidate"}
            or after["revision"] != revision
            or after_ver != expected_after
            or not _is_single_forward_step(before_ver, after_ver, minimum)
            or not isinstance(after["candidate"], str)
            or not re.fullmatch("[a-f0-9]{12}", after["candidate"])
            or (newer is not None and event[0] >= newer)
        ):
            break
        accepted.append(revision - 1)
        newer = event[0]
        expected_after = before_ver
        if expected_after == minimum:
            break
    return tuple(accepted)
