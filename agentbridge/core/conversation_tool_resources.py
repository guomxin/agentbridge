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
        if source == "database_execute":
            from .conversation_database_results import hint
            state["resultIndex"][ref].update(hint(item))
        if "version" in item:
            state["resultIndex"][ref]["version"] = item["version"]
        if "displayedSourcePositions" in item:
            state["resultIndex"][ref]["displayedSourcePositions"] = item["displayedSourcePositions"]
        if item.get("displayedRows"):
            state["resultIndex"][ref]["displayedRows"] = True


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


_YUQUE_DOC_MAX_BYTES = 16 * 1024


def _generation(service, subject, token, domain):
    from .conversation_tool_field import _Binding, _binding
    from .conversation_tasks import _authorize
    if domain == "oa":
        try:
            _authorize(service, subject, token, {"oa:read"})
        except PermissionError:
            _authorize(service, subject, token, {"oa:read:addressbook"})
        service.user_grants.require_tool(subject, "oa_session_status", {})
        session = service.sessions.find(user_subject=subject, system_id="oa") or {}
        grant = service.user_grants.get(subject) or {}
        binding = _Binding(subject, "oa", grant.get("revision", 0),
                           session.get("session_id"), session.get("state"),
                           session.get("expected_principal_ref"), session.get("downstream_principal_ref"),
                           session.get("authority_generation"))
    else:
        binding = _binding(service, subject, token, domain)
    if (binding.state == "active" and binding.expected and binding.principal == binding.expected
            and binding.session and binding.generation):
        return binding._replace(revision=0).stamp()


def _snapshot_permissions(key, args, grant, templates=None):
    if not grant:
        return ()
    selected = set(grant["permissions"])
    if key in TOOL_PERMISSIONS:
        perms = {TOOL_PERMISSIONS[key]}
        if key in {"oa_certificate_prepare_download", "oa_certificate_prepare_downloads"}:
            perms.add("oa.certificate.read")
        elif key == "smartlight_report_export":
            from .user_grants import REPORT_DEPENDENCIES
            perms.add(REPORT_DEPENDENCIES.get(args.get("report_type")))
        elif key == "oa_addressbook_export":
            private = (args.get("source") == "private_contacts"
                       or args.get("source") == "group_members" and args.get("group_type") == "private")
            perms.add("oa.addressbook.private.read" if private else "oa.addressbook.read")
        return tuple(sorted(perms)) if perms <= selected else ()
    if key in ("oa_addressbook_group_list", "oa_addressbook_group_members"):
        group_type = args.get("group_type")
        if group_type is None and key == "oa_addressbook_group_list":
            req = ("oa.addressbook.read", "oa.addressbook.private.read")
            return req if set(req) <= selected else ()
        perm = "oa.addressbook.private.read" if group_type == "private" else "oa.addressbook.read"
        return (perm,) if perm in selected else ()
    if key == "oa_template_list":
        if templates is None:
            return ()
        if templates:
            return tuple(templates)
        # An empty filtered listing still requires access to the tool.
        from .user_grants import PERMISSIONS
        return ("any:" + "|".join(sorted(p for p in PERMISSIONS
                                         if p.startswith("oa.") and p.endswith((".draft", ".submit")))),)
    return ()


