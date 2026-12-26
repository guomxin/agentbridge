"""Explicit one-way compatibility between two verified, immutable skill bundles.

A review never changes assignments, dependencies or an existing task binding.
The snapshot, the current package and the exact profile are checked again on
each read. A rollback is a different edge and needs its own review.
"""

import json
import time
from hashlib import sha256
from uuid import uuid4

from .conversation_controls import enabled
from .business_skills import (
    PROTOCOL,
    SkillRejected,
    _json,
    skill_bundle,
    validate_skill_bundle,
)

TRANSPORT = "agentbridge_host_conversation.v1"
WRITE_PROFILES = {"oa-pending": {"single", "batch"}, "oa-work-log": {"preview", "fill"}}


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS skill_compatibility_reviews(
          request_id TEXT PRIMARY KEY, skill_id TEXT NOT NULL, previous TEXT NOT NULL,
          current TEXT NOT NULL, profile TEXT NOT NULL, purpose TEXT NOT NULL,
          evidence TEXT NOT NULL, actor TEXT NOT NULL, reason TEXT NOT NULL, created REAL NOT NULL,
          withdrawn REAL, withdrawn_by TEXT, withdrawal_reason TEXT);
        CREATE UNIQUE INDEX IF NOT EXISTS skill_compatibility_edge ON skill_compatibility_reviews(
          skill_id,previous,current,profile,purpose) WHERE withdrawn IS NULL;
    """)


def _require(ok):
    if not ok:
        raise SkillRejected("SKILL_REVIEW_CHANGED", "原助手快照、依赖或版本审查已变化，请重新核对。")


def _admin(actor, reason):
    if actor.get("role") != "admin" or not actor.get("username"):
        raise PermissionError("需要管理员审批权限")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 1000:
        raise ValueError("请填写兼容性复核依据。")


def _sha(value):
    return sha256(value.encode()).hexdigest()


def _verified(db, item):
    manifest = item["manifest"]
    digest = item["content_hash"]
    _require(validate_skill_bundle(manifest, item["resources"])["content_hash"] == digest)
    row = db.execute(
        """SELECT content_hash,payload_json FROM skill_versions WHERE skill_id=? AND version=?""",
        (manifest["id"], manifest["version"]),
    ).fetchone()
    _require(row and row[0] == digest and json.loads(row[1]) == item)


def _describe(item, profile):
    m = item["manifest"]
    paths = skill_bundle({"snapshot": item, "profile": profile})["loaded_resources"]
    return {
        "version": m["version"],
        "hash": item["content_hash"],
        "required": paths,
        "resources": {k: _sha(v) for k, v in item["resources"].items()},
    }


def _contract(item, profile):
    m = item["manifest"]
    return {
        "schema": m["schemaVersion"],
        "mode": m["executionMode"],
        "profile": profile,
        "requirements": m["profiles"][profile],
        "entrypoint": m["entrypoint"],
        "paths": sorted(item["resources"]),
        "required": _describe(item, profile)["required"],
        "transport": TRANSPORT,
    }


def _edge(db, previous, current, profile, purpose, *, verified=False):
    if not verified:
        _verified(db, previous)
        _verified(db, current)
    a, b = previous["manifest"], current["manifest"]
    _require(
        a["id"] == b["id"]
        and a["version"] != b["version"]
        and a["schemaVersion"] == b["schemaVersion"] == PROTOCOL
    )
    _require(profile in a["profiles"] and profile in b["profiles"])
    writing = profile in WRITE_PROFILES.get(a["id"], ())
    _require(purpose == ("resume" if writing else "history"))
    _require(writing or b["executionMode"] not in {"durable_plan", "controlled_action"})
    contract = _contract(previous, profile)
    if contract != _contract(current, profile):
        raise SkillRejected("SKILL_CONTRACT_CHANGED", "执行范围或必读资源发生变化，不能批准旧版接续。")
    return {
        "skill": a["id"],
        "profile": profile,
        "purpose": purpose,
        "contract": contract,
        "from": _describe(previous, profile),
        "to": _describe(current, profile),
    }


def approve(db, previous, current, profile, purpose, *, actor, request_id, reason):
    _admin(actor, reason)
    evidence = _edge(db, previous, current, profile, purpose)
    sid = evidence["skill"]
    params = (sid, evidence["from"]["hash"], evidence["to"]["hash"], profile, purpose)
    _require(
        not db.execute(
            """SELECT 1 FROM skill_compatibility_reviews WHERE
              skill_id=? AND previous=? AND current=? AND profile=? AND purpose=? AND withdrawn IS NULL""",
            params,
        ).fetchone()
    )
    db.execute(
        """INSERT INTO skill_compatibility_reviews(
              request_id,skill_id,previous,current,profile,purpose,evidence,actor,reason,created)
              VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (request_id, *params, _json(evidence), actor["username"], reason.strip(), time.time()),
    )
    return {**evidence, "review": request_id}


