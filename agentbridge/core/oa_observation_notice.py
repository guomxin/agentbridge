"""One account-local bell notice per OA binding, policy and capability.

Unlike a scheduled chat publication this event needs no message or delivery.
Its entry key carries only the namespaced kind and the count at publication.
The workspace reconstructs the body from the fixed policy labels.
"""
from datetime import datetime
import json
import re
import sqlite3

from . import service_events
from .business_content_identity import principal_binding
from .oa_observation_progress import LABELS, POLICY_VERSION


def _prefix(account_id, principal):
    scope = service_events.notice_id(account_id, "oa_observation", principal)
    return f"oa_observation:{POLICY_VERSION}:{scope}:"


def body(label, entry):
    samples = entry.rpartition(":")[2]
    return (f"{label}已积累 {samples} 个有效样本，可以评估能否直接调用 OA 接口。"
            "系统未自动切换办理方式。")


def notify(connection: sqlite3.Connection, *, user_subject: str, capability: str,
           label: str, samples: int, now: str) -> bool:
    """Publish inside the caller's savepoint. An unavailable route consumes no slot."""
    if not connection.in_transaction:
        raise RuntimeError("OA observation notice requires the operation transaction")
    if (capability not in LABELS or label != LABELS[capability]
            or type(samples) is not int or samples < 1):
        return False
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_accounts'"
    ).fetchone():
        return False
    row = connection.execute("""
        SELECT a.user_subject,a.account_id,s.system_id,s.expected_principal_ref,
               s.downstream_principal_ref,g.permissions_json
        FROM workspace_accounts a JOIN sessions s USING(user_subject)
        JOIN user_business_grants g USING(user_subject)
        WHERE a.user_subject=? AND a.state='active' AND s.system_id='oa' AND s.state='active'
    """, (user_subject,)).fetchone()
    permissions = json.loads(row["permissions_json"]) if row else []
    if not isinstance(permissions, list) or "oa.workflow.read" not in permissions:
        return False
    principal = principal_binding(dict(row))
    if not principal:
        return False
    kind = _prefix(row["account_id"], principal) + capability
    # The operation already holds the SQLite writer lock. Check across all days.
    if connection.execute("SELECT 1 FROM service_events WHERE subject=? AND kind=?",
                          (user_subject, kind)).fetchone():
        return False
    try:
        service_events.publication_endpoint(connection, user_subject, row["account_id"])
    except PermissionError:
        return False
    day = datetime.fromisoformat(now).astimezone(service_events.SHANGHAI).date().isoformat()
    entry = f"{kind}:{samples}"
    service_events.record(connection, None, row, kind=kind, day=day, published=now,
                          text=body(label, entry), entry=entry, delivery=None)
    return True


def items(db, subject, account_id, principal, start, end):
    """Read the small indexed publication set only, never the operations ledger."""
    prefix = _prefix(account_id, principal)
    for row in db.execute("""
        SELECT kind,entry,published,body_hash FROM service_events
        WHERE account=? AND subject=? AND kind GLOB ? AND delivery IS NULL
          AND published BETWEEN ? AND ?
    """, (account_id, subject, prefix + "*", start, end)):
        kind, entry = row["kind"], row["entry"]
        label = LABELS.get(kind[len(prefix):])
        if not label or not isinstance(entry, str) or not entry.startswith(kind + ":"):
            continue
        count = entry[len(kind) + 1:]
        if not re.fullmatch(r"[1-9][0-9]*", count) or row["body_hash"] != service_events.body_hash(body(label, entry)):
            continue
        yield entry, {"kind": "observation", "title": label, "at": row["published"]}
