"""Exercise authenticated item clicks through the real workspace projection and receipt."""
from uuid import uuid4

from agentbridge.core import conversations


def _workspace(service, subject, body=None):
    with service.workspace._connect() as db:
        account = db.execute("""SELECT account_id,user_subject FROM workspace_accounts
            WHERE user_subject=? AND state='active'""", (subject,)).fetchone()
    return conversations.workspace(service.workspace, dict(account), body, service=service)


def present(service, subject, *, ticket=None):
    page = _workspace(service, subject)
    context = page["context"]
    message = next(m for m in reversed(page["messages"]) if m.get("items")
                   and (ticket is None or m["seq"] == ticket * 2))
    render = dict(page=uuid4().hex, sequence=1, visible=[pair[0] for pair in context["seen"]],
                  items=context["items"])
    ack = _workspace(service, subject, dict(action="present", expectedRevision=page["revision"],
                                            context=context, render=render))
    return [(item, dict(conversationId=page["activeId"], expectedRevision=page["revision"],
                        ticket=message["seq"] // 2, context=ack["rendered"], actionId=item["actionId"],
                        position=item["position"], revision=item["revision"], proof=item["proof"]))
            for item in message["items"]]


def post(service, subject, body, *, action="decideAction", **fields):
    return _workspace(service, subject, dict(body, action=action, **fields))


def summarize(service, subject, start, endpoint, message="继续按原题处理。"):
    from unittest.mock import patch
    from tests import test_conversation_proposals as base
    (item, shown), = present(service, subject)
    assert item["canSummarize"]
    ctx = dict(shown["context"], reply=shown["ticket"], confirmedItem=[item["actionId"], item["revision"]])
    with patch.object(base, "_signed_web_view", return_value=ctx):
        return start(endpoint, message, turn_limits={"noFetch": True, "noSend": True})
