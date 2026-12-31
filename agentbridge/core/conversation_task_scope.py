"""Keep centrally coordinated tasks out of host-private recovery channels."""


def _available(db):
    # TaskHubStore also runs standalone, before the Workspace schema exists.
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_business_tasks'"
    ).fetchone()


def private_tasks(db, alias):
    """Filter before LIMIT. A cleared conversation retains task ownership."""
    if alias not in {"agent_tasks", "task", "t"}:
        raise ValueError("Unknown task alias")
    if not _available(db):
        return ""
    return f" AND NOT EXISTS (SELECT 1 FROM conversation_business_tasks c WHERE c.task_id={alias}.task_id) "


def managed(db, subject, task_id):
    return bool(
        _available(db)
        and db.execute(
            "SELECT 1 FROM conversation_business_tasks WHERE subject=? AND task_id=?", (subject, task_id)
        ).fetchone()
    )


def requires_presentation(db, subject, kind, resource):
    """Unified managed tasks must never be opened or decided via unpresented legacy URLs."""
    if not _available(db):
        return False
    from . import conversation_heads

    if not conversation_heads.enabled(db, subject):
        return False
    return bool(
        db.execute(
            """SELECT 1 FROM interactions i
            JOIN task_interactions l ON l.interaction_id=i.interaction_id AND i.user_subject=l.user_subject
            JOIN conversation_business_tasks b ON b.task_id=l.task_id AND b.subject=i.user_subject
            WHERE i.user_subject=? AND i.interaction_type=? AND i.resource_id=?""",
            (subject, kind, resource),
        ).fetchone()
    )


def renew_input(db, subject, endpoint, action, iid):
    """A verified workbench click may renew one input, never an authorization or private link."""
    import secrets
    from .conversation_task_import import _identity
    from . import conversations as conv

    if iid != action["interaction_id"]:
        conv.changed()
    source = db.execute("""SELECT resource_id FROM interactions WHERE interaction_id=? AND user_subject=?
        AND interaction_type='business_input' AND system_id='oa' AND EXISTS (SELECT 1 FROM field_submissions f
            WHERE f.submission_id=resource_id AND f.user_subject=? AND f.state='pending')""", (iid, subject, subject)).fetchone()
    if not source:
        conv.changed()
    stamp = conv.digest(_identity(db, subject, action["task_id"], "oa"), endpoint, iid)
    path = "$.oaReview." + action["action_id"]
    if not db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,?,?)
        WHERE turn=? AND json_extract(options,?) IS NOT ?""", (path, stamp, action["turn"], path, stamp)).rowcount:
        return
    # An existing web URL and its editing session must not acquire the fresh authority.
    old = db.execute("""SELECT presentation_id,card_url FROM field_submission_presentations
        WHERE submission_id=? AND user_subject=? AND endpoint_id=? AND state='active'""",
        (source[0], subject, endpoint)).fetchone()
    if old:
        fresh = secrets.token_urlsafe(32)
        db.execute("UPDATE field_submission_card_sessions SET state='expired' WHERE presentation_id=? AND state='pending'",
                   (old[0],))
        db.execute("""UPDATE field_submission_presentations SET presentation_id=?,card_url=?,opened_at=NULL
            WHERE presentation_id=?""", (fresh, old[1].rsplit("/", 1)[0] + "/" + fresh, old[0]))


def _review_stamp(db, task):
    return db.execute("""SELECT json_extract(c.options,'$.oaReview.' || a.action_id) FROM conversation_actions a
        JOIN conversation_turn_contexts c ON c.turn=a.turn
        WHERE a.task_id=? AND a.interaction_id=? AND a.kind='card'
        AND json_extract(c.options,'$.oaReview.' || a.action_id) IS NOT NULL""",
        (task["task_id"], task["interaction_id"])).fetchone()


def review_binding(db, subject, task_id, interaction_id):
    """Include the web review stamp in this input's preview and immutable decision."""
    if not managed(db, subject, task_id):
        return {}
    stamp = _review_stamp(db, dict(task_id=task_id, interaction_id=interaction_id))
    return {"oaReview": stamp[0]} if stamp else {}


