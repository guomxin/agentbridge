import pytest
from uuid import uuid4
from agentbridge.core import conversations as conv, conversation_turns as turns
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.test_conversation_openclaw import gateway


def test_pages_bind_accepted_turns_to_session(gateway):
    service, account, _, initial = gateway
    store = service.workspace
    session = store.create_session(account["account_id"])
    account = {**account, "session_id": session["session_id"]}
    subject = account["user_subject"]

    def read(page, action="read", **body):
        return conv.workspace(store, account, dict(webPage=page, action=action, **body), service=service)

    a, b = uuid4().hex, uuid4().hex
    va, vb = read(a, "page"), read(b, "page")
    assert va["activeId"] == vb["activeId"] and va["revision"] != vb["revision"]
    with pytest.raises(WorkspaceConflictError):
        read(a, "present", expectedRevision=va["revision"], context=vb["context"])
    vb = read(
        b,
        "create",
        expectedRevision=vb["revision"],
        endpointIds=[e["id"] for e in vb["endpoints"]],
        title="B",
    )
    assert read(a)["activeId"] != vb["activeId"]
    assert next(e for e in vb["endpoints"] if e["channel"] == "telegram")["activeId"] == va["activeId"]
    for page, view in ((a, va), (b, vb)):
        store.accept_chat_request(
            account_id=account["account_id"],
            user_subject=subject,
            message="test",
            idempotency_key=page,
            attachments=[],
            tasks=service.tasks,
            attachment_store=service.timeline_attachments,
            media_base_url=service.trusted_card_base_url,
            login_id=session["session_id"],
            instance_id="openclaw-default",
            conversation=dict(
                id=view["activeId"], context=view["context"], revision=view["revision"], webPage=page
            ),
        )
        assert len(read(page)["pendingTurns"]) == 1
    read(a, "select", conversationId=vb["activeId"], expectedRevision=va["revision"])
    conv.workspace(
        store,
        account,
        dict(action="leave", conversationId=va["activeId"], expectedRevision=initial["revision"]),
    )
    with store._connect() as db:
        routes = conv.endpoints(db, subject)
        rows = list(db.execute("SELECT * FROM conversation_turns"))
        assert len(rows) == 2 and all(r["state"] == "queued" and turns._current(db, r, routes) for r in rows)
    read(b, "clear", conversationId=vb["activeId"], expectedRevision=vb["revision"])
    with store._connect() as db:
        assert turns._current(db, rows[0], routes)
        assert not turns._current(db, rows[1], routes)
    store.revoke_session(session["session_token"])
    with store._connect() as db:
        assert not turns._current(db, rows[0], routes)
    with pytest.raises(WorkspaceConflictError):
        read(a)