def withdraw(db, request, *, actor, reason):
    _admin(actor, reason)
    cursor = db.execute(
        """UPDATE skill_compatibility_reviews SET withdrawn=?,withdrawn_by=?,
                   withdrawal_reason=? WHERE request_id=? AND withdrawn IS NULL""",
        (time.time(), actor["username"], reason.strip(), request),
    )
    _require(cursor.rowcount == 1)


def _revoked(db, binding):
    # Re-granting a withdrawn permission cannot revive a frozen action.
    requirements = binding["snapshot"]["manifest"]["profiles"][binding["profile"]]
    relevant = set(requirements.get("all", ())) | set(requirements.get("any", ()))
    if binding["skill_id"] == "oa-pending":
        from .user_grants import CAPABILITY_PERMISSIONS

        task = db.execute(
            """SELECT t.summary_json FROM agent_tasks t JOIN skill_task_bindings b
                  ON b.task_id=t.task_id AND b.user_subject=t.user_subject WHERE b.binding_id=?""",
            (binding["binding_id"],),
        ).fetchone()
        if task:
            items = json.loads(task[0]).get("command", {}).get("selectedItems", [])
            actual = {
                CAPABILITY_PERMISSIONS.get(item["display_summary"].get(k))
                for item in items
                for k in ("prepare_capability", "commit_capability")
            }
            if items and None not in actual:
                relevant = set(requirements.get("all", ())) | actual
    if not relevant:
        return False
    for before, after in db.execute(
        """SELECT before_json,after_json FROM user_business_grant_events WHERE
                            user_subject=? AND created_at>=?""",
        (binding["user_subject"], binding["created_at"]),
    ):
        if (set(json.loads(before)) - set(json.loads(after))) & relevant:
            return True
    return False


def contract_changed(store, db, binding):
    """Recognize only a verified change, never a withdrawn or tampered binding."""
    previous = binding["snapshot"]
    if (previous["manifest"]["version"] != binding["version"]
            or previous["manifest"]["id"] != binding["skill_id"] or _revoked(db, binding)):
        return False
    try:
        _edge(db, previous, store.current(binding["skill_id"], db), binding["profile"], "resume")
    except SkillRejected as exc:
        return exc.code == "SKILL_CONTRACT_CHANGED"
    return False


def compatible(store, db, binding, purpose):
    try:
        sid, profile, subject = binding["skill_id"], binding["profile"], binding["user_subject"]
        # Resolve from the binding id even for a cached caller. This also
        # rechecks the current approval audience, disabled modes and revocation.
        if store.binding(subject, binding["binding_id"], db) != binding:
            return False
        expected = "resume" if profile in WRITE_PROFILES.get(sid, ()) else "history"
        if purpose != expected:
            return False
        previous = binding["snapshot"]
        current = store.current(sid, db)
        _verified(db, previous)
        if (
            previous["manifest"]["id"] != sid
            or previous["manifest"]["version"] != binding["version"]
            or profile not in previous["manifest"]["profiles"]
            or _revoked(db, binding)
        ):
            return False
        if current == previous:
            return purpose in ("resume", "history")
        if not enabled("skill-upgrade"):
            return False
        _verified(db, current)
        info = _edge(db, previous, current, profile, purpose, verified=True)
        row = db.execute(
            """SELECT evidence FROM skill_compatibility_reviews WHERE
               skill_id=? AND previous=? AND current=? AND profile=? AND purpose=? AND withdrawn IS NULL""",
            (sid, previous["content_hash"], current["content_hash"], profile, purpose),
        ).fetchone()
        return bool(row and row[0] == _json(info))
    except (KeyError, TypeError, ValueError, PermissionError):
        return False


