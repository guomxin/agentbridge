import pytest
from uuid import uuid4
from agentbridge.core import conversations as conv, conversation_turns as turns
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.test_conversation_openclaw import gateway


def test_an_open_page_can_upgrade_after_first_host_registration(gateway, monkeypatch):
    service, account, _, _ = gateway
    store = service.workspace
    login = store.create_session(account["account_id"])
    account = {**account, "session_id": login["session_id"]}
    page = uuid4().hex

    def request(action, **fields):
        return conv.workspace(store, account, dict(webPage=page, action=action, **fields), service=service)

    with monkeypatch.context() as before_registration:
        before_registration.setattr(conv, "endpoints", lambda db, subject: {})
        before_registration.setattr(conv.heads, "waiting", lambda db, subject: False)
        assert not request("page")["capabilities"].get("unified")
    advertised = request("read")
    assert advertised["capabilities"]["unified"] and "access" not in advertised
    with pytest.raises(WorkspaceConflictError):
        request("directory", desktop=1)
    upgraded = request("page", headProtocol=1)
    assert upgraded["access"] == "active"
    assert upgraded["recentDirectory"] == request("directory", desktop=1)
    assert request("read")["revision"] == upgraded["revision"]


def test_pages_bind_accepted_turns_to_session(gateway):
    service, account, _, initial = gateway
    store = service.workspace
    session = store.create_session(account["account_id"])
    account = {**account, "session_id": session["session_id"]}
    subject = account["user_subject"]

    def read(page, action="read", **body):
        return conv.workspace(store, account, dict(webPage=page, action=action, **body), service=service)

    def ask(page, view, key):
        return store.accept_chat_request(
            account_id=account["account_id"],
            user_subject=subject,
            message="test",
            idempotency_key=key,
            attachments=[],
            tasks=service.tasks,
            attachment_store=service.timeline_attachments,
            media_base_url=service.trusted_card_base_url,
            login_id=session["session_id"],
            instance_id="openclaw-default",
            conversation=dict(
                id=view["activeId"], epoch=view["epoch"], context=view["context"],
                revision=view["revision"], webPage=page
            ),
        )

    a, b = uuid4().hex, uuid4().hex
    with pytest.raises(WorkspaceConflictError):
        read(a, "page")
    va, vb = read(a, "page", headProtocol=1), read(b, "page", headProtocol=1)
    assert va["recentDirectory"] == read(a, "directory", desktop=1)
    assert vb["recentDirectory"] == read(b, "directory", desktop=1)
    assert va["activeId"] == vb["activeId"] == initial["activeId"]
    assert va["revision"] == vb["revision"] > initial["revision"]
    with pytest.raises(WorkspaceConflictError):
        read(a, "present", expectedRevision=va["revision"], context=vb["context"])
    first, reused = ask(a, va, a)
    assert not reused and len(read(b)["pendingTurns"]) == 1
    vb = read(b, "create", expectedRevision=vb["revision"], requestKey="click-1", title="B")
    assert read(a)["activeId"] == vb["activeId"] != va["activeId"]
    assert not next(e for e in vb["endpoints"] if e["channel"] == "telegram")["activeId"]
    with pytest.raises(WorkspaceConflictError):
        ask(a, va, "unaccepted")
    retry, reused = ask(a, va, a)
    assert reused and retry["dispatch_id"] == first["dispatch_id"]
    ask(b, vb, b)
    with pytest.raises(WorkspaceConflictError):
        read(a, "select", conversationId=va["activeId"], epoch=va["epoch"],
             expectedRevision=va["revision"], requestKey="stale")
    with pytest.raises(WorkspaceConflictError):
        conv.workspace(
            store, account,
            dict(action="leave", conversationId=va["activeId"], expectedRevision=initial["revision"]),
        )
    with store._connect() as db:
        routes = conv.endpoints(db, subject)
        rows = list(db.execute("SELECT * FROM conversation_turns ORDER BY ticket"))
        assert len(rows) == 2 and all(r["state"] == "queued" and turns._current(db, r, routes) for r in rows)
    read(b, "clear", conversationId=vb["activeId"], expectedRevision=vb["revision"],
         epoch=vb["epoch"], requestKey="clear-1")
    with store._connect() as db:
        assert turns._current(db, rows[0], routes)
        assert not turns._current(db, rows[1], routes)
    store.revoke_session(session["session_token"])
    with store._connect() as db:
        assert not turns._current(db, rows[0], routes)
    with pytest.raises(WorkspaceConflictError):
        read(a)
