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


def presentation_allowed(db, subject, endpoint, kind, resource):
    """Recheck membership on use, including a link delivered before a revoke."""
    if not _available(db):
        return True
    # Workspace details keep the owner's original web presentation even after a
    # conversation is cleared. Only the additional private-chat route is conditional.
    if db.execute("""SELECT 1 FROM client_endpoints WHERE endpoint_id=? AND user_subject=?
        AND client_type IN ('web','webchat') AND state='active'""", (endpoint, subject)).fetchone():
        return True
    task = db.execute("""SELECT b.task_id,b.conversation,c.epoch FROM interactions i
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
    if routes[endpoint]["channel"] == "telegram":
        from .conversation_notifications import live_chat
        return live_chat(db, subject, task["task_id"], endpoint)
    return routes[endpoint]["channel"] == "web"
