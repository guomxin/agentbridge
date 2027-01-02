"""Opt-in, personal text conversations. Membership never grants a business capability."""

from datetime import datetime, timezone
import hashlib
import json
import re
import time
from uuid import uuid4

from .chat_mirror import public_mirror_text
from . import conversation_adapter_revisions, conversation_heads as heads
from .endpoint_instances import LEGACY_OPENCLAW, endpoint_instances
from .workspace_query_delivery import registered


def initialize(db):
    from . import conversation_context, conversation_decisions

    conversation_context.initialize(db)
    conversation_decisions.initialize(db)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS conversation_hosts(
            subject TEXT NOT NULL, instance TEXT NOT NULL, host TEXT NOT NULL,
            version TEXT NOT NULL, credential TEXT NOT NULL,
            PRIMARY KEY(subject,instance));
        CREATE TABLE IF NOT EXISTS conversation_gateway_routes(
            subject TEXT NOT NULL, endpoint_key TEXT NOT NULL, credential TEXT NOT NULL, route_ref TEXT NOT NULL,
            PRIMARY KEY(subject,endpoint_key));
        CREATE TABLE IF NOT EXISTS conversations(
            id TEXT PRIMARY KEY, subject TEXT NOT NULL, title TEXT NOT NULL,
            epoch INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS conversations_owner ON conversations(subject,created);
        CREATE TABLE IF NOT EXISTS conversation_members(
            conversation TEXT NOT NULL, endpoint TEXT NOT NULL, generation TEXT NOT NULL,
            PRIMARY KEY(conversation,endpoint));
        CREATE TABLE IF NOT EXISTS conversation_cursors(
            subject TEXT NOT NULL, surface TEXT NOT NULL, active TEXT, revision INTEGER NOT NULL,
            changed INTEGER NOT NULL, source_message INTEGER, PRIMARY KEY(subject,surface));
        CREATE TABLE IF NOT EXISTS conversation_turns(
            ticket INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, subject TEXT NOT NULL,
            conversation TEXT NOT NULL, epoch INTEGER NOT NULL, endpoint TEXT NOT NULL,
            channel TEXT NOT NULL, instance TEXT NOT NULL, host TEXT NOT NULL, request_key TEXT NOT NULL,
            input_hash TEXT NOT NULL, prompt TEXT NOT NULL, answer TEXT, state TEXT NOT NULL,
            cursor_revision INTEGER NOT NULL,
            dispatch TEXT UNIQUE, run TEXT, snapshot TEXT, attempt INTEGER NOT NULL DEFAULT 0,
            created REAL NOT NULL, deadline REAL NOT NULL,
            UNIQUE(subject,instance,endpoint,request_key));
        CREATE INDEX IF NOT EXISTS conversation_order ON conversation_turns(conversation,epoch,state,ticket);
        CREATE UNIQUE INDEX IF NOT EXISTS conversation_run ON conversation_turns(subject,instance,run)
            WHERE run IS NOT NULL;
        CREATE TABLE IF NOT EXISTS conversation_choices(
            endpoint TEXT NOT NULL, subject TEXT NOT NULL, code TEXT NOT NULL,
            conversation TEXT NOT NULL, epoch INTEGER NOT NULL, generation TEXT NOT NULL,
            expires REAL NOT NULL, PRIMARY KEY(endpoint,subject,code));
        CREATE TABLE IF NOT EXISTS conversation_excluded_history(
            subject TEXT NOT NULL, message_key TEXT NOT NULL, PRIMARY KEY(subject,message_key));
        CREATE TABLE IF NOT EXISTS conversation_intakes(
            request_key TEXT PRIMARY KEY, subject TEXT NOT NULL, endpoint TEXT NOT NULL,
            generation TEXT NOT NULL, input_hash TEXT NOT NULL, mode TEXT NOT NULL);
    """)

    from . import conversation_directory
    from . import conversation_tool_store
    conversation_tool_store.initialize(db)
    conversation_directory.initialize(db)
    from . import conversation_mirrors
    conversation_mirrors.initialize(db)
    heads.initialize(db)


def digest(*fields):
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


def changed():
    from agentbridge.workspace.stores import WorkspaceConflictError

    raise WorkspaceConflictError("CONVERSATION_CHANGED")


def advertise(store, subject, token, context, telegram=None):
    """Record the authenticated adapter handshake separately from the v1 host schema."""
    args = (subject, context["hostInstanceId"], context["agentHost"], context["hostVersion"], token)
    with store._connect() as db:
        row = db.execute(
            "SELECT * FROM conversation_hosts WHERE subject=? AND instance=?", args[:2]
        ).fetchone()
        if not row or tuple(row) != args:
            db.execute("INSERT OR REPLACE INTO conversation_hosts VALUES(?,?,?,?,?)", args)
        if context["agentHost"] == "openclaw" and isinstance(telegram, dict):
            key, ref = telegram.get("endpointKey"), telegram.get("routeRef")
            if (
                isinstance(key, str)
                and re.fullmatch(r"telegram:[^:]{1,512}:[1-9][0-9]{0,15}", key)
                and isinstance(ref, str)
                and re.fullmatch("[a-f0-9]{64}", ref)
            ):
                db.execute(
                    """INSERT INTO conversation_gateway_routes VALUES(?,?,?,?)
                    ON CONFLICT(subject,endpoint_key) DO UPDATE SET credential=excluded.credential,
                    route_ref=excluded.route_ref WHERE credential<>excluded.credential OR route_ref<>excluded.route_ref""",
                    (subject, key, token, ref),
                )


def _gateway_binding(db, subject, ownership):
    # OpenClaw predates the host directory. Its account-owned web endpoint has
    # no workspace_host_bindings row. Only the approved built-in alias is valid.
    row = db.execute(
        """SELECT c.host,c.credential,h.instance_id AS instance,h.display_name,h.revision,
                  a.endpoint_id,a.openclaw_session_key AS session_key,NULL AS credential_ref
        FROM conversation_hosts c JOIN workspace_accounts a ON a.user_subject=c.subject
        JOIN workspace_host_instances h ON h.instance_id='openclaw-default' AND h.host_type='openclaw'
        JOIN agent_host_registrations r ON r.user_subject=c.subject AND r.host_instance_id=c.instance
          AND r.agent_host=c.host AND r.host_version=c.version AND r.token_id=c.credential
        JOIN mcp_identity_tokens t ON t.token_id=c.credential AND t.user_subject=c.subject
        WHERE c.subject=? AND c.host='openclaw' AND c.instance='openclaw-gateway'
          AND r.accepted_level='L3' AND r.compatibility_status='approved'
          AND h.state='enabled' AND a.state='active' AND t.state='active'
          AND julianday(t.expires_at)>julianday('now')""",
        (subject,),
    ).fetchone()
    if (
        row
        and ownership.get(row["endpoint_id"]) == LEGACY_OPENCLAW
        and registered(db, subject, "openclaw", LEGACY_OPENCLAW, row["credential"])
    ):
        return row


def _gateway_telegram(db, subject, row, end):
    from .actionable_results import _telegram_endpoint

    if end["token_id"] != row["credential"]:
        return None
    sender = end["external_subject"]
    account = end["account_id"] or "default"
    legal = {f"telegram:{account}:{sender}"}
    if account == "default":
        legal.add(f"telegram:*:{sender}")
    if end["endpoint_key"] not in legal:
        return None
    reference = db.execute(
        """SELECT route_ref FROM conversation_gateway_routes
        WHERE subject=? AND endpoint_key=? AND credential=?""",
        (subject, end["endpoint_key"], row["credential"]),
    ).fetchone()
    if not reference:
        return None
    try:
        endpoint = _telegram_endpoint(db, subject, end["endpoint_id"])
    except (ValueError, TypeError):
        return None
    return (endpoint["_binding_hash"], reference[0])


def endpoints(db, subject):
    """Reconstruct the current personal routes, including Telegram's actual pairing generation."""
    from agentbridge.workspace.telegram_pilot_links import mirror_binding, mirror_pair_proof

    if not db.execute("SELECT 1 FROM conversation_hosts WHERE subject=?", (subject,)).fetchone():
        return {}
    ownership = endpoint_instances(db, subject)
    routes = {}
    for row in db.execute(
        """SELECT c.*,h.display_name,h.revision,h.adapter_version,h.all_subjects,
                  b.endpoint_id,b.credential_ref,b.session_key
            FROM conversation_hosts c JOIN workspace_host_instances h ON h.instance_id=c.instance
            JOIN workspace_accounts a ON a.user_subject=c.subject
            JOIN workspace_host_bindings b ON b.instance_id=c.instance AND b.account_id=a.account_id
            JOIN agent_host_registrations r ON r.user_subject=c.subject AND r.host_instance_id=c.instance
              AND r.agent_host=c.host AND r.host_version=c.version AND r.token_id=c.credential
            JOIN mcp_identity_tokens t ON t.token_id=c.credential AND t.user_subject=c.subject
            WHERE c.subject=? AND h.host_type=c.host AND h.state='enabled' AND a.state='active'
              AND (h.all_subjects OR EXISTS (SELECT 1 FROM workspace_host_visibility v
                  WHERE v.instance_id=h.instance_id AND v.user_subject=a.user_subject))
              AND t.state='active' AND julianday(t.expires_at)>julianday('now')""",
        (subject,),
    ):
        scope = row["host"], row["instance"]
        if (
            ownership.get(row["endpoint_id"]) != scope
            or row["host"] not in {"pi", "nanobot"}
            or not registered(db, subject, row["host"], scope, row["credential"])
        ):
            continue
        routes[scope] = row
    gateway = _gateway_binding(db, subject, ownership)
    if gateway:
        routes[LEGACY_OPENCLAW] = gateway
    previous = {
        scope: conversation_adapter_revisions.previous(db, row) for scope, row in routes.items()
    }
    result = {}
    for end in db.execute(
        "SELECT * FROM client_endpoints WHERE user_subject=? AND state='active'", (subject,)
    ):
        eid = end["endpoint_id"]
        row = routes.get(ownership.get(eid))
        if row is None:
            continue
        channel, proof = "web", None
        if end["client_type"] == "telegram":
            channel = "telegram"
            if row["host"] == "openclaw":
                proof = _gateway_telegram(db, subject, row, end)
            else:
                binding = mirror_binding(db, subject, row["instance"], ownership)
                if not binding or str(binding["bot"]) != str(end["account_id"]):
                    continue
                proof = mirror_pair_proof(db, subject, binding, end["external_subject"])
            if not proof:
                continue
        elif eid != row["endpoint_id"]:
            continue
        generations = _generations(row, subject, end, proof, previous[ownership[eid]])
        result[eid] = dict(
            id=eid,
            instanceId=row["instance"],
            hostType=row["host"],
            channel=channel,
            label=row["display_name"] + (" · 网页" if channel == "web" else " · Telegram"),
            generation=generations[0],
            generations=generations,
            key=end["endpoint_key"],
            credential=row["credential"],
            routeRef=proof[1] if channel == "telegram" and row["host"] == "openclaw" else None,
        )
    return result


def _generations(row, subject, end, proof, previous):
    # Vary only the audited directory revision. All other fields, including the
    # current Telegram pairing proof and personal token, must match exactly.
    return tuple(
        digest(
            subject, row["instance"], row["credential"], row["credential_ref"],
            row["endpoint_id"], row["session_key"], revision, end["endpoint_id"],
            end["endpoint_key"], end["conversation_ref"], proof,
        )
        for revision in (row["revision"], *previous)
    )


def cursor(db, subject, surface="web"):
    from .conversation_pages import surface as resolve
    surface = resolve(surface)
    if heads.enabled(db, subject):
        return heads.cursor(db, subject, surface)
    row = db.execute(
        "SELECT * FROM conversation_cursors WHERE subject=? AND surface=?", (subject, surface)
    ).fetchone()
    return dict(row) if row else dict(active=None, revision=0, changed=0, source_message=None)


def telegram_active(store, subject, eid):
    with store._connect() as db:
        return bool(
            heads.enabled(db, subject)
            or heads.pending(db, subject)
            or cursor(db, subject, eid)["active"]
        )


def point(db, subject, surface, target, source_message=None, *, preserve=""):
    from .conversation_pages import surface as resolve
    surface = resolve(surface)
    if heads.enabled(db, subject):
        # Only authenticated selection operations can advance the account head.
        if heads.cursor(db, subject, surface)["active"] != target:
            changed()
        return
    db.execute(
        """INSERT INTO conversation_cursors VALUES(?,?,?,1,?,?)
        ON CONFLICT(subject,surface) DO UPDATE SET active=excluded.active,
        revision=revision+1,changed=excluded.changed,source_message=excluded.source_message""",
        (subject, surface, target, int(time.time()), source_message),
    )
    # Withdraw unfinished turns immediately. Switching back cannot revive an old run.
    stop_turns(db,
        """subject=?
        AND NOT EXISTS(SELECT 1 FROM conversation_bound_turns b WHERE b.turn=conversation_turns.id)
        AND state IN ('queued','running') AND (CASE WHEN channel='web' THEN 'web' ELSE endpoint END)=? AND id!=?""",
        (subject, surface, preserve),
    )


def stop_turns(db, condition, params, *, revoke=False):
    """Keep the terminal timestamp and the stopped state in the same transaction.

    Conditions here are internal SQL predicates. Bind all request data via params.
    A later purge must not overwrite an existing completion time.
    """
    db.execute(f"""UPDATE conversation_turn_contexts SET completed=?
        WHERE completed IS NULL AND turn IN (SELECT id FROM conversation_turns WHERE {condition})""",
        (time.time(), *params))
    db.execute(f"""DELETE FROM conversation_result_versions
                   WHERE turn IN (SELECT id FROM conversation_turns WHERE {condition})""", params)
    db.execute(f"""UPDATE conversation_actions SET sealed=NULL,state='canceled',revision=revision+1,updated=?
                   WHERE turn IN (SELECT id FROM conversation_turns WHERE {condition})
                   AND state IN ('waiting','reserved')""", (time.time(), *params))
    clear = ",answer=NULL" if revoke else ""
    db.execute(f"UPDATE conversation_turns SET state='stopped',prompt=''{clear} WHERE {condition}", params)


def members(db, cid):
    return dict(
        db.execute("SELECT endpoint,generation FROM conversation_members WHERE conversation=?", (cid,))
    )


def _matches(route, generation):
    if not route or not generation:
        return False
    current = route.get("generation")
    if current == generation:
        return True
    proofs = route.get("generations")
    return bool(proofs and proofs[0] == current and generation in proofs[1:])


def turn_generation(db, turn, route):
    """Keep replies and files in the namespace in which this member joined."""
    member = db.execute(
        """SELECT m.generation FROM conversation_turns t JOIN conversation_members m
           ON t.conversation=m.conversation AND t.endpoint=m.endpoint
           WHERE t.id=? AND t.endpoint=?""",
        (turn, route["id"]),
    ).fetchone()
    if not member or not _matches(route, member[0]):
        changed()
    return member[0]


def available(db, cid, routes, *, group=None):
    # Rotated/re-paired members and missing members that contributed turns in
    # the current epoch still fence the conversation. An offline idle backup
    # member with zero turns in the current epoch does not kill remaining active routes.
    if group is None:
        group = members(db, cid)
    if not group:
        return False
    stale = [eid for eid, gen in group.items() if not _matches(routes.get(eid), gen)]
    if not stale:
        return True
    if len(stale) == len(group) or any(eid in routes for eid in stale):
        return False
    row = db.execute("SELECT epoch FROM conversations WHERE id=?", (cid,)).fetchone()
    if not row:
        return False
    placeholders = ",".join("?" for _ in stale)
    return not db.execute(
        f"""SELECT 1 FROM conversation_turns
            WHERE conversation=? AND epoch=? AND endpoint IN ({placeholders}) AND state!='erased'
            LIMIT 1""",
        (cid, row["epoch"], *stale),
    ).fetchone()


def require(db, subject, cid, routes, eid):
    row = db.execute("SELECT * FROM conversations WHERE id=? AND subject=?", (cid, subject)).fetchone()
    group = members(db, cid)
    if row is None or eid not in group or not _matches(routes.get(eid), group[eid]) or not available(db, cid, routes):
        changed()
    return row


def recent(db, cid, epoch, *, limit=20, budget=64000, before=None, ordinary=False,
           ordinary_sources=False, project_scope=None, selected_memory=(), native_route=None, web_status=False):
    # Direct replies and file operations do not consume the recent text window.
    # Filter before LIMIT, otherwise one confirmation disables early summaries.
    autonomy_media = bool(native_route and native_route.get("autonomy"))
    filters = ("""AND d.reply_hash IS NULL
        AND declined_document IS NOT 1
        AND NOT EXISTS (SELECT 1 FROM conversation_media_uses u JOIN conversation_media_refs r ON r.id=u.ref
            WHERE u.turn=t.id AND r.state='revoked')
        AND NOT EXISTS (SELECT 1 FROM conversation_media_refs r WHERE r.turn=t.id AND r.state='revoked')"""
        if ordinary and autonomy_media else
        """AND d.reply_hash IS NULL
        AND declined_document IS NOT 1
        AND NOT EXISTS (SELECT 1 FROM conversation_media_uses u WHERE u.turn=t.id)
        AND NOT EXISTS (SELECT 1 FROM conversation_media_origins o WHERE o.turn=t.id)"""
        if ordinary else "")
    params = [cid, epoch, before if before is not None else 2**63-1]
    if ordinary_sources:
        # An unrelated question must not transitively import every earlier
        # material, preference or summary. A deliberate quote is resolved and
        # checked separately; this filter never removes its dependencies.
        filters += """ AND d.skill IS NULL
            AND NOT EXISTS (SELECT 1 FROM conversation_provenance cp WHERE cp.turn=t.id AND NOT EXISTS (
                SELECT 1 FROM conversation_tool_runs tr WHERE tr.turn=cp.source AND ?))
            AND NOT EXISTS (SELECT 1 FROM conversation_memory_sources ms WHERE ms.turn=t.id
                AND NOT EXISTS (SELECT 1 FROM json_each(?) m WHERE m.key=ms.item AND m.value=ms.revision))
            AND NOT EXISTS (SELECT 1 FROM conversation_summary_reads sr WHERE sr.turn=t.id)
            AND (? OR (NOT EXISTS (SELECT 1 FROM conversation_references cr WHERE cr.turn=t.id)
                       AND NOT EXISTS (SELECT 1 FROM conversation_documents v WHERE v.turn=t.id)))"""
        params.append(bool(native_route))
        params.append(json.dumps({m["id"]: m["revision"] for m in selected_memory}))
        params.append(bool(native_route and native_route.get("autonomy")))
    if project_scope is not None:
        # Missing project keys on older turns do not attest an unbound project.
        filters += """ AND CASE WHEN json_valid(c.options) THEN
            json_type(c.options,'$.project') IS NOT NULL AND json_extract(c.options,'$.project') IS ?
            ELSE 0 END"""
        params.append(project_scope.get("project"))
    states = "t.state='answered'"
    if web_status and db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_host_dispatches'").fetchone():
        states = """(t.state='answered' OR (t.state='stopped' AND t.channel='web'
            AND EXISTS (SELECT 1 FROM agent_host_dispatches h WHERE h.dispatch_id=t.dispatch
                AND h.state IN ('failed_before_accept','acceptance_unknown','result_unknown'))))"""
    selected = []
    for row in db.execute(
        """SELECT t.*,d.skill,d.reply_hash,c.usage,
        CASE WHEN json_valid(c.options) THEN json_extract(c.options,'$.decision.reason')='document_no_draft'
        END AS declined_document FROM conversation_turns t
        LEFT JOIN conversation_decisions d ON d.turn=t.id
        LEFT JOIN conversation_turn_contexts c ON c.turn=t.id
        WHERE t.conversation=? AND t.epoch=? AND """ + states + " AND t.ticket<? " + filters + " ORDER BY ticket DESC LIMIT ?",
        (*params, -1 if ordinary_sources and native_route else limit),
    ):
        if len(selected) == limit:
            break
        if ordinary_sources and native_route:
            from . import conversation_tool_store
            if not conversation_tool_store.can_receive(db, row["id"], native_route):
                continue
        budget -= len(row["prompt"]) + len(row["answer"] or "")
        if budget < 0:
            break
        selected.append(row)
    return reversed(selected)


def view(db, subject, routes, *, service=None, before=None):
    from . import conversation_decisions as decisions
    from . import conversation_task_cancellation as cancellation
    from .conversation_directory import display_title

    cache = {"audience": "web", ("web_routes", subject): routes}
    catalog = None
    unified = heads.enabled(db, subject) or (not routes and heads.waiting(db, subject))
    status = heads.selection(db, subject, routes) if unified else cursor(db, subject)
    if unified:
        status["active"] = status["activeId"]
    context = earlier = None
    items, messages = [], []
    for row in db.execute("""SELECT c.*,d.source,p.choice,
            (SELECT json_group_object(endpoint,generation) FROM conversation_members
             WHERE conversation=c.id) AS member_routes
            FROM conversations c JOIN conversation_directory d ON c.id=d.conversation
            LEFT JOIN conversation_preferences p ON p.conversation=c.id
            WHERE c.subject=? ORDER BY c.created DESC""", (subject,)):
        cid = row["id"]
        group = json.loads(row["member_routes"])
        valid = available(db, cid, routes, group=group)
        if unified and (not valid or not any(routes.get(e, {}).get("channel") == "web" for e in group)):
            continue
        choice = json.loads(row["choice"]) if valid and row["choice"] is not None else None
        labels = {}
        if service and choice and choice.get("skill_id"):
            if catalog is None:
                from .conversation_skills import shared_catalog

                catalog = shared_catalog(service, subject)
            from . import conversation_skill_directory

            labels = conversation_skill_directory.labels(catalog, choice)
        items.append(
            dict(
                id=cid,
                title=display_title(db, service, row, cache) if valid else "成员已失效",
                endpointIds=list(group),
                epoch=row["epoch"],
                available=valid,
                skillChoice={"unavailable": True} if labels.get("skillInvalid") else choice,
                **({"preferenceRevision": digest(choice)} if unified and valid else {}),
                **labels,
            )
        )
        if valid and cid == status["active"]:
            from . import conversation_context, conversation_documents, conversation_document_output, conversation_cards
            visible, manifest = [], []
            window = list(recent(db, cid, row["epoch"], limit=100, budget=250000, before=before, web_status=True))
            # A 128 KiB presentation POST carries the signed and rendered
            # manifests. Allow 160 bytes per entry per copy, page whole turns.
            sizes = dict(db.execute("""SELECT turn,count(*) FROM conversation_actions
                WHERE turn IN (SELECT value FROM json_each(?)) GROUP BY turn""",
                (json.dumps([t["id"] for t in window]),)))
            # A source viewer is a separate authenticated web surface. Never
            # place a URL in the answer, Telegram mirror or model history.
            database_turns = {r[0] for r in db.execute("""SELECT DISTINCT turn FROM conversation_result_versions
                WHERE turn IN (SELECT value FROM json_each(?)) AND slot=0 AND kind='database_execute'
                AND expires>strftime('%s','now')""", (json.dumps([t["id"] for t in window]),))}
            remaining = 384
            for count, turn in enumerate(reversed(window)):
                remaining -= sizes.get(turn["id"], 0)
                if remaining < 0:
                    window = window[-max(count, 1):]
                    break
            earlier_states = "state='answered'"
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_host_dispatches'").fetchone():
                earlier_states = """(state='answered' OR (state='stopped' AND channel='web'
                    AND EXISTS (SELECT 1 FROM agent_host_dispatches h WHERE h.dispatch_id=conversation_turns.dispatch
                        AND h.state IN ('failed_before_accept','acceptance_unknown','result_unknown'))))"""
            if window and db.execute(f"""SELECT 1 FROM conversation_turns WHERE conversation=? AND epoch=?
                                     AND {earlier_states} AND ticket<? LIMIT 1""",
                                     (cid, row["epoch"], window[0]["ticket"])).fetchone():
                earlier = window[0]["ticket"]
            for turn in window:
                if turn["state"] == "stopped":
                    from .conversation_turns import failure_notice
                    if notice := failure_notice(db, turn):
                        messages.append(dict(role="assistant", readOnlyHistory=True, text=notice,
                            instanceId=turn["instance"], hostType=turn["host"], channel="web",
                            seq=2 * turn["ticket"], createdAt=datetime.fromtimestamp(
                                turn["created"], timezone.utc).isoformat()))
                    continue
                if not decisions.permitted(db, service, turn, cache):
                    # Display only the newly authorised projection. It does not
                    # issue a signature for, or acknowledge, the old list.
                    from .conversation_document_evidence import directory
                    from .conversation_pending import history
                    safe = directory(db, service, turn, cache, project=True) or history(service, db, turn)
                    if safe:
                        messages.append(dict(role="assistant", readOnlyHistory=True, text=safe, instanceId=turn["instance"],
                            hostType=turn["host"], channel=turn["channel"], seq=2 * turn["ticket"],
                            createdAt=datetime.fromtimestamp(turn["created"], timezone.utc).isoformat()))
                    continue
                task = decisions.conversation_tasks.describe(db, service, turn, cache)
                choices=None
                origins = None
                if not task and turn["channel"] == "web" and turn["id"] == window[-1]["id"] and not before:
                    from .conversation_inbox import web_origins
                    origins = web_origins(db, service, turn, routes)
                if task and task.get("kind")=="query":
                    from .conversation_pending import row_choices
                    choices=row_choices(db,service,turn)
                cancel = task and cancellation.projection(db, turn, task, status["revision"])
                skill = json.loads(turn["skill"]) if turn["skill"] else None
                skill_use = None
                retry_prompt = None
                if skill and not task and getattr(service, "skill_authoring", None):
                    skill_use = service.skill_authoring.workbench.turn_feedback(db, subject, turn["id"], skill)
                    proof = db.execute("SELECT proof, choice FROM conversation_decisions WHERE turn=?", (turn["id"],)).fetchone()
                    verified = json.loads(proof[0]) if proof and proof[0] else {}
                    if verified.get("log_receipt") and verified.get("start_date"):
                        skill = {**skill, "read": {key: verified.get(key) for key in (
                            "start_date", "end_date_exclusive", "matching", "date_basis", "capability")}}
                        weekly = verified.get("weekly") or {}
                        if weekly.get("mode") == "draft" and weekly.get("visible"):
                            skill["read"]["weeklyDraft"] = True
                        if "empty_read" in verified:
                            from . import conversation_log_evidence

                            # Only the current authenticated view receives
                            # the editable selector, never the load ledger.
                            retry_prompt = conversation_log_evidence.unseal(
                                service, turn, verified, retry=True,
                            )
                        elif verified.get("matching") == 0 and verified.get("owner_anchor"):
                            from . import conversation_log_followups
                            from .conversation_skills import shared_catalog

                            if catalog is None:
                                catalog = shared_catalog(service, subject)
                            retry_prompt = conversation_log_followups.historical_retry(
                                db, turn, verified, skill, catalog, proof["choice"],
                            )
                usage = json.loads(turn["usage"]) if turn["usage"] else None
                document = conversation_documents.describe(db, turn)
                attachments=decisions.media.describe(db,turn)
                from . import conversation_tool_delivery, conversation_web_items
                actions = (conversation_web_items.projection(db, service, turn, status["revision"], manifest)
                           if turn["id"] in sizes else [])
                prepared = {"items": actions} if actions else conversation_tool_delivery.buttons(db, service, turn)
                if service and turn["id"] in database_turns:
                    from .conversation_database_results import original_rows
                    if originals := original_rows(db, service, turn):
                        prepared["databaseOriginals"] = originals
                visible.append((turn, task))
                for idx, (role, column) in enumerate((("user", "prompt"), ("assistant", "answer"))):
                    messages.append(
                        dict(
                            role=role,
                            **(prepared if idx else {}),
                            **({"cancelConfirmation":cancel} if idx and cancel else {}),
                            **({"contextUsage":usage} if usage and idx else {}),
                            **({"sharedFiles":attachments} if attachments and not idx else {}),
                            **({"document":document} if document and idx else {}),
                            **({"canSaveDocument": True} if idx and not task and not document and not turn["reply_hash"]
                               and not decisions.media.restricted(db,turn["id"])
                               and not turn["declined_document"]
                               and not conversation_document_output.blocked(db, turn) else {}),
                            **({"oaRows":choices} if idx and choices else {}),
                            **({"businessOrigins": origins} if idx and origins else {}),
                            **({"task": task} if task else {}),
                            **({"skill": skill} if skill else {}),
                            **({"logRetry": retry_prompt} if idx and retry_prompt else {}),
                            **({"skillUse": skill_use} if skill_use and idx else {}),
                            text=(conversation_cards.public_answer(turn[column], task) if idx else
                                  conversation_cards.public_prompt(turn[column], task)),
                            instanceId=turn["instance"],
                            hostType=turn["host"],
                            channel=turn["channel"],
                            seq=2 * turn["ticket"] - 1 + idx,
                            createdAt=datetime.fromtimestamp(turn["created"], timezone.utc).isoformat(),
                        )
                    )
            context = conversation_context.web_view(db, status, subject, cid, row["epoch"], visible,
                                                    before=before, items=manifest)
    from .conversation_directory import active_entry, capabilities, directory as recent_directory, template
    from .conversation_pages import pending as active_turns, surface
    memory = decisions.memory.settings(db,subject)
    pending = memory["writing"] and db.execute("""SELECT 1 FROM conversation_memory_items
              WHERE subject=? AND state='proposed' AND expires>? LIMIT 1""",(subject,time.time())).fetchone()
    approved = set(heads.approved(db, subject, routes)) if unified else set()
    # Only a verified desktop page with the unified web audience has already
    # authorized all the sidebar titles. Never carry those proofs across reads.
    sidebar = {}
    if unified and surface() != "web" and before is None and capabilities().get("directory"):
        titles = {(i["id"], i["epoch"]): i["title"] for i in items if i["available"]}
        sidebar["recentDirectory"] = recent_directory(db, subject, routes, {}, service, projected=titles)
    return dict(
        **sidebar,
        capabilities={**capabilities(), **({"unified":1} if routes or unified else {})},
        **({"access":status["access"], "epoch":status["epoch"]} if unified else {}),
        **({"activity":status["activity"]} if unified and "activity" in status else {}),
        defaultScope=template(db,subject,routes),
        activeDirectory=active_entry(db, subject, status["active"], routes, items),
        **({"pendingTurns":active_turns(db,subject,status["active"])} if surface()!="web"
           and any(i["id"]==status["active"] and i["available"] for i in items) else {}),
        **({"memoryReading":True} if memory["reading"] else {}),
        **({"memoryPending":True} if pending else {}),
        **({"context": context} if context else {}),
        **({"earlier": earlier} if earlier else {}),
        revision=status["revision"],
        activeId=status["active"],
        conversations=items,
        messages=messages,
        endpoints=[
            dict(
                **(_participant(db, subject, e, status, approved) if unified else _old_participant(db, subject, e)),
                **{k: e[k] for k in ("id", "instanceId", "hostType", "channel", "label")},
            )
            for e in routes.values()
        ],
    )


def approved_tool_route(db, subject, route, *switches, selected=None, model=None):
    """Verify the current personal registration and the exact enabled channel."""
    import os
    from . import conversation_tool_catalog as catalog
    from .endpoint_instances import instance_key

    if (not os.environ.get(catalog.ROUTES) or not route or not route.get("credential")
            or not route.get("hostType") or not route.get("instanceId") or not heads.enabled(db, subject)):
        return None
    host = route["hostType"]
    approved = []
    for instance, version in db.execute(
        """SELECT host_instance_id,host_version FROM agent_host_registrations
        WHERE user_subject=? AND agent_host=? AND token_id=?
        AND accepted_level='L3' AND compatibility_status='approved'""",
        (subject, host, route["credential"]),
    ):
        if instance_key(host, instance) == (host, route["instanceId"]):
            binding = dict(agentHost=host, hostInstanceId=instance, hostVersion=version)
            approved.extend(r for r in catalog.approved(subject, binding) if r["channel"] == route["channel"])
    if selected is not None:
        approved = [item for item in approved if item == selected]
    if model is not None:
        approved = [item for item in approved if item["model"] == model]
    # Pre-open checks (e.g. upload availability) have no selected model.
    # Only advertise a capability shared by every possible binding. Do not
    # reuse this coarse check as execution authority.
    if not approved or any(not item.get(k) for item in approved for k in switches):
        return None
    if len(approved) == 1:
        return approved[0]
    if (selected is None and all(item.get("autonomy") for item in approved)
            and len({(item["instance"], item["version"]) for item in approved}) == 1
            and len({(item["model"], item["protocol"]) for item in approved}) == len(approved)):
        return {k: v for k, v in approved[0].items() if all(r.get(k) == v for r in approved)}


def _participant(db, subject, route, status, approved):
    from .conversation_media import sheet_allowed, webp_allowed

    eid = route["id"]
    cid = status["active"]
    member = bool(cid and eid in members(db, cid))
    return dict(activeId=cid if member else None, approved=eid in approved,
                **({"sharedWebp": True} if member and webp_allowed(db, subject, route) else {}),
                **({"xlsxLookup": True} if member and sheet_allowed(db, subject, route) else {}),
                paused=route["channel"] == "telegram" and heads.paused(db, subject, eid))


def _old_participant(db, subject, route):
    private = route["channel"] == "telegram"
    pointer = cursor(db, subject, route["id"] if private else "web")
    return dict(activeId=pointer["active"], **({"paused": True}
        if private and pointer["revision"] and not pointer["active"] else {}))


def create(db, subject, title, routes, ids, source_message=None, *, activate_private=True):
    if (
        not isinstance(title, str)
        or not 1 <= len(title.strip()) <= 48
        or not public_mirror_text(title)
        or any(ord(c) < 32 for c in title)
    ):
        raise ValueError("请输入 1 到 48 字的公开会话名称。")
    if (
        not isinstance(ids, list)
        or not ids
        or len(ids) > 32
        or not all(isinstance(e, str) and e in routes for e in ids)
        or len(set(ids)) != len(ids)
    ):
        changed()
    active_count = sum(
        1
        for (existing_id,) in db.execute(
            """SELECT c.id FROM conversations c JOIN conversation_directory d ON d.conversation=c.id
               WHERE c.subject=? AND d.archived=0""",
            (subject,),
        )
        if available(db, existing_id, routes)
    )
    if active_count >= 50:
        raise ValueError("活跃会话已达 50 个，请先归档不常用的会话。")
    cid = str(uuid4())
    db.execute(
        "INSERT INTO conversations(id,subject,title,created) VALUES(?,?,?,?)",
        (cid, subject, title.strip(), time.time()),
    )
    for eid in ids:
        db.execute("INSERT INTO conversation_members VALUES(?,?,?)", (cid, eid, routes[eid]["generation"]))
        if activate_private and routes[eid]["channel"] == "telegram":
            point(db, subject, eid, cid, source_message)
    return cid


def workspace(store, account, body=None, *, service=None):
    from . import conversation_pages
    if isinstance(body,dict) and "webPage" in body:
        body=dict(body)
        page=body.pop("webPage")
        if not page:
            changed()
        action=body.get("action")
        protocol=body.pop("headProtocol", None)
        if protocol is not None and (type(protocol) is not int or protocol != 1):
            changed()
        if action in ("page","read") and set(body)-{"action","resume"}:
            changed()
        with store._connect() as db:
            subject = account["user_subject"]
            # A foreground poll must not take the writer lock or rebuild the
            # full history. First-time conversion still takes the normal path.
            if action == "selection" and not heads.pending(db, subject):
                if type(body.get("desktop")) is not int or body["desktop"] != 1:
                    changed()
                db.execute("BEGIN")
                with conversation_pages.activate(db, subject, account.get("session_id"), page, touch=False):
                    return heads.selection(db, subject, endpoints(db, subject))
            if (
                isinstance(page, str)
                and action in ("read", "directory", "history")
                and (action == "read" or body.get("desktop") == 1)
                and not heads.pending(db, subject)
            ):
                db.execute("BEGIN")
                row = db.execute(
                    "SELECT touched FROM conversation_pages WHERE surface=? AND subject=? AND login=?",
                    ("page:" + page, subject, account.get("session_id")),
                ).fetchone()
                if row and row[0] >= time.time() - 3600:
                    with conversation_pages.activate(db, subject, account.get("session_id"), page, touch=False):
                        return _workspace(store, account, None if action == "read" else body, service=service)
                db.rollback()
            db.execute("BEGIN IMMEDIATE")
            if action == "page":
                routes = endpoints(db, subject)
                if protocol == 1:
                    heads.activate(db, subject, routes)
                elif routes or heads.enabled(db, subject) or heads.waiting(db, subject):
                    changed()
            with conversation_pages.activate(db,account["user_subject"],account.get("session_id"),page,
                    register=action=="page"):
                db.commit()
                return _workspace(store,account,None if action in ("read","page") else body,service=service)
    if body is not None and account.get("session_id"):
        # The initial authenticated GET is the capability handshake. Once any
        # controlled route is available, writes require a verified browser page.
        subject = account["user_subject"]
        with store._connect() as db:
            if heads.enabled(db, subject) or heads.waiting(db, subject) or endpoints(db, subject):
                changed()
    return _workspace(store,account,body,service=service)


def _workspace(store,account,body,*,service=None):
    from . import conversation_media, conversation_cards
    if isinstance(body, dict) and body.get("action") == "decideAction" and service:
        from . import conversation_actions
        return conversation_actions.decide(store, service, account["user_subject"], body)
    if isinstance(body, dict) and body.get("action") == "openCard":
        return conversation_cards.open_card(store, service, account, body)
    if isinstance(body,dict) and body.get("action")=="mediaPreview":
        return conversation_media.preview(store,account,body)
    subject = account["user_subject"]
    hosts = store.hosts
    with store._connect() as db:
        is_read_body = body is None or (
            isinstance(body, dict)
            and body.get("desktop") == 1
            and body.get("action") in ("directory", "history", "selection")
        )
        db.execute("BEGIN IMMEDIATE" if not is_read_body or heads.pending(db, subject) else "BEGIN")
        if not db.execute(
            "SELECT 1 FROM workspace_accounts WHERE account_id=? AND user_subject=? AND state='active'",
            (account["account_id"], subject),
        ).fetchone():
            changed()
        routes = endpoints(db, subject)
        if heads.pending(db, subject) and routes:
            heads.activate(db, subject, routes)
        unified = heads.enabled(db, subject)
        if body is not None and account.get("session_id") and routes and not unified:
            changed()
        if isinstance(body, dict) and body.get("action") in ("taskSources", "taskClaim"):
            from . import conversation_task_import
            from .conversation_pages import surface

            if not unified or surface() == "web" or service is None:
                changed()
            selection = heads.selection(db, subject, routes)
            cid, tid = selection["activeId"], body.get("taskId")
            claim = body["action"] == "taskClaim"
            if (not cid or body.get("conversationId") != cid or
                    type(body.get("expectedRevision")) is not int or
                    body["expectedRevision"] != selection["revision"] or
                    type(body.get("epoch")) is not int or body["epoch"] != selection["epoch"] or
                    not isinstance(tid, str) or not tid or
                    set(body) != {"action", "conversationId", "expectedRevision", "epoch", "taskId"} |
                    ({"key"} if claim else set())):
                changed()
            item = next((r for r in conversation_task_import.available(db, service, subject, cid)
                         if r["taskId"] == tid), None)
            if not claim:
                return {"source": item}
            if not item or item["kind"] != "candidate" or item["key"] != body["key"]:
                changed()
            conversation_task_import.claim(db, service, subject, cid, body["key"])
            return {"saved": True}
        if isinstance(body, dict) and "desktop" in body:
            from . import conversation_directory
            if body.get("action") == "selection" and (unified or heads.waiting(db, subject)):
                return heads.selection(db, subject, routes)
            if unified and body.get("action") == "archive":
                from .conversation_pages import surface
                before = heads.prepare(db, subject, surface(), body.get("requestKey"),
                                       body.get("expectedRevision"), body)
                if before is not None:
                    conversation_directory.handle(db, subject, routes, body, service)
                    archived = body.get("value") and any(i["id"] == before[5] for i in body["items"])
                    heads.move(db, before, None if archived else before[5], "archive")
                return dict(saved=True, **heads.selection(db,subject,routes))
            return conversation_directory.handle(db, subject, routes, body, service)
        if isinstance(body, dict) and body.get("action") == "taskFocus":
            from . import conversation_task_focus
            return conversation_task_focus.workspace(db,subject,routes,body,service)
        if isinstance(body, dict) and body.get("action") == "resumeItem" and unified and service:
            from . import conversation_execution
            return conversation_execution.retry_item(db, service, subject, body)
        if isinstance(body, dict) and body.get("action") in ("taskCancel", "cancelItem"):
            from . import conversation_task_cancellation
            return conversation_task_cancellation.decide(db,subject,routes,body,service)
        if isinstance(body, dict) and body.get("action") in ("toolFile", "toolFileAck") and unified and service:
            from . import conversation_tool_delivery
            return conversation_tool_delivery.workspace(db, service, subject, routes, body)
        if isinstance(body,dict) and body.get("action")=="mediaDelete":
            return conversation_media.delete(db,subject,routes,body)
        if isinstance(body,dict) and body.get("action")=="memory":
            from . import conversation_memory
            return conversation_memory.manage(db,subject,routes,body,service=service)
        if isinstance(body, dict) and body.get("action") == "history":
            status = cursor(db, subject)
            before = body.get("before")
            if (type(before) is not int or not 0 < before < 2**63 or not status["active"] or
                status["active"] != body.get("conversationId") or status["revision"] != body.get("expectedRevision")
                or not available(db,status["active"],routes)):
                changed()
            # A ticket is only a page boundary. Scope is always the authenticated cursor.
            return view(db, subject, routes, service=service, before=before)
        if isinstance(body, dict) and body.get("action") == "present":
            from . import conversation_context
            return conversation_context.presented(db, subject, routes, body)
        if body is not None:
            handle_web(db, subject, account["account_id"], hosts, routes, body, service=service)
        return view(db, subject, routes, service=service)


def handle_web(db, subject, account, hosts, routes, body, *, service=None):
    from . import conversation_decisions as decisions

    status = cursor(db, subject)
    before = None
    unified = heads.enabled(db, subject)
    if unified and isinstance(body, dict) and body.get("action") in ("create","select","clear","close","leave"):
        from .conversation_pages import surface
        from .conversation_directory import title
        if body["action"] == "leave":
            changed()
        before = heads.prepare(db, subject, surface(), body.get("requestKey"), body.get("expectedRevision"), body)
        if before is None:
            return
        if body["action"] == "create":
            if set(body) - {"title","expectedRevision","action","requestKey"}:
                changed()
            cid = heads.create(db, subject, routes, title(body["title"]) if "title" in body else None)
            heads.move(db, before, cid, "create")
            return
        cid = body.get("conversationId")
        if not isinstance(cid, str) or type(body.get("epoch")) is not int:
            changed()
        from .conversation_directory import owner
        target = owner(db, subject, routes, dict(id=cid,epoch=body["epoch"]))
        if body["action"] == "select":
            if target["archived"]:
                changed()
            heads.move(db, before, cid, "select")
            return
        body = {k:v for k,v in body.items() if k not in ("epoch","requestKey")}
    if (
        not isinstance(body, dict)
        or type(body.get("expectedRevision")) is not int
        or body["expectedRevision"] != status["revision"]
    ):
        changed()
    action = body.get("action")
    cid = body.get("conversationId")
    fields = {"title", "endpointIds"} if action == "create" else {"conversationId"}
    if action == "preference":
        fields.add("skillChoice")
        if unified and "preferenceRevision" in body:
            fields.add("preferenceRevision")
    if set(body) != fields | {"action", "expectedRevision"}:
        raise ValueError("会话参数不正确。")
    if action in ("create", "select"):
        from .conversation_pages import surface
        modern=surface()!="web"
        if modern and action=="select":
            if not isinstance(cid,str):
                changed()
            eid=next((e for e in members(db,cid) if routes.get(e,{}).get("channel")=="web"),None)
        else:
            eid = hosts.resolve(db, account)["endpoint_id"]
        if action == "create":
            if modern:
                from .conversation_directory import title
                title(body["title"])
            cid = create(db, subject, body["title"], routes, body["endpointIds"],activate_private=not modern)
        if not isinstance(cid, str):
            changed()
        require(db, subject, cid, routes, eid)
        point(db, subject, "web", cid)
        return
    if (
        not isinstance(cid, str)
        or not db.execute("SELECT 1 FROM conversations WHERE subject=? AND id=?", (subject, cid)).fetchone()
    ):
        changed()
    if action == "preference":
        from agentbridge.workspace.skill_choice import normalize_choice, verify_shared_choice

        if status["active"] != cid or not available(db, cid, routes):
            changed()
        if "preferenceRevision" in body and body["preferenceRevision"] != digest(decisions.preference(db, cid)):
            changed()
        choice = normalize_choice(body["skillChoice"])
        if choice:
            if choice.get("skill_id") in decisions.conversation_tasks.PROFILES:
                raise ValueError("办理和填报助手仅支持本轮选择。")
            verify_shared_choice(service, subject, choice)
        decisions.set_preference(db, subject, cid, choice)
        return
    if action == "leave":
        if cid != status["active"]:
            changed()
        point(db, subject, "web", None)
        return
    if action not in ("clear", "close") or (action == "clear" and cid != status["active"]):
        changed()
    from . import conversation_directory
    conversation_directory.reset(db, cid)
    db.execute("""UPDATE conversation_mirrors SET paused=1,label='' WHERE turn IN
        (SELECT id FROM conversation_turns WHERE conversation=?)""",(cid,))
    from . import conversation_actions
    conversation_actions.erase(db, cid)
    decisions.erase(db, cid)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='skill_auto_capture'").fetchone():
        db.execute("""DELETE FROM skill_auto_capture WHERE owner_subject=? AND dispatch_id IN
                   (SELECT dispatch FROM conversation_turns WHERE subject=? AND conversation=?)""",
                   (subject, subject, cid))
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='skill_jobs'").fetchone():
        db.execute("""UPDATE skill_jobs SET state='canceled', claim_token=NULL, updated_at=?
                   WHERE owner_subject=? AND state IN ('queued','running')
                   AND json_extract(payload_json,'$.conversation.source')='unified'
                   AND json_extract(payload_json,'$.conversation.conversation_id')=?""",
                   (datetime.now(timezone.utc).isoformat(), subject, cid))
    # A cleared turn remains a dedupe tombstone. Never recreate its contents from an old receipt.
    db.execute(
        """UPDATE conversation_turns SET prompt='',answer=NULL,state='erased',snapshot=NULL
                  WHERE conversation=?""",
        (cid,),
    )
    db.execute("UPDATE conversations SET epoch=epoch+1 WHERE id=?", (cid,))
    if action == "close":
        db.execute("DELETE FROM conversation_preferences WHERE conversation=?", (cid,))
        db.execute("DELETE FROM conversation_mirror_settings WHERE conversation=?", (cid,))
        db.execute("DELETE FROM conversation_members WHERE conversation=?", (cid,))
        db.execute("DELETE FROM conversations WHERE id=?", (cid,))
    if unified:
        heads.move(db, before, None if action=="close" and status["active"]==cid else status["active"], action)
        db.execute("DELETE FROM conversation_choices WHERE conversation=?", (cid,))
        return
    for pointer in db.execute(
        "SELECT surface FROM conversation_cursors WHERE subject=? AND active=?", (subject, cid)
    ).fetchall():
        point(db, subject, pointer["surface"], None if action == "close" else cid)
    db.execute("DELETE FROM conversation_choices WHERE conversation=?", (cid,))
