"""Lossless shared reading. Private parent locators never enter skill instructions."""

import json
import re
from datetime import date
from hashlib import sha256

from agentbridge.database.content import LOSSLESS

from .session_secrets import SessionSecretError
from .skill_turn import LOG_READS


def _check(value):
    if not value:
        raise ValueError("inconsistent source evidence")


def _id(value):
    _check(re.fullmatch("[1-9][0-9]{0,18}", str(value)) and int(value) < 2**63)
    return str(value)


def _revision(value):
    _check(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value))
    return value


def parent(row, comment):
    log_id, revision = (
        (row["work_log_id"], row["log_revision_hash"])
        if comment
        else (row["id"], row["source_revision_hash"])
    )
    day = row["log_date"]
    _check(date.fromisoformat(day).isoformat() == day)
    project_id = row.get("project_id")
    return {
        "id": _id(log_id),
        "date": day,
        "project": _id(project_id) if project_id is not None else None,
        "revision": _revision(revision),
    }


def _context(row, proof):
    # The anchor is usable only against the particular verified read. No
    # caller-supplied ID or model answer can replace it or broaden its scope.
    fields = (
        "turn_id", "binding_id", "source_id", "source_revision", "owner_anchor",
        "project_anchor", "capability", "start_date", "end_date_exclusive",
        "date_basis", "matching", "parents", "pinned",
    )
    if "weekly" in proof:
        fields += ("weekly",)
    if "empty_read" in proof:
        fields += ("empty_read",)
    return json.dumps(
        ["shared-log-v1", row["subject"], row["conversation"], row["epoch"],
         *[proof.get(k) for k in fields]], sort_keys=True
    ).encode()


def seal(service, row, proof, parents, pinned, *, retry=None):
    """Seal the permitted parent locators only after the entire read succeeded."""
    proof.update(parents=len(parents), pinned=pinned)
    payload = next(iter(parents.values())) if len(parents) == 1 else None
    if "weekly" in proof:
        # Numbering follows the verified read order. Never reveal a private
        # parent ID or use a model-supplied citation as a database selector.
        payload = list(parents.values())
    if retry:
        # The command can contain a person number, a project and a literal
        # topic. It belongs only inside the authenticated private receipt.
        _check("empty_read" in proof and not parents and not pinned and proof["matching"] == 0)
        payload = {"parents": payload, "retry": retry}
    proof["log_receipt"] = service.session_states.protector.protect(
        json.dumps(payload).encode(), context=_context(row, proof)
    ).hex()


def unseal(service, row, proof, *, retry=False):
    try:
        raw = service.session_states.protector.unprotect(
            bytes.fromhex(proof["log_receipt"]), context=_context(row, proof)
        )
        payload = json.loads(raw)
        if "empty_read" in proof:
            _check(proof["matching"] == proof["parents"] == 0 and proof["pinned"] is False
                   and proof["capability"] in LOG_READS and isinstance(payload["retry"], str))
            return payload["retry"] if retry else payload["parents"]
        _check(not retry)
        return payload
    except (KeyError, ValueError, TypeError, SessionSecretError) as exc:
        raise ValueError("missing or stale log receipt") from exc


def require_verified_read(db, service, subject, proof):
    """Old summaries without proof cannot become sources for new turns."""
    origin = db.execute(
        """SELECT subject, conversation, epoch, state, CASE WHEN ? THEN answer END AS answer
           FROM conversation_turns WHERE id=? AND subject=?""",
        ("weekly" in proof or "empty_read" in proof, proof["turn_id"], subject),
    ).fetchone()
    # During the original read, revalidation precedes receipt issuance.
    # Unpublished probes have no durable turn and cannot feed shared history.
    if origin and (origin["state"] == "answered" or "matching" in proof):
        parents = unseal(service, origin, proof)
        if "weekly" in proof:
            _check(isinstance(parents, list) and len(parents) == proof["matching"] == proof["parents"])
        expected = proof.get("weekly", proof.get("empty_read", {})).get("answer_sha256")
        if expected and origin["state"] == "answered":
            _check(isinstance(origin["answer"], str) and sha256(origin["answer"].encode()).hexdigest() == expected)


def check_page(page, direction, basis):
    _check(page["evidence_format"] == LOSSLESS and page["order"] == direction and page["date_basis"] == basis)
    manifest = page["analysis"]["coverage_manifest"]
    _check(len(manifest) == len(page["rows"]))
    for item, row in zip(manifest, page["rows"]):
        _check(
            item["evidence_id"] == row["evidence_id"]
            and item["paragraph_count"] == len(row["passages"])
            and item["content_complete"] is row["content_complete"]
        )


def body(row, fetch, comment):
    """Require exact offsets, revisions and content even for a one-piece row."""
    first = row
    revision = _revision(first["source_revision_hash"])
    total = first["total_text_chars"]
    _check(type(total) is int and total >= 0 and isinstance(first["evidence_id"], str))
    _id(first["id"])
    parts = []
    offset = 0
    fields = ("id", "evidence_id", "log_date", "source_revision_hash", "total_text_chars")
    if comment:
        fields += ("work_log_id", "created_at", "commenter_id", "log_revision_hash")
    while True:
        _check(
            all(row[field] == first[field] for field in fields)
            and row.get("project_id") == first.get("project_id")
            and type(row["text_offset"]) is int
            and row["text_offset"] == offset
            and isinstance(row["passages"], list)
        )
        for passage in row["passages"]:
            _check(isinstance(passage["evidence_id"], str) and passage["evidence_id"])
            _check(isinstance(passage["text"], str) and passage["text"])
            parts.append(passage["text"])
        following = row["next_text_offset"]
        length = sum(len(p["text"]) for p in row["passages"])
        _check(row["content_complete"] is (offset == 0 and following is None))
        if following is None:
            _check(offset + length == total and (length or not total))
            text = "".join(parts)
            _check(sha256(text.encode("utf-8")).hexdigest() == revision)
            return text
        _check(type(following) is int and offset < following < total and offset + length == following)
        offset = following
        selector = (
            {"comment_id": first["id"], "comment_scope": row["comment_scope"]}
            if comment else {"log_id": first["id"]}
        )
        rows, count, more = fetch(**selector, text_offset=offset, expected_revision=revision)
        _check(len(rows) == count == 1 and not more)
        row = rows[0]
