"""Native turn receipts. Older readers cannot validate the new provenance type."""
import json

from . import conversation_tool_catalog as catalog, conversation_tasks

MARK = "native-tools-v1"
MULTI = "native-tools-v2"  # new storage proof, independent of the host wire protocol


def initialize(db):
    from . import conversation_tool_resume, conversation_tool_links, conversation_tool_delivery
    from . import conversation_actions
    for extra in (conversation_tool_resume, conversation_tool_links, conversation_tool_delivery, conversation_actions):
        extra.initialize(db)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS conversation_tool_runs(
          turn TEXT PRIMARY KEY, route_hash TEXT NOT NULL, owner_hash TEXT NOT NULL,
          revision TEXT NOT NULL, step INTEGER NOT NULL, phase TEXT NOT NULL,
          payload_hash TEXT NOT NULL, system_hash TEXT NOT NULL, session_pin TEXT, sealed BLOB);
        CREATE TABLE IF NOT EXISTS conversation_tool_steps(
          turn TEXT NOT NULL, step INTEGER NOT NULL, batch_id TEXT NOT NULL,
          request_hash TEXT NOT NULL, snapshot TEXT NOT NULL, state TEXT NOT NULL,
          PRIMARY KEY(turn,step), UNIQUE(turn,batch_id));
        CREATE TABLE IF NOT EXISTS conversation_tool_calls(
          turn TEXT NOT NULL, step INTEGER NOT NULL, ordinal INTEGER NOT NULL,
          call_id TEXT NOT NULL, native_hash TEXT NOT NULL, input_hash TEXT NOT NULL,
          name TEXT NOT NULL, state TEXT NOT NULL, result_hash TEXT,
          PRIMARY KEY(turn,call_id), UNIQUE(turn,native_hash), UNIQUE(turn,step,ordinal));
        CREATE TABLE IF NOT EXISTS conversation_tool_sources(
          turn TEXT NOT NULL, step INTEGER NOT NULL, ordinal INTEGER NOT NULL, sealed BLOB NOT NULL,
          PRIMARY KEY(turn,step,ordinal));
        CREATE TABLE IF NOT EXISTS conversation_result_versions(
          result_id TEXT NOT NULL, version INTEGER NOT NULL CHECK(version>0),
          turn TEXT NOT NULL REFERENCES conversation_turns(id),
          call_id TEXT NOT NULL, slot INTEGER NOT NULL CHECK(slot>=0),
          kind TEXT NOT NULL, sealed BLOB NOT NULL, digest TEXT NOT NULL,
          created REAL NOT NULL, expires REAL NOT NULL CHECK(expires>created),
          PRIMARY KEY(result_id,version), UNIQUE(turn,call_id,slot),
          FOREIGN KEY(turn,call_id) REFERENCES conversation_tool_calls(turn,call_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS crv_expiry ON conversation_result_versions(expires);
        CREATE TABLE IF NOT EXISTS conversation_result_sources(
          result_id TEXT NOT NULL, version INTEGER NOT NULL,
          source_key TEXT NOT NULL, permission TEXT NOT NULL,
          grant_revision INTEGER NOT NULL, grant_digest TEXT NOT NULL, generation TEXT NOT NULL,
          PRIMARY KEY(result_id,version,source_key,permission),
          FOREIGN KEY(result_id,version) REFERENCES conversation_result_versions(result_id,version) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS crs_revoke ON conversation_result_sources(source_key,generation,permission);
        CREATE TRIGGER IF NOT EXISTS conversation_tool_cleanup AFTER UPDATE OF state ON conversation_turns
        WHEN NEW.state IN ('stopped','answered')
        BEGIN
          UPDATE conversation_tool_runs SET sealed=NULL,phase=NEW.state WHERE turn=NEW.id;
          DELETE FROM conversation_tool_sources WHERE turn=NEW.id AND NEW.state='stopped';
          UPDATE conversation_tool_steps SET state='stopped' WHERE turn=NEW.id AND state='pending';
          UPDATE conversation_tool_calls SET state=CASE state WHEN 'running' THEN 'unknown' ELSE 'skipped' END
            WHERE turn=NEW.id AND state IN ('pending','running');
        END;
    """)


def erase(db, cid):
    for table in ("conversation_tool_resume", "conversation_tool_links", "conversation_tool_files",
                  "conversation_tool_sources", "conversation_tool_steps", "conversation_tool_calls", "conversation_tool_runs"):
        db.execute(f"DELETE FROM {table} WHERE turn IN (SELECT id FROM conversation_turns WHERE conversation=?)", (cid,))


def run(db, tid):
    return db.execute("SELECT * FROM conversation_tool_runs WHERE turn=?", (tid,)).fetchone()


def inherited(db, tid):
    return db.execute("""SELECT 1 FROM conversation_provenance p JOIN conversation_tool_runs t
        ON t.turn=p.source WHERE p.turn=? LIMIT 1""", (tid,)).fetchone() is not None


def scope_of(pin):
    if not pin:
        return None
    # V1 used the bare Yuque digest. Never reinterpret an unknown new scope.
    if ":" not in pin:
        return "yuque"
    name, value = pin.split(":", 1)
    if not value or name not in catalog.SWITCHES:
        raise PermissionError
    return name


def scope_domain(scope):
    return "database" if scope == "freeSql" else scope


def protected(db, tid):
    return db.execute("""SELECT t.turn,t.session_pin FROM conversation_provenance p
        JOIN conversation_tool_runs t ON t.turn=p.source
        WHERE p.turn=? AND t.session_pin IS NOT NULL""", (tid,))


def joined(db, tid):
    return db.execute("""SELECT 1 FROM conversation_provenance p JOIN conversation_tool_links l
                         ON l.turn=p.source WHERE p.turn=? LIMIT 1""", (tid,)).fetchone() is not None


def domains(db, tid):
    from .conversation_tool_links import dependencies
    result = set()
    for source, stamp in protected(db, tid):
        result.add(scope_domain(scope_of(stamp)))
        result.update(scope_domain(name) for name, _, _ in dependencies(db, source))
    return result


def _operations_match(db, source, audience, pin):
    if audience.get("operations") == pin:
        return True
    if not audience.get("autonomy") or not audience.get("operationAudience"):
        return False
    # Match the receiving endpoint's complete scope set at the original revision.
    # permitted() separately authenticates that revision and every intervening grant.
    row = db.execute("""SELECT json_extract(options,'$.historyGrantRevision')
        FROM conversation_turn_contexts WHERE turn=?""", (source,)).fetchone()
    subject, scopes = audience["operationAudience"]
    return bool(row and row[0] and catalog.digest([subject, row[0], scopes]) == pin)


def can_receive(db, tid, audience):
    if not audience:
        return not inherited(db, tid)
    try:
        from .conversation_tool_links import dependencies
        if not audience.get("autonomy") and db.execute("""SELECT 1 FROM conversation_provenance p
                JOIN conversation_turn_contexts c ON c.turn=p.source WHERE p.turn=?
                AND json_extract(c.options,'$.toolReceiptVersion')=2""", (tid,)).fetchone():
            return False
        if any(key not in audience["keys"] for key, in db.execute("""
                SELECT k.value FROM conversation_provenance p
                JOIN conversation_turn_contexts c ON c.turn=p.source, json_each(c.options,'$.resultSource.keys') k
                WHERE p.turn=?""", (tid,))):
            return False
        if not audience.get("freeSql") and db.execute("""SELECT 1 FROM conversation_provenance p
                JOIN conversation_turn_contexts c ON c.turn=p.source, json_each(c.options,'$.resultSource.sources') s
                WHERE p.turn=? AND json_extract(s.value,'$[1]')='database.free.read' LIMIT 1""", (tid,)).fetchone():
            return False
        for source, stamp in protected(db, tid):
            linked = dependencies(db, source)
            if audience.get("autonomy"):
                for extra, key, pin in linked:
                    if (key not in audience["keys"] or extra == "freeSql" and not audience.get("freeSql")
                            or extra == "operations" and not _operations_match(db, source, audience, pin)):
                        return False
            else:
                if linked and (audience.get("topic") or "resolve_object" not in audience["keys"]
                               or any(key not in audience["keys"] for _, key, _ in linked)):
                    return False
            scope = scope_of(stamp)
            name = scope_domain(scope)
            if (not audience.get("autonomy") and audience.get("topic") not in (None, name)
                    or scope == "freeSql" and not audience.get("freeSql")
                    or name == "operations" and not _operations_match(db, source, audience, stamp.split(":", 1)[-1])):
                return False
            calls = db.execute("SELECT name,call_id FROM conversation_tool_calls WHERE turn=?", (source,))
            keys = {name for name, cid in calls if not (
                name == "inspect_material" and audience.get("confirmedInspection") == (source, cid))}
            if not keys or not keys <= audience["keys"]:
                return False
    except (PermissionError, KeyError):
        return False
    return True


def bind(db, service, row, token, host, record, scope):
    previous = scope_of(record["session_pin"])
    if previous and scope_domain(previous) != scope_domain(scope):
        raise PermissionError
    if not previous or scope == "freeSql" and previous != scope:
        value = catalog.pin(service, row["subject"], token, scope, host)
        db.execute("UPDATE conversation_tool_runs SET session_pin=? WHERE turn=?",
                   (scope + ":" + value, row["id"]))


def bind_read(db, service, row, token, host, scope, key):
    """Keep the original primary pin. Additional reads use the existing versioned link ledger."""
    record = run(db, row["id"])
    primary = scope_of(record["session_pin"])
    if not primary or scope_domain(primary) == scope_domain(scope):
        return bind(db, service, row, token, host, record, scope)
    if catalog.domain(key) != scope_domain(scope):
        raise PermissionError
    stamp = catalog.pin(service, row["subject"], token, scope, host)
    db.execute("INSERT OR IGNORE INTO conversation_tool_links VALUES(?,?,?,?)", (row["id"], scope, key, stamp))


def unbind_unread(db, tid, domain):
    """Drop dependency pins for a domain that returned login_required with zero data read."""
    changed = bool(db.execute(
        "DELETE FROM conversation_tool_links WHERE turn=? AND domain=?",
        (tid, domain),
    ).rowcount)
    record = run(db, tid)
    if record and scope_of(record["session_pin"]) == domain:
        nxt = db.execute(
            "SELECT domain, tool, stamp FROM conversation_tool_links WHERE turn=? ORDER BY domain, tool LIMIT 1",
            (tid,),
        ).fetchone()
        if nxt:
            db.execute("UPDATE conversation_tool_runs SET session_pin=? WHERE turn=?",
                       (nxt["domain"] + ":" + nxt["stamp"], tid))
            db.execute("DELETE FROM conversation_tool_links WHERE turn=? AND domain=? AND tool=?",
                       (tid, nxt["domain"], nxt["tool"]))
        else:
            db.execute("UPDATE conversation_tool_runs SET session_pin=NULL WHERE turn=?", (tid,))
        changed = True
    return changed


def release_plain(db, tid):
    # A successful tool-free answer with no native inputs retains the same
    # history and indexing behavior as ordinary shared chat on older clients.
    if db.execute("SELECT 1 FROM conversation_provenance WHERE turn=? AND source<>?", (tid, tid)).fetchone():
        return
    if db.execute("""SELECT 1 FROM conversation_turn_contexts WHERE turn=?
                     AND json_type(options,'$.resultSource') IS NOT NULL""", (tid,)).fetchone():
        return
    db.execute("DELETE FROM conversation_provenance WHERE turn=? AND source=?", (tid, tid))
    db.execute("DELETE FROM conversation_tool_runs WHERE turn=?", (tid,))
    db.execute("UPDATE conversation_decisions SET proof=NULL WHERE turn=?", (tid,))
    db.execute("""UPDATE conversation_turn_contexts SET options=json_remove(
                  options,'$.toolProtocol','$.toolStamp','$.toolEvidence','$.toolReceiptVersion') WHERE turn=?""", (tid,))


def seal(service, tid, state):
    return service.session_states.protector.protect(catalog.encode(state), context=(MARK + tid).encode())


def unseal(service, record):
    return json.loads(service.session_states.protector.unprotect(
        record["sealed"], context=(MARK + record["turn"]).encode()))


def remember(db, service, tid, step, ordinal, result):
    """Only the locator of an actually read document survives, never the request or its body."""
    doc = result["document"]
    book = doc.get("book") or {}
    source = {k: doc[k] for k in ("id", "slug", "title", "updatedAt", "contentUpdatedAt") if k in doc}
    if "rowOffset" in result:
        source["rowOffset"] = result["rowOffset"]
    source["book"] = {k: book[k] for k in ("id", "slug", "name") if k in book}
    source["truncated"] = result.get("truncated", False)
    data = seal(service, f"source/{tid}/{step}/{ordinal}", source)
    db.execute("INSERT INTO conversation_tool_sources VALUES(?,?,?,?)", (tid, step, ordinal, data))


def sources(db, service, tid, budget):
    """Only exact, reauthorized ancestors of this turn may supply an earlier locator."""
    items = []
    for entry in db.execute("""SELECT s.* FROM conversation_dependencies d
              JOIN conversation_tool_sources s ON s.turn=d.source
              JOIN conversation_turns t ON t.id=s.turn
              WHERE d.turn=? AND substr(d.digest,1,1)!='[' AND t.state='answered'
              ORDER BY t.ticket DESC, s.step DESC, s.ordinal DESC""", (tid,)):
        scope = f"source/{entry['turn']}/{entry['step']}/{entry['ordinal']}"
        item = unseal(service, dict(turn=scope, sealed=entry["sealed"]))
        budget -= len(catalog.encode(item)) + 1
        if budget < 0:
            break
        items.append(item)
    return items


def evidence(db, record, answer, *, with_files=True):
    """Commit to every settled call and the delivered answer, including after the payload expires."""
    tid = record["turn"]
    steps = [tuple(r) for r in db.execute(
        "SELECT step,request_hash,state FROM conversation_tool_steps WHERE turn=? ORDER BY step", (tid,))]
    calls = [tuple(r) for r in db.execute(
        """SELECT step,ordinal,name,input_hash,result_hash,state FROM conversation_tool_calls
           WHERE turn=? ORDER BY step,ordinal""", (tid,))]
    if (steps and not calls or len(steps) + 1 != record["step"] or any(s[-1] != "done" for s in steps)
            or any(c[-1] != "done" or c[-2] is None for c in calls)):
        raise PermissionError
    documents = [tuple(r) for r in db.execute(
        "SELECT step,ordinal,hex(sealed) FROM conversation_tool_sources WHERE turn=? ORDER BY step,ordinal", (tid,))]
    from .conversation_tool_links import dependencies
    extra = dependencies(db, tid)
    if extra:
        documents.append(("linked", extra))
    source = db.execute("SELECT json_extract(options,'$.resultSource') FROM conversation_turn_contexts WHERE turn=?",
                        (tid,)).fetchone()
    if source and source[0]:
        documents.append(("resultSource", source[0]))
    files = [tuple(r) for r in db.execute(
        "SELECT id,hex(sealed) FROM conversation_tool_files WHERE turn=? ORDER BY ordinal", (tid,))]
    if with_files and files:
        documents.append(("files", files))
    return catalog.digest([tid, record["owner_hash"], record["revision"], record["session_pin"],
                           steps, calls, documents, answer])


def _session_history_matches(service, subject, domain, predicate):
    """Verify same-principal session continuity backwards via audited session_events."""
    session = service.sessions.find(user_subject=subject, system_id=domain)
    if not session:
        return False
    sid = session.get("session_id")
    expected = session.get("expected_principal_ref")
    principal = session.get("downstream_principal_ref")
    cur_state = session.get("state")
    cur_gen = session.get("authority_generation")
    if (not sid or not expected or principal != expected
            or cur_state not in ("active", "expired", "awaiting_login")
            or type(cur_gen) is not int or cur_gen < 0):
        return False
    if predicate(sid, cur_state, expected, principal, cur_gen):
        return True
    with service.sessions._connect() as sdb:
        events = sdb.execute(
            """SELECT previous_state, new_state, source FROM session_events
               WHERE session_id=? AND user_subject=? AND system_id=?
                 AND event_type='state_changed'
               ORDER BY created_at DESC, rowid DESC""",
            (sid, subject, domain),
        ).fetchall()
    for ev in events:
        if (ev["source"] in ("admin_rebind", "identity_validation")
                or ev["new_state"] != cur_state
                or ev["previous_state"] == "quarantined"
                or ev["new_state"] == "quarantined"):
            return False
        cur_state = ev["previous_state"]
        cur_gen -= 1
        if cur_gen < 0:
            return False
        if predicate(sid, cur_state, expected, principal, cur_gen):
            return True
    return False


def _same_principal_pin(service, subject, identity, scope, recorded_pin, *, grant_revision=None):
    """Allow answered history text across same-principal cookie expiry/re-login, never rebind/revocation."""
    from hashlib import sha256
    domain = scope_domain(scope)
    if domain not in ("smartlight", "taihua", "oa", "yuque"):
        return False
    if domain == "yuque":
        service.user_grants.require(subject, "yuque.content.read")
        conversation_tasks._authorize(service, subject, identity, {"yuque:read"})
    elif domain in ("smartlight", "taihua"):
        conversation_tasks._authorize(service, subject, identity, {domain + ":read"})
        service.user_grants.require_tool(subject, domain + "_session_status", {})
    grant = service.user_grants.get(subject)
    if not grant:
        return False
    rev = grant["revision"] if grant_revision is None else grant_revision

    def _matches(sid, state, expected, principal, gen):
        if state != "active" or gen < 1:
            return False
        if domain == "yuque":
            payload = [subject, "yuque", sid, state, expected, principal, gen]
        else:
            payload = [subject, domain, rev, sid, state, expected, principal, gen]
        return sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest() == recorded_pin

    return _session_history_matches(service, subject, domain, _matches)


def _same_principal_generation(service, subject, identity, domain, recorded_generation):
    """Match a revision-0 projection generation across audited same-principal session transitions."""
    from hashlib import sha256
    if domain not in ("smartlight", "taihua", "oa", "yuque"):
        return False
    if domain == "yuque":
        service.user_grants.require(subject, "yuque.content.read")
        conversation_tasks._authorize(service, subject, identity, {"yuque:read"})
    elif domain in ("smartlight", "taihua"):
        conversation_tasks._authorize(service, subject, identity, {domain + ":read"})
        service.user_grants.require_tool(subject, domain + "_session_status", {})
    elif domain == "oa":
        try:
            conversation_tasks._authorize(service, subject, identity, {"oa:read"})
        except PermissionError:
            conversation_tasks._authorize(service, subject, identity, {"oa:read:addressbook"})
        service.user_grants.require_tool(subject, "oa_session_status", {})

    def _matches(sid, state, expected, principal, gen):
        if state != "active" or gen < 1:
            return False
        payload = [subject, domain, 0, sid, state, expected, principal, gen]
        return sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest() == recorded_generation

    return _session_history_matches(service, subject, domain, _matches)


def _is_tool_free_answered(db, tid, record):
    if record["session_pin"] is not None:
        return False
    return not db.execute(
        """SELECT 1 FROM conversation_tool_calls WHERE turn=?1
           UNION ALL SELECT 1 FROM conversation_tool_links WHERE turn=?1
           UNION ALL SELECT 1 FROM conversation_tool_files WHERE turn=?1
           UNION ALL SELECT 1 FROM conversation_actions WHERE turn=?1
           LIMIT 1""",
        (tid,),
    ).fetchone()


def _closing_oa(service, cur, record, identity, name, stamp, expected):
    # The exact central login notice may finish, never another generation or a tool call.
    if name != "oa" or cur["state"] != "running" or record["phase"] != "direct":
        return False
    state = unseal(service, record)
    return (state.get("expiredPreparation") == [stamp, expected] and
            _same_principal_pin(service, cur["subject"], identity, name, stamp) and
            service.sessions.find(user_subject=cur["subject"], system_id=name)["state"] == "expired")


def permitted(db, service, cur, options, proofs, *, strict=False, web_routes=None):
    tid = cur["id"]
    record = run(db, tid)
    if record is None:
        return "toolProtocol" not in options
    if (not service or options.get("toolProtocol") != 1 or tid not in proofs or not cur["snapshot"]
            or record["phase"] == "stopped"):
        return False
    try:
        multi = options.get("toolReceiptVersion") == 2
        if json.loads(proofs[tid]) != {"type": MULTI if multi else MARK, "turn_id": tid, "revision": record["revision"]}:
            return False
        # Check the inverse of the exact-dependency check in conversation_decisions.
        # A dropped provenance edge must not turn a restatement into unrestricted
        # text, even if the matching dependency row was lost at the same time.
        history = options.get("historySources")
        if not isinstance(history, dict):
            return False
        if history:
            parents = db.execute("""SELECT DISTINCT p.source FROM json_each(?) h
                JOIN conversation_provenance p ON p.turn=h.key""", (json.dumps(history),))
            if any(source not in proofs for source, in parents):
                return False
        from . import conversations as conv
        subject = cur["subject"]
        routes = web_routes if web_routes is not None and not strict else conv.endpoints(db, subject)
        route = routes.get(cur["endpoint"])
        binding = db.execute("SELECT generation FROM conversation_turn_bindings WHERE turn=?", (tid,)).fetchone()
        if not route or not binding or not conv._matches(route, binding[0]):
            return False
        identity = route["credential"]
        if record["owner_hash"] != catalog.digest([subject, identity, cur["conversation"], cur["epoch"], cur["endpoint"]]):
            return False
        # The sealed run is disposable. Read-side proofs survive completion and feature rollback.
        if not options.get("toolStamp"):
            return False
        conversation_tasks._authorize(service, subject, identity, set())
        if cur["state"] == "answered" and (
            record["phase"] != "answered" or options.get("toolEvidence") != evidence(db, record, cur["answer"])
        ):
            return False
        if cur["state"] == "answered" and "resultSource" in options:
            from .conversation_tool_continuation import result_text_permitted
            if not result_text_permitted(db, service, cur, options["resultSource"], identity, strict=strict):
                return False
        from .skill_catalog_version import permission_version
        # Older receipts may bind the whole catalog. Only materialize it
        # when the live permission digest alone cannot prove this receipt.
        stamps = (None if options["toolStamp"] == catalog.digest(permission_version(service, subject))
                  else service.skill_catalog_stamps(subject))
        dynamic = multi and cur["state"] == "answered" and "historyGrantRevision" in options
        if (stamps is not None and options["toolStamp"] != catalog.digest(stamps)
                and options["toolStamp"] != catalog.digest(stamps["permissionVersion"])):
            if not strict and cur["state"] == "answered" and _is_tool_free_answered(db, tid, record) and service.user_grants.get(subject):
                return True
            from .conversation_tool_revalidation import renew, text_permitted
            text_only = not strict and cur["state"] == "answered"
            if dynamic:
                return text_only and text_permitted(db, service, cur, record, options)
            return bool(renew(db, service, cur, record, options, stamps, allow_same_principal=text_only)
                        or text_only and text_permitted(db, service, cur, record, options))
        if dynamic:
            from .conversation_tool_revalidation import dynamic_permitted
            if not dynamic_permitted(db, service, cur, record, options, identity, text_only=not strict):
                return False

        def history_matches(name, stamp):
            if strict or cur["state"] != "answered":
                return False
            if name == "plans" and dynamic:
                # A plan pin includes the entire OA session, even for the
                # public contract catalogue. Only actual, verified reads count.
                from .conversation_tool_revalidation import text_permitted
                return text_permitted(db, service, cur, record, options)
            return _same_principal_pin(service, subject, identity, name, stamp)

        from .conversation_tool_links import dependencies
        for name, key, stamp in dependencies(db, tid):
            if catalog.domain(key) != (scope_domain(name) if multi else name):
                return False
            if name == "oa":
                from .conversation_tool_oa import _scope
                conversation_tasks._authorize(service, subject, identity, {_scope(key)})
            expected = catalog.pin(service, subject, identity, name, route["hostType"])
            if expected != stamp and not _closing_oa(service, cur, record, identity, name, stamp, expected):
                if not history_matches(name, stamp):
                    return False
        if record["session_pin"] is not None:
            scope = scope_of(record["session_pin"])
            expected = catalog.pin(service, subject, identity, scope, route["hostType"])
            if scope == "oa":
                from .conversation_tool_oa import _scope
                names = db.execute("SELECT DISTINCT name FROM conversation_tool_calls WHERE turn=?", (tid,))
                scopes = {_scope(r[0]) for r in names if catalog.domain(r[0]) == "oa"}
                conversation_tasks._authorize(service, subject, identity, scopes)
            recorded = record["session_pin"].split(":", 1)[-1]
            if recorded != expected and not _closing_oa(service, cur, record, identity, scope, recorded, expected):
                if not history_matches(scope, recorded):
                    return False
        return True
    except Exception:
        return False