def _bounded_projection(key, output):
    from . import conversation_tool_resume as resume
    if key == "database_execute":
        from .conversation_database_results import project
        return project(output)
    projected = resume.projection(output)
    if key != "yuque_document_read" or not isinstance(projected, dict):
        return projected
    res = projected.get("result")
    if not isinstance(res, dict):
        return projected
    if len(catalog.encode(projected)) <= _YUQUE_DOC_MAX_BYTES:
        return projected
    res = dict(res, snapshotTruncated=True)
    bounded = dict(projected, result=res)
    # First reserve space for identity and metadata. Then add only complete
    # outline entries and UTF-8 text that fit after JSON escaping.
    fields = {k: res.pop(k) for k in ("content", "text", "body") if isinstance(res.get(k), str)}
    outline = []
    if isinstance(res.get("structure"), dict):
        structure = res["structure"]
        outline = structure.get("outline")
        res["structure"] = {k: structure[k] for k in ("kind", "linkCount") if k in structure}
    if len(catalog.encode(bounded)) > _YUQUE_DOC_MAX_BYTES:
        return None
    if isinstance(outline, list) and outline:
        keep = []
        for item in outline[:64]:
            if len(catalog.encode([*keep, item])) > 2048:
                break
            keep.append(item)
        res["structure"]["outline"] = keep
        if not keep or len(catalog.encode(bounded)) > _YUQUE_DOC_MAX_BYTES:
            del res["structure"]["outline"]
    for key, text in fields.items():
        lo, hi = 0, min(len(text), _YUQUE_DOC_MAX_BYTES)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            res[key] = text[:mid]
            if len(catalog.encode(bounded)) <= _YUQUE_DOC_MAX_BYTES:
                lo = mid
            else:
                hi = mid - 1
        if lo:
            res[key] = text[:lo]
        else:
            res.pop(key, None)
    length = len(res.get("content", "").splitlines())
    for heading in res.get("structure", {}).get("outline", []):
        if heading.get("line", 0) >= length:
            heading.pop("line", None)
    return bounded if len(catalog.encode(bounded)) <= _YUQUE_DOC_MAX_BYTES else None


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
    if state["route"].get("autonomy"):
        from . import conversation_history_sessions
        conversation_history_sessions.capture(service, row, token, state, call, output)
    stamp = catalog.digest(output)
    changed = db.execute("""UPDATE conversation_tool_calls SET state='done',result_hash=?
        WHERE turn=? AND call_id=? AND name=? AND state='running'""", (stamp, tid, call_id, key))
    if changed.rowcount != 1:
        raise PermissionError
    if key == "read_result" and output.get("text"):
        # A local column review has no session pin of its own. Preserve only
        # the exact source of the read, never a fresh export authorization.
        ref = call["args"]["resultRef"]
        entry = state.get("resultIndex", {}).get(ref, {})
        if entry.get("historical") and entry.get("source") == "database_execute":
            pair = state["private"].get("versions", {}).get(ref)
            if pair:
                source = db.execute("""SELECT turn FROM conversation_result_versions WHERE result_id=?
                    AND version=? AND slot=0 AND kind='database_execute'""", pair).fetchone()
                if source:
                    reviewed = state["private"].setdefault("databaseReviewed", {}).setdefault(source["turn"], [])
                    if pair not in reviewed:
                        reviewed.append(pair)
    if (not state["route"].get("autonomy")
            or call["callId"] in state["private"].get("reused", {})
            or output.get("status") != "succeeded" or not isinstance(output.get("result"), dict)
            or state["private"].get("mediaLookup") or not enabled("derived-read")):
        return
    if key in _SNAPSHOTS or key in {"database_execute", "oa_workflow_history_query", "oa_workflow_history_next"}:
        from .conversation_directory import record_topic
        record_topic(db, row, key)
    if not state["route"].get("links"):
        return
    now = time.time()
    expires = now + resume.LIFETIME
    args = adapter_args(call)
    if key == "analyze_results":
        refs = [args["resultRef"], *args.get("additionalRefs", []), *args.get("rightAdditionalRefs", [])]
        if "rightRef" in args:
            refs.append(args["rightRef"])
        inherited, inputs = {}, set()
        for ref in refs:
            pair = state["private"].get("versions", {}).get(ref)
            if not pair or not (deps := _sources(db, pair)):
                return
            source_row = db.execute("SELECT * FROM conversation_result_versions WHERE result_id=? AND version=?",
                                    pair).fetchone()
            if not source_row:
                return
            if source_row["kind"] == "analyze_results":
                from .session_secrets import SessionSecretError
                try:
                    original = _open(service, dict(row, id=source_row["turn"]), pair, source_row, deps)
                except (SessionSecretError, ValueError, TypeError):
                    return
                if not original.get("inputs"):
                    return
                inputs.update(original["inputs"])
            else:
                inputs.add(source_row["kind"])
            expires = min(expires, source_row["expires"])
            for source in deps:
                key_pair = tuple(source[:2])
                previous = inherited.get(key_pair)
                if previous and previous[4] != source[4]:
                    return
                if not previous or previous[2] > source[2]:
                    inherited[key_pair] = source
        sources = sorted(inherited.values())
    elif key == "database_execute":
        from . import conversation_database_results
        sources = conversation_database_results.dependencies(service, row, state, token, args, output["result"])
        if not sources:
            return
    elif key in _SNAPSHOTS:
        subject, domain = row["subject"], catalog.domain(key)
        grant = service.user_grants.get(subject)
        perms = _snapshot_permissions(key, args, grant, state["private"].get("templateAccess"))
        if not perms:
            return
        try:
            generation = _generation(service, subject, token, domain)
        except (PermissionError, KeyError, ValueError):
            return
        if not generation:
            return
        grant_digest = catalog.digest(grant["permissions"])
        sources = [[domain, perm, grant["revision"], grant_digest, generation] for perm in perms]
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
    projected = _bounded_projection(key, output)
    if projected is None:
        return
    value = dict(output=projected, binding=state["binding"])
    if key == "analyze_results":
        value["inputs"] = sorted(inputs)
    context = _context(row, pair, call_id, key, stamp, now, expires, sources)
    db.execute("INSERT INTO conversation_result_versions VALUES(?,?,?,?,0,?,?,?,?,?)",
               (*pair, tid, call_id, key, store.seal(service, context, value), stamp, now, expires))
    db.executemany("INSERT INTO conversation_result_sources VALUES(?,?,?,?,?,?,?)", [pair + dep for dep in sources])
    if key == "database_execute" and (ref := output["result"].get("queryRef")):
        # Keep the binding on the private export receipt, never in the data snapshot.
        state["private"]["resume"]["database"]["queries"][ref].setdefault("sourceVersions", []).append(pair)


