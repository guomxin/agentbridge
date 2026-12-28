"""Common proof for a direct list or read checkpoint selected on a later host."""
import time

from . import conversation_compaction as compact, conversation_context as context
from . import conversation_presentation as presentation, conversations as conv
from . import conversation_tool_catalog as catalog, conversation_tool_store as store
from .conversation_controls import enabled


def previous(db, row):
    # Never search past an intervening question or stopped/incomplete turn.
    return db.execute("""SELECT t.*,json_extract(c.options,'$.analysisCheckpoint') AS checkpoint,
        json_extract(c.options,'$.analysisClaim') AS resumed FROM conversation_turns t
        LEFT JOIN conversation_turn_contexts c ON c.turn=t.id
        WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.ticket<?
        ORDER BY t.ticket DESC LIMIT 1""",
        (row["subject"], row["conversation"], row["epoch"], row["ticket"])).fetchone()


def _same_project(db, row, parent):
    return db.execute("""SELECT 1 FROM conversation_turn_contexts a, conversation_turn_contexts b
        WHERE a.turn=? AND b.turn=?
        AND json_extract(a.options,'$.project') IS json_extract(b.options,'$.project')
        AND json_extract(a.options,'$.projectRevision') IS json_extract(b.options,'$.projectRevision')""",
        (parent["id"], row["id"])).fetchone()


def _authorized(db, service, row, parent, data, *, switch="links"):
    """Check the original route as well as the host receiving this reference."""
    if (not enabled("presentation-use") or not enabled("derived-read")
            or not presentation.origin(db, parent, as_of=row["created"])
            or service.user_grants.get(row["subject"])["revision"] != data["grant"]
            or not _same_project(db, row, parent)):
        return False
    origin = conv.endpoints(db, row["subject"]).get(parent["endpoint"])
    record = store.run(db, parent["id"])
    host = data["binding"]
    if not origin or not record or not any(
            rule.get(switch) and catalog.matches_prior_route(rule, record["route_hash"])
            for rule in catalog.approved(row["subject"], host)):
        return False
    catalog.verify(service, row["subject"], host, origin["credential"])
    return True


def load(db, service, row, parent, audience, *, historical=False, snapshots_only=False):
    # Only a separately authorized history selection may look past the prior
    # ticket. Positional choices and checkpoint transfers always require it.
    from . import conversation_decisions as decisions
    if (not parent or parent["state"] != "answered"
            or (not historical and context.previous_ticket(row) != parent["ticket"])
            or not context.source(db, row, parent["ticket"])
            or not presentation.delivered(db, row, parent)
            or not store.can_receive(db, parent["id"], audience)
            or not decisions.permitted(db, service, parent, {"audience": row["channel"]})):
        return
    tid = parent["id"]
    if snapshots_only:
        from .conversation_tool_resources import projections
        value = projections(db, service, parent)
        if value:
            return value if _authorized(db, service, row, parent, value) else None
    record = db.execute("SELECT * FROM conversation_tool_resume WHERE turn=?", (tid,)).fetchone()
    if not record or record["expires"] <= time.time():
        return
    value = store.unseal(service, dict(turn="resume/" + tid, sealed=record["sealed"]))
    # This table also contains ordinary, non-transferable file references.
    if (not {"binding", "grant", "expires", "answer"} <= value.keys()
            or value["answer"] != catalog.digest(parent["answer"]) or value["expires"] != record["expires"]):
        return
    if snapshots_only and value["grant"] != service.user_grants.get(row["subject"])["revision"]:
        import json
        from .conversation_tool_revalidation import renew
        options = db.execute("SELECT options FROM conversation_turn_contexts WHERE turn=?", (tid,)).fetchone()
        value = renew(db, service, parent, store.run(db, tid), json.loads(options[0]),
                      service.skill_catalog_stamps(row["subject"]))
    if value and _authorized(db, service, row, parent, value):
        return value


def proof(db, parent, value):
    from .conversation_tool_links import dependencies
    tid = parent["id"]
    if "renewedPins" in value:
        return dict(parent=tid, pins=value["renewedPins"], binding=value["binding"], grant=value["grant"],
                    versions=[pair for _, _, pair in value["snapshots"]])
    if "renewedPin" in value:
        return dict(parent=tid, pins=[value["renewedPin"]], binding=value["binding"], grant=value["grant"])
    pins = []
    for source, pin in store.protected(db, tid):
        pins.append((store.scope_of(pin), pin.split(":", 1)[-1]))
        pins.extend((domain, stamp) for domain, _, stamp in dependencies(db, source))
    return dict(parent=tid, pins=pins, binding=value["binding"], grant=value["grant"])


def inherit(db, row, parent, value):
    """Carry the precise dependencies even when no prior text is sent."""
    tid = parent["id"]
    compact.inherit(db, row["id"], parent, exact=True)
    db.execute("""UPDATE conversation_turn_contexts SET
        options=json_set(options,'$.historySources',json_object(?,?)) WHERE turn=?""",
        (tid, compact._hash(parent), row["id"]))
    return proof(db, parent, value)


def validate(db, service, row, data):
    """Revalidate both sides on each model request, tool step and finish."""
    if data.get("historical"):
        parent = db.execute("""SELECT * FROM conversation_turns WHERE id=? AND subject=? AND conversation=?
            AND epoch=? AND ticket<? AND state='answered'""",
            (data["parent"], row["subject"], row["conversation"], row["epoch"], row["ticket"])).fetchone()
    else:
        parent = previous(db, row)
    edge = db.execute("SELECT digest FROM conversation_dependencies WHERE turn=? AND source=?",
                      (row["id"], data["parent"])).fetchone()
    if (not parent or parent["id"] != data["parent"] or not edge or edge[0] != compact._hash(parent)
            or not _authorized(db, service, row, parent, data)):
        raise PermissionError
    target = conv.endpoints(db, row["subject"]).get(row["endpoint"])
    if not target:
        raise PermissionError
    if data.get("versions"):
        from .conversation_tool_resources import projections
        value = projections(db, service, parent)
        if not value or data["versions"] != [pair for _, _, pair in value["snapshots"]]:
            raise PermissionError
    for domain, stamp in data["pins"]:
        if catalog.pin(service, row["subject"], target["credential"], domain, row["host"]) != stamp:
            raise PermissionError
    return parent
