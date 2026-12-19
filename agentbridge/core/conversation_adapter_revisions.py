"""Recognize only the native publisher's audited, in-place L3 patch steps.

A directory revision normally invalidates a conversation member. A patch is
the one operation for which both independent audit rows prove that only the
adapter version changed. Recompute old proofs using *current* identity data.
Never alter stored members, revive a registration, or infer a grant from a log.
"""

import json
import re
import sqlite3

# First adapters that registered shared conversation endpoints.
_PATCH = {
    "pi": ("发布已审核的 Pi 适配器补丁", "0.1.", 25),
    "nanobot": ("发布已审核的 NanoBot 适配器补丁", "0.3.", 17),
}


def previous(db, row):
    host = row["host"]
    if host not in _PATCH or row["all_subjects"] or row["version"] != row["adapter_version"]:
        return ()
    reason, prefix, minimum = _PATCH[host]
    version = row["version"]
    if not re.fullmatch(re.escape(prefix) + r"[1-9][0-9]{0,8}", version):
        return ()
    patch = int(version[len(prefix) :])
    head = row["revision"]
    if patch <= minimum or type(head) is not int or head <= 1:
        return ()
    try:
        return _continuous(db, row["instance"], head, reason, prefix, patch, minimum)
    except (sqlite3.Error, ValueError, TypeError, RecursionError):
        # An absent or unreadable audit trail cannot extend the current binding.
        return ()


def _continuous(db, instance, head, reason, prefix, patch, minimum):
    first = max(1, head - (patch - minimum))
    chain = []
    for revision, actor, action in db.execute(
        """SELECT revision,actor,reason FROM workspace_host_directory_audit
           WHERE instance_id=? AND revision>? AND revision<=? ORDER BY revision DESC""",
        (instance, first, head),
    ):
        if (revision, actor, action) != (head - len(chain), "native-publish", reason):
            break
        chain.append(revision)
    if not chain:
        return ()
    # Ambiguous or missing evidence, including another change at the same
    # directory revision, ends the chain. An older patch cannot bridge a gap.
    events = {}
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
        if type(revision) is int and chain[-1] <= revision <= head:
            events[revision] = None if revision in events else (event, after)

    accepted = []
    newer = None
    for revision in chain:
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
            reason,
        ):
            break
        before = json.loads(event[-2])
        if (
            not isinstance(before, dict)
            or type(before.get("revision")) is not int
            or before != {"revision": revision - 1, "version": prefix + str(patch - 1)}
            or set(after) != {"revision", "version", "candidate"}
            or after["version"] != prefix + str(patch)
            or not isinstance(after["candidate"], str)
            or not re.fullmatch("[a-f0-9]{12}", after["candidate"])
            or (newer is not None and event[0] >= newer)
        ):
            break
        accepted.append(revision - 1)
        newer = event[0]
        patch -= 1
    return tuple(accepted)
