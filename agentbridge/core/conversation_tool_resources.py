"""Ordinal references are per-run. Only sealed, versioned facts can cross runs."""
import json
import time

from . import conversation_tool_catalog as catalog, conversation_tool_store as store
from .conversation_controls import enabled
from .user_grants import TOOL_PERMISSIONS

LIST = "list_results"


def definition(tool):
    return tool(LIST, "按步骤列出可复查结果。旧组移出窗口后仍可用 resultRef 读取，不会重查业务。"
                "historical 表示先前已获准的结果。翻页用 nextOffset。",
                offset=dict(type="integer", minimum=0))


def register(state, ref, source, *, step, ordinal, historical=False):
    if not state["route"].get("autonomy") or ref not in state["refs"]:
        return
    # Seal and unseal may sort dictionary keys. Preserve an explicit order.
    entries = state.setdefault("resultIndex", {})
    if ref not in entries:
        entries[ref] = dict(source=source, step=step, ordinal=ordinal, historical=historical,
                            position=len(entries))


def restored(state, summary):
    for ordinal, item in enumerate(summary):
        ref, source = item["resultRef"], item["source"]
        register(state, ref, source, step=0, ordinal=ordinal, historical=True)
        if "version" in item:
            state["resultIndex"][ref]["version"] = item["version"]


def bounded_page(entries, offset):
    """Use stable item offsets. Size the serialized response, including UTF-8."""
    from .conversation_tool_catalog import encode
    if not 0 <= offset <= len(entries):
        raise ValueError
    items = []
    room = 3840
    for entry in entries[offset:]:
        size = len(encode(entry)) + 1
        if items and size > room:
            break
        items.append(entry)
        room -= size
    end = offset + len(items)
    return dict(items=items, nextOffset=end if end < len(entries) else None)


def list_results(state, args):
    if not state["route"].get("autonomy"):
        raise ValueError
    offset = args.get("offset", 0)
    entries = sorted(state.get("resultIndex", {}).items(), key=lambda pair: pair[1]["position"])
    items = [dict(resultRef=ref, **data) for ref, data in entries
             if ref in state["refs"] and (data["historical"] or data["source"] in state["index"])]
    return dict(status="succeeded", result=bounded_page(items, offset))


def _sources(db, pair):
    return [list(r) for r in db.execute("""SELECT source_key,permission,grant_revision,grant_digest,generation
        FROM conversation_result_sources WHERE result_id=? AND version=? ORDER BY source_key,permission""", pair)]


def _generation(service, subject, token, domain):
    from .conversation_tool_field import _binding
    binding = _binding(service, subject, token, domain)
    if (binding.state == "active" and binding.expected and binding.principal == binding.expected
            and binding.session and binding.generation):
        return binding._replace(revision=0).stamp()


def _context(row, pair, call_id, key, stamp, created, expires, sources):
    return "result/" + catalog.digest([row["subject"], row["conversation"], row["epoch"], row["id"],
                                      *pair, call_id, key, stamp, created, expires, sources])