def _open(service, parent, pair, item, sources):
    context = _context(parent, pair, item["call_id"], item["kind"], item["digest"],
                       item["created"], item["expires"], sources)
    return store.unseal(service, dict(turn=context, sealed=item["sealed"]))


def _pins(db, service, parent, token, grant, sources, allow_same_principal):
    from . import conversation_tool_revalidation as grants
    subject = parent["subject"]
    pins = {}
    for domain, permission, revision, digest, generation in sources:
        if domain.startswith("database:"):
            from .conversation_database_results import recheck
            scope = recheck(service, subject, token, (domain, permission, revision, digest, generation))
            if scope not in pins:
                pins[scope] = catalog.pin(service, subject, token, scope, parent["host"])
            continue
        if not grants.continuous(db, subject, grant, revision, digest, {permission}):
            raise PermissionError
        if _generation(service, subject, token, domain) != generation:
            if (not allow_same_principal
                    or not store._same_principal_generation(service, subject, token, domain, generation)):
                raise PermissionError
            pins[domain] = None
        else:
            pins[domain] = catalog.pin(service, subject, token, domain, parent["host"])
    return pins


def projections(db, service, parent, *, allow_same_principal=False, audience=None, selected=None):
    """Whole-answer renewal is all-or-nothing. A result index authorizes each sealed fact separately."""
    from . import conversations as conv
    from .session_secrets import SessionSecretError
    subject, tid = parent["subject"], parent["id"]
    records = db.execute("""SELECT v.* FROM conversation_result_versions v
        JOIN conversation_tool_calls c USING(turn,call_id)
        WHERE v.turn=? AND v.expires>? AND v.slot=0 AND v.kind=c.name AND v.digest=c.result_hash AND c.state='done'
        ORDER BY c.step,c.ordinal""", (tid, time.time())).fetchall()
    if not records:
        return
    origin = conv.endpoints(db, subject).get(parent["endpoint"])
    grant = service.user_grants.get(subject)
    if not origin or not grant:
        return
    snapshots, pins, accepted, required, keys = [], {}, [], set(), set()
    binding, checked, displayed = None, {}, []
    versions = {tuple(pair) for pair in selected} if selected is not None else None
    for item in records:
        pair = [item["result_id"], item["version"]]
        if versions is not None and tuple(pair) not in versions:
            continue
        sources = _sources(db, pair)
        try:
            if not sources or item["kind"] == "oa_template_list" and any(
                    not p[1].startswith("any:") for p in sources):
                raise PermissionError  # Legacy first-permission guesses cannot authorize a renewal.
            value = _open(service, parent, pair, item, sources)
            if "catalog" in value and value["catalog"] != service.skill_catalog_stamps(subject)["catalogVersion"]:
                raise PermissionError
            needed = {item["kind"], *value.get("inputs", ())}
            if audience is not None and (not needed <= audience["keys"]
                    or any(s[1] == "database.free.read" for s in sources) and not audience.get("freeSql")
                    or item["kind"] == "analyze_results" and not value.get("inputs")):
                continue
            # A long analysis may contain dozens of pages with exactly the same
            # authorization evidence. Check it once per transaction, never across turns.
            authority = tuple(map(tuple, sources))
            if authority not in checked:
                checked[authority] = _pins(db, service, parent, origin["credential"], grant,
                                           sources, allow_same_principal)
        except (SessionSecretError, PermissionError, KeyError, ValueError, TypeError):
            if audience is None:
                return
            continue
        if binding and binding != value["binding"]:
            return
        binding = value["binding"]
        pins.update(checked[authority])
        required.update(authority)
        keys.update(needed)
        accepted.append(item)
        from .conversation_tool_display import with_order
        output = with_order(db, service, parent, pair, value["output"])
        if "displayedSourcePositions" in output["result"]:
            displayed.append([pair, output["result"]["displayedSourcePositions"]])
        snapshots.append((item["kind"], catalog.encode(output).decode(), pair))
    if snapshots:
        return dict(snapshots=snapshots, binding=binding, grant=grant["revision"],
                    observed={(r["kind"], r["digest"]) for r in accepted},
                    sources=sorted(required), keys=sorted(keys), displayed=displayed,
                    expires=min(r["expires"] for r in accepted), renewedPins=list(pins.items()))
