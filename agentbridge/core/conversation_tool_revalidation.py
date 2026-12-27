"""Renew the facts of a completed single-source read, never its authority.

The normal grant stamp is still mandatory for running turns and all handles.
Only the expiring sealed projection can prove that a past read is independent.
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


def capture(db, service, row, state, value, answer):
    """Optional v1 proof inside the same encrypted snapshot with the same TTL."""
    if not state["route"].get("autonomy") or state["view"]["history"] or state.get("reference"):
        return
    tid, subject = row["id"], row["subject"]
    options = json.loads(db.execute("SELECT options FROM conversation_turn_contexts WHERE turn=?", (tid,)).fetchone()[0])
    if (options.get("historySources") != {} or options.get("decision", {}).get("materials") != []
            or options.get("methodBindings") or options.get("approvalObservation")):
        return
    record = store.run(db, tid)
    requirements = _requirements(db, service, row, record, value)
    if not requirements:
        return
    grant = service.user_grants.get(subject)
    stamps = service.skill_catalog_stamps(subject)
    if grant["revision"] != value["grant"] or catalog.digest(stamps) != options["toolStamp"]:
        return
    return dict(version=1, requirements=requirements, permissions=catalog.digest(grant["permissions"]),
                catalog=stamps["catalogVersion"], context=_context(row, record, options, store.evidence(db, record, answer)))


def _continuous(db, subject, grant, original, proof):
    """An intervening revoke, a duplicate revision or a missing audit edge is terminal."""
    required = {permission for _, _, permission in proof["requirements"]["reads"]}
    revision, permissions = original, proof["permissions"]
    if type(revision) is not int or not 0 < revision < grant["revision"]:
        return False
    for step, before, after in db.execute("""SELECT revision,before_json,after_json FROM user_business_grant_events
            WHERE user_subject=? AND revision>? ORDER BY revision""", (subject, original)):
        selected = json.loads(after)
        if (step != revision + 1 or catalog.digest(json.loads(before)) != permissions
                or not isinstance(selected, list) or not required.issubset(selected)):
            return False
        revision, permissions = step, catalog.digest(selected)
    return revision == grant["revision"] and permissions == catalog.digest(grant["permissions"])


def renew(db, service, row, record, options, stamps):
    """Reauthorize only an already presented answer and a fresh projection."""
    if (row["state"] != "answered" or options.get("toolReceiptVersion") != 2 or options["historySources"]
            or not enabled("presentation-use") or not enabled("derived-read")):
        return
    tid, subject = row["id"], row["subject"]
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
    if (not _continuous(db, subject, grant, value["grant"], proof)
            or proof["requirements"] != _requirements(db, service, row, record, value)):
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
