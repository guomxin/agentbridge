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