def _pair(store, db, sid, version, profile):
    row = db.execute(
        "SELECT payload_json FROM skill_versions WHERE skill_id=? AND version=?", (sid, version)
    ).fetchone()
    _require(row)
    old = json.loads(row[0])
    current = store.current(sid, db)
    purpose = "resume" if profile in WRITE_PROFILES.get(sid, ()) else "history"
    result = _edge(db, old, current, profile, purpose)
    return result, old, current


def _task_impact(db, sid, version, profile):
    """Only aggregate, non-revoked tasks. Never include a user or task identifier."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_tasks'").fetchone():
        return None
    from .task_state_rules import ACTIVE_TASK_STATUSES
    uncertain = ""
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='conversation_resumptions'").fetchone():
        uncertain = """WHEN EXISTS (SELECT 1 FROM conversation_resumptions r
            WHERE r.task_id=t.task_id AND r.interaction=t.current_interaction_id AND r.state='uncertain')
            THEN 'outcome_unknown'"""
    rows = dict(db.execute(f"""
        SELECT CASE WHEN t.status='outcome_unknown' THEN t.status {uncertain} ELSE t.status END AS stage,
               count(*) FROM skill_bindings b
          JOIN skill_task_bindings x USING(binding_id, user_subject)
          JOIN agent_tasks t ON t.task_id=x.task_id AND t.user_subject=b.user_subject
        WHERE b.revoked=0 AND b.skill_id=? AND b.version=? AND b.profile=?
        GROUP BY stage""", (sid, version, profile)))
    return {
        "total": sum(rows.values()),
        "active": sum(rows.get(state, 0) for state in ACTIVE_TASK_STATUSES),
        "unknown": rows.get("outcome_unknown", 0),
    }


def overview(store):
    """Never display resources, task titles, user scopes or private outputs in the list."""
    with store._connect() as db:
        db.execute("BEGIN")
        active = []
        for r in db.execute("""SELECT request_id,evidence,actor,created FROM skill_compatibility_reviews
                          WHERE withdrawn IS NULL ORDER BY created DESC"""):
            active.append(
                {
                    **json.loads(r["evidence"]),
                    "review": r["request_id"],
                    "actor": r["actor"],
                    "created": r["created"],
                }
            )
        allowed = {
            _sha(_json({k: m[k] for k in ("skill", "purpose", "profile", "from", "to", "contract")}))
            for m in active
        }
        pending, blocked = [], []
        for sid, version, profile, count in db.execute("""
                SELECT skill_id,version,profile,count(*) FROM skill_bindings
                WHERE revoked=0 GROUP BY skill_id,version,profile ORDER BY skill_id,version,profile"""):
            current = None
            try:
                current = store.current(sid, db)["manifest"]["version"]
                if current == version:
                    continue
                spec, _, _ = _pair(store, db, sid, version, profile)
            except (ValueError, KeyError, TypeError, PermissionError) as exc:
                changed = isinstance(exc, SkillRejected) and exc.code == "SKILL_CONTRACT_CHANGED"
                blocked.append({
                    "skill": sid, "profile": profile, "previous": version, "current": current,
                    "reason": "contract_changed" if changed else "unverified",
                    "bindings": count, "tasks": _task_impact(db, sid, version, profile),
                })
                continue
            checksum = _sha(_json(spec))
            if checksum not in allowed:
                pending.append({**spec, "fingerprint": checksum})
        return {"pending": pending, "active": active, "blocked": blocked}


def decide(store, actor, body, audit):
    _require(isinstance(body, dict))
    reason = body.get("reason")
    _admin(actor, reason)
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if body.get("decision") == "withdraw" and set(body) == {"decision", "review", "reason"}:
            request = body["review"]
            _require(isinstance(request, str))
            withdraw(db, request, actor=actor, reason=reason)
            result = {"review": request, "withdrawn": True}
        elif body.get("decision") == "approve" and set(body) == {
            "decision",
            "skill",
            "previous",
            "profile",
            "fingerprint",
            "reason",
            "checked",
        }:
            _require(
                body["checked"] is True
                and all(isinstance(body[k], str) for k in ("skill", "previous", "profile", "fingerprint"))
            )
            spec, old, current = _pair(store, db, body["skill"], body["previous"], body["profile"])
            _require(_sha(_json(spec)) == body["fingerprint"])
            result = approve(
                db,
                old,
                current,
                body["profile"],
                spec["purpose"],
                actor=actor,
                reason=reason,
                request_id=str(uuid4()),
            )
        else:
            raise ValueError("审批字段无效。")
        audit(db, result)
        return result