def renewed_decision(db, subject, task_id, interaction_id, *, endpoint=None):
    """Only the new decision for this exact renewed input, endpoint and identity."""
    from .conversation_task_import import _identity
    from .conversations import digest

    decision = db.execute("""SELECT d.endpoint_id, json_extract(d.binding_json,'$.oaReview'),
            json_extract(d.binding_json,'$.sourceInteractionId')
        FROM business_draft_decisions d
        JOIN write_authorizations w ON w.authorization_id=d.authorization_id AND w.user_subject=d.user_subject
            AND w.system_id='oa' AND w.decided_endpoint_id=d.endpoint_id AND w.plan_hash=d.plan_hash
        JOIN interactions i ON i.interaction_id=d.interaction_id AND i.user_subject=d.user_subject
            AND i.interaction_type='execution_authorization' AND i.resource_id=w.authorization_id
            AND i.operation_id=d.prepare_operation_id AND i.operation_id=w.prepare_operation_id
        JOIN interactions src ON src.interaction_id=json_extract(d.binding_json,'$.sourceInteractionId')
            AND src.user_subject=d.user_subject AND src.system_id='oa' AND src.interaction_type='business_input'
            AND src.resource_id=d.source_submission_id
        WHERE d.user_subject=? AND d.task_id=? AND d.interaction_id=?""",
        (subject, task_id, interaction_id)).fetchone()
    if not decision or not decision[1] or (endpoint is not None and decision[0] != endpoint):
        return False
    return decision[1] == digest(_identity(db, subject, task_id, "oa"), decision[0], decision[2])


def presentation_allowed(db, subject, endpoint, kind, resource, *, read_result=False):
    """Recheck membership on use, including a link delivered before a revoke."""
    if not _available(db):
        return True
    # Workspace details keep the owner's original web presentation even after a
    # conversation is cleared. Only the additional private-chat route is conditional.
    from . import conversation_heads
    if not conversation_heads.enabled(db, subject) and db.execute("""SELECT 1 FROM client_endpoints WHERE endpoint_id=? AND user_subject=?
        AND client_type IN ('web','webchat') AND state='active'""", (endpoint, subject)).fetchone():
        return True
    task = db.execute("""SELECT b.task_id,b.conversation,c.epoch,i.interaction_id,i.system_id,
        b.kind,b.content_hash,b.endpoint FROM interactions i
        JOIN task_interactions l ON l.interaction_id=i.interaction_id AND i.user_subject=l.user_subject
        JOIN conversation_business_tasks b ON b.task_id=l.task_id AND b.subject=i.user_subject
        LEFT JOIN conversations c ON c.id=b.conversation AND c.epoch=b.epoch AND c.subject=b.subject
        WHERE i.user_subject=? AND i.interaction_type=? AND i.resource_id=?""",
        (subject, kind, resource)).fetchone()
    if not task:
        return True
    from . import conversations as conv
    from .conversation_controls import enabled

    cid = task["conversation"]
    routes = conv.endpoints(db, subject)
    if (not task["epoch"] or not enabled("presentation-use") or not enabled("task-actions")
            or endpoint not in conv.members(db, cid) or not conv.available(db, cid, routes)):
        return False
    if conversation_heads.enabled(db, subject):
        if task["endpoint"] not in conv.members(db, cid) or not db.execute(
                "SELECT 1 FROM conversation_directory WHERE conversation=? AND archived=0", (cid,)).fetchone():
            return False
        stamp = _review_stamp(db, task) if kind == "business_input" and task["system_id"] == "oa" else None
        if task["kind"] == "controlled" or stamp:
            from .conversation_task_import import _identity
            try:
                current = _identity(db, subject, task["task_id"], task["system_id"])
                if stamp:
                    if (routes[endpoint]["channel"] != "web"
                            or stamp[0] != conv.digest(current, endpoint, task["interaction_id"])):
                        return False
                elif current != task["content_hash"]:
                    if not (kind == "execution_authorization" and task["system_id"] == "oa"
                            and renewed_decision(db, subject, task["task_id"], task["interaction_id"],
                                                 endpoint=endpoint)):
                        return False
            except PermissionError:
                return False
    if routes[endpoint]["channel"] == "telegram":
        from .conversation_notifications import live_chat
        iid = task["interaction_id"]
        if kind == "execution_authorization" and conversation_heads.enabled(db, subject):
            # A combined decision receipt is read-only for every endpoint
            # which had a view of the exact input interaction.
            from .conversation_task_views import decision_source
            iid = decision_source(db, subject, task["task_id"], None, iid)
        return live_chat(db, subject, task["task_id"], endpoint, interaction=iid, read_result=read_result)
    return routes[endpoint]["channel"] == "web"