def settle(db, service, row, state, token, call, output):
    """Complete the reserved call and publish its immutable projection in one transaction."""
    from . import conversation_tool_resume as resume
    from .conversation_tool_progress import _SNAPSHOTS
    from .conversation_tool_scope import adapter_args

    key, tid, call_id = call["key"], row["id"], catalog.digest(call["callId"])
    from . import conversation_actions
    conversation_actions.settle(db, service, row, state, call, output)
    stamp = catalog.digest(output)
    changed = db.execute("""UPDATE conversation_tool_calls SET state='done',result_hash=?
        WHERE turn=? AND call_id=? AND name=? AND state='running'""", (stamp, tid, call_id, key))
    if changed.rowcount != 1:
        raise PermissionError
    if (not state["route"].get("autonomy") or not state["route"].get("links")
            or call["callId"] in state["private"].get("reused", {})
            or output.get("status") != "succeeded" or not isinstance(output.get("result"), dict)
            or state["private"].get("mediaLookup") or not enabled("derived-read")):
        return
    now = time.time()
    expires = now + resume.LIFETIME
    args = adapter_args(call)
    if key == "analyze_results":
        refs = [args["resultRef"], *args.get("additionalRefs", []), *args.get("rightAdditionalRefs", [])]
        if "rightRef" in args:
            refs.append(args["rightRef"])
        inherited = {}
        for ref in refs:
            pair = state["private"].get("versions", {}).get(ref)
            if not pair or not (deps := _sources(db, pair)):
                return
            until, = db.execute("SELECT expires FROM conversation_result_versions WHERE result_id=? AND version=?", pair).fetchone()
            expires = min(expires, until)
            for source in deps:
                inherited[tuple(source[:2])] = source
        sources = sorted(inherited.values())
    elif key in _SNAPSHOTS and key in TOOL_PERMISSIONS:
        subject, domain = row["subject"], catalog.domain(key)
        grant = service.user_grants.get(subject)
        generation = _generation(service, subject, token, domain)
        if not generation or not grant or TOOL_PERMISSIONS[key] not in grant["permissions"]:
            return
        sources = [[domain, TOOL_PERMISSIONS[key], grant["revision"], catalog.digest(grant["permissions"]), generation]]
    else:
        return
    if expires <= now:
        return
    result_id = catalog.digest([row["subject"], row["conversation"], row["epoch"], key, args])
    version = db.execute("SELECT coalesce(max(version),0)+1 FROM conversation_result_versions WHERE result_id=?",
                         (result_id,)).fetchone()[0]
    pair = [result_id, version]
    # These are adapter results, not assistant instructions. The authenticated
    # call, source permissions and generations below are the actual dependencies.
    value = dict(output=resume.projection(output), binding=state["binding"])
    context = _context(row, pair, call_id, key, stamp, now, expires, sources)
    db.execute("INSERT INTO conversation_result_versions VALUES(?,?,?,?,0,?,?,?,?,?)",
               (*pair, tid, call_id, key, store.seal(service, context, value), stamp, now, expires))
    db.executemany("INSERT INTO conversation_result_sources VALUES(?,?,?,?,?,?,?)", [pair + dep for dep in sources])


def projections(db, service, parent):
    """Verify the stored call, owner, schema, grants and downstream generation before reuse."""
    from . import conversations as conv, conversation_tool_revalidation as grants
    from .session_secrets import SessionSecretError
    subject, tid = parent["subject"], parent["id"]
    records = db.execute("""SELECT v.* FROM conversation_result_versions v
        JOIN conversation_tool_calls c USING(turn,call_id)
        WHERE v.turn=? AND v.expires>? AND v.slot=0 AND v.kind=c.name AND v.digest=c.result_hash AND c.state='done'
        ORDER BY c.step,c.ordinal""", (tid, time.time())).fetchall()
    if not records:
        return
    token = conv.endpoints(db, subject)[parent["endpoint"]]["credential"]
    grant = service.user_grants.get(subject)
    snapshots, pins = [], {}
    for item in records:
        pair = [item["result_id"], item["version"]]
        sources = _sources(db, pair)
        if not sources:
            return
        context = _context(parent, pair, item["call_id"], item["kind"], item["digest"],
                           item["created"], item["expires"], sources)
        try:
            value = store.unseal(service, dict(turn=context, sealed=item["sealed"]))
        except (SessionSecretError, ValueError, TypeError):
            return
        if "catalog" in value and value["catalog"] != service.skill_catalog_stamps(subject)["catalogVersion"]:
            return
        for domain, permission, revision, digest, generation in sources:
            if (not grants.continuous(db, subject, grant, revision, digest, {permission})
                    or _generation(service, subject, token, domain) != generation):
                return
            pins[domain] = catalog.pin(service, subject, token, domain, parent["host"])
        snapshots.append((item["kind"], catalog.encode(value["output"]).decode(), pair))
    return dict(snapshots=snapshots, binding=value["binding"], grant=grant["revision"],
                observed={(r["kind"], r["digest"]) for r in records},
                expires=min(r["expires"] for r in records), renewedPins=list(pins.items()))
