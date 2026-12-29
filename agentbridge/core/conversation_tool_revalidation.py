"""Renew the facts of a completed single-source read, never its authority.

The normal grant stamp is still mandatory for running turns and all handles.
A separate receipt can preserve text visibility after projections expire.
"""
import json
import time

from . import conversation_presentation as presentation, conversation_tool_catalog as catalog
from . import conversation_tool_store as store, conversations as conv
from .conversation_controls import enabled
from .user_grants import CAPABILITY_PERMISSIONS, TOOL_PERMISSIONS


def _requirements(db, service, row, record, value):
    """Use the settled ledger, including groups no longer in the model window."""
    from . import conversation_tool_field as field, conversation_tool_yuque as yuque
    from .conversation_tool_progress import _SNAPSHOTS

    tid, subject = row["id"], row["subject"]
    domain = store.scope_of(record["session_pin"])
    keys = {r[0] for r in db.execute("SELECT name FROM conversation_tool_calls WHERE turn=?", (tid,))}
    keys.discard("read_result")
    if (domain not in ("smartlight", "taihua", "oa", "yuque") or not keys or not keys <= _SNAPSHOTS
            or keys != {key for key, raw in value["snapshots"]}
            or any(catalog.domain(key) != domain for key in keys)
            or db.execute("""SELECT 1 FROM conversation_dependencies WHERE turn=?1
                  UNION ALL SELECT 1 FROM conversation_provenance WHERE turn=?1 AND source<>?1
                  UNION ALL SELECT 1 FROM conversation_tool_links WHERE turn=?1
                  UNION ALL SELECT 1 FROM conversation_tool_files WHERE turn=?1""", (tid,)).fetchone()):
        return
    adapter = yuque if domain == "yuque" else catalog._adapter(domain)
    required = []
    for key in sorted(keys):
        capability = adapter._READS.get(key)
        permission = TOOL_PERMISSIONS.get(key)
        if not permission or CAPABILITY_PERMISSIONS.get(capability) != permission:
            return
        adapter._require(service, subject, key, {})
        required.append([key, capability, permission])
    origin = conv.endpoints(db, subject)[row["endpoint"]]
    binding = field._binding(service, subject, origin["credential"], domain)
    if (binding.state != "active" or not binding.expected or binding.principal != binding.expected
            or not binding.session or not binding.generation):
        return
    # Unlike the normal per-turn pin this digest describes only the downstream
    # identity. A separate proof checks every intervening account revision.
    return dict(reads=required, session=binding._replace(revision=0).stamp())


def _context(row, record, options, evidence):
    return catalog.digest([record["route_hash"], row["prompt"], row["input_hash"], row["snapshot"],
                           options["project"], options["projectRevision"], options["toolStamp"], evidence])


def continuous(db, subject, grant, original, permissions, required):
    """Every revision must preserve the permission and continue the exact audited chain."""
    if not grant or not required.issubset(grant["permissions"]) or not 0 < original <= grant["revision"]:
        return False
    revision = original
    for step, before, after in db.execute("""SELECT revision,before_json,after_json FROM user_business_grant_events
            WHERE user_subject=? AND revision>? ORDER BY revision""", (subject, original)):
        selected = json.loads(after)
        if (step != revision + 1 or catalog.digest(json.loads(before)) != permissions
                or not isinstance(selected, list) or not required.issubset(selected)):
            return False
        revision, permissions = step, catalog.digest(selected)
    return revision == grant["revision"] and permissions == catalog.digest(grant["permissions"])


def renew(db, service, row, record, options, stamps, *, allow_same_principal=False):
    """Reauthorize only an already presented answer and a fresh projection."""
    if (row["state"] != "answered" or options.get("toolReceiptVersion") != 2
            or not enabled("presentation-use") or not enabled("derived-read")):
        return
    tid, subject = row["id"], row["subject"]
    from .conversation_tool_resources import projections
    from .conversation_tool_progress import _SNAPSHOTS
    value = projections(db, service, row, allow_same_principal=allow_same_principal)
    if value:
        # Never use proof of a subset of calls to renew a complete answer.
        host = value["binding"]
        # A cache hit has its own ledger row but shares the exact original output.
        observed = {(name, digest) for name, digest in db.execute("""SELECT name,result_hash
            FROM conversation_tool_calls WHERE turn=? AND name NOT IN
            ('discover','describe','read_result','list_results')""", (tid,))}
        if (observed != value["observed"] or any(k not in _SNAPSHOTS | {"analyze_results"} for k, _ in observed)
                or not presentation.origin(db, row) or not any(
                    rule.get("links") and catalog.digest(rule) == record["route_hash"]
                    for rule in catalog.approved(subject, host))):
            return
        origin = conv.endpoints(db, subject)[row["endpoint"]]
        catalog.verify(service, subject, host, origin["credential"])
        return value
    if options["historySources"]:
        return
    saved = db.execute("SELECT * FROM conversation_tool_resume WHERE turn=? AND expires>?", (tid, time.time())).fetchone()
    if not saved:
        return
    value = store.unseal(service, dict(turn="resume/" + tid, sealed=saved["sealed"]))
    proof = value.get("revalidation")
    if (not proof or proof.get("version") != 1 or not value.get("snapshots")
            or value["expires"] != saved["expires"] or value["answer"] != catalog.digest(row["answer"])
            or proof["catalog"] != stamps["catalogVersion"]
            or proof["context"] != _context(row, record, options, options["toolEvidence"])
            or not presentation.origin(db, row)):
        return
    grant = service.user_grants.get(subject)
    req = _requirements(db, service, row, record, value)
    if not continuous(db, subject, grant, value["grant"], proof["permissions"],
                      {p for _, _, p in proof["requirements"]["reads"]}):
        return
    if proof["requirements"] != req:
        if not (allow_same_principal and req is not None
                and proof["requirements"].get("reads") == req.get("reads")
                and store._same_principal_generation(
                    service, subject, conv.endpoints(db, subject)[row["endpoint"]]["credential"],
                    store.scope_of(record["session_pin"]), proof["requirements"].get("session"))):
            return
    host = value["binding"]
    if not any(rule.get("links") and catalog.digest(rule) == record["route_hash"]
               for rule in catalog.approved(subject, host)):
        return
    origin = conv.endpoints(db, subject)[row["endpoint"]]
    catalog.verify(service, subject, host, origin["credential"])
    scope = store.scope_of(record["session_pin"])
    pin = catalog.pin(service, subject, origin["credential"], scope, origin["hostType"])
    return dict(binding=host, expires=value["expires"], grant=grant["revision"],
                renewedPin=(scope, pin), snapshots=value["snapshots"])


def _binding(db, row, record, answer):
    # Adding a file later changes toolEvidence, but never changes the settled reads.
    return catalog.digest([row["subject"], row["conversation"], row["epoch"], row["endpoint"], row["id"],
                           row["input_hash"], record["route_hash"], store.evidence(db, record, answer, with_files=False)])


def retain_text_proof(db, service, row, record, answer):
    """Freeze only verified source requirements. Never persist result data here."""
    from base64 import b64encode
    from . import conversation_tool_resources as resources
    from .conversation_tool_progress import _SNAPSHOTS
    from .session_secrets import SessionSecretError

    tid = row["id"]
    observed = {tuple(r) for r in db.execute("""SELECT name,result_hash FROM conversation_tool_calls
        WHERE turn=? AND name NOT IN ('discover','describe','read_result','list_results')""", (tid,))}
    if not observed or not all(k in _SNAPSHOTS or k == "analyze_results" for k, _ in observed):
        return
    records = db.execute("""SELECT v.* FROM conversation_result_versions v
        JOIN conversation_tool_calls c USING(turn,call_id)
        WHERE v.turn=? AND v.slot=0 AND v.kind=c.name AND v.digest=c.result_hash AND c.state='done'""",
                         (tid,)).fetchall()
    if observed != {(v["kind"], v["digest"]) for v in records}:
        return
    required = set()
    host = None
    for v in records:
        pair = (v["result_id"], v["version"])
        sources = resources._sources(db, pair)
        if not sources:
            return
        scope = resources._context(row, pair, v["call_id"], v["kind"], v["digest"],
                                   v["created"], v["expires"], sources)
        try:
            value = store.unseal(service, dict(turn=scope, sealed=v["sealed"]))
        except (SessionSecretError, ValueError, TypeError):
            return
        if "catalog" in value or (host and host != value["binding"]):
            return
        host = value["binding"]
        required.update(map(tuple, sources))
    proof = dict(binding=host, sources=sorted(required), expires=max(v["expires"] for v in records))
    sealed = store.seal(service, "history/v1/" + _binding(db, row, record, answer), proof)
    db.execute("""UPDATE conversation_turn_contexts SET options=json_insert(options,'$.historyReadProof',?)
                  WHERE turn=? AND json_extract(options,'$.toolReceiptVersion')=2""",
               (b64encode(sealed).decode("ascii"), tid))


def retain_legacy(db, service, now):
    """One opportunity to verify intact legacy records before the ordinary sweep."""
    for row in db.execute("""SELECT t.*,json_extract(x.options,'$.toolEvidence') AS evidence
        FROM conversation_turns t JOIN conversation_turn_contexts x ON x.turn=t.id
        WHERE t.id IN (SELECT turn FROM conversation_result_versions WHERE slot=0 AND expires<=?)
        AND t.state='answered' AND json_extract(x.options,'$.toolReceiptVersion')=2
        AND json_extract(x.options,'$.historyReadProof') IS NULL""", (now,)):
        record = store.run(db, row["id"])
        if not record or not row["evidence"]:
            continue
        try:
            if store.evidence(db, record, row["answer"]) == row["evidence"]:
                retain_text_proof(db, service, row, record, row["answer"])
        except (PermissionError, ValueError, KeyError, TypeError):
            continue


def text_permitted(db, service, row, record, options):
    """Only for rendered text after expiry. Never return pins, handles or snapshots."""
    from base64 import b64decode
    from .conversation_tool_resources import _generation
    sealed = options.get("historyReadProof")
    if (not sealed or options.get("toolReceiptVersion") != 2 or not enabled("presentation-use")
            or not enabled("derived-read") or not presentation.origin(db, row)):
        return False
    subject, tid = row["subject"], row["id"]
    proof = store.unseal(service, dict(turn="history/v1/" + _binding(db, row, record, row["answer"]),
                                      sealed=b64decode(sealed, validate=True)))
    if time.time() < proof["expires"] or not proof["sources"]:
        return False
    host = proof["binding"]
    if not any(r.get("links") and catalog.digest(r) == record["route_hash"] for r in catalog.approved(subject, host)):
        return False
    token = conv.endpoints(db, subject)[row["endpoint"]]["credential"]
    catalog.verify(service, subject, host, token)
    grant = service.user_grants.get(subject)
    for domain, permission, revision, digest, generation in proof["sources"]:
        if not continuous(db, subject, grant, revision, digest, {permission}):
            return False
        if (_generation(service, subject, token, domain) != generation
                and not store._same_principal_generation(service, subject, token, domain, generation)):
            return False
    return True
