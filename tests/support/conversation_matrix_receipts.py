"""Verify a complete synthetic channel acknowledgement, independently of finish/deliver."""
from uuid import uuid4

from agentbridge.core import conversation_context, conversations
from agentbridge.core.store_transactions import store_transaction
from tests.support.native_tool_scenarios import OWNER
from tests.test_native_six_endpoints import _hash


def acknowledge(service, endpoint, op, reply, answer, next_message, *, owner=OWNER):
    turn = reply["turnId"]
    if endpoint.endswith("-telegram"):
        proof = dict(answerHash=_hash(answer), presentationVersion=3)
        approved = op("deliver", **proof)
        assert approved["allowed"] and approved["partCount"] > 0
        rendered = "\n\n".join([answer, *approved["tails"]])
        assert approved["displayHash"] == _hash(rendered)
        ids = [next_message() for _ in range(approved["partCount"])]
        assert op("present", **proof, displayHash=approved["displayHash"], partCount=len(ids),
                  messageIds=ids, complete=True)["allowed"]
        surface = endpoint
    else:
        assert op("deliver", answerHash=_hash(answer))["allowed"]
        with store_transaction(service.workspace) as db:
            routes = conversations.endpoints(db, owner)
            page = conversations.view(db, owner, routes, service=service)
            context = page["context"]
            render = dict(page=uuid4().hex, sequence=1, visible=[ticket for ticket, _ in context["seen"]],
                          items=context.get("items", []))
            ack = conversation_context.presented(db, owner, routes, dict(
                context=context, expectedRevision=page["revision"], render=render))
            assert ack["recorded"] and ack["rendered"]["seen"] == context["seen"]
        surface, ids = "web", [0]
    with service.workspace._connect() as db:
        rows = db.execute("""SELECT p.message_id FROM conversation_presentations p
            JOIN conversation_turn_contexts c ON c.turn=p.turn AND c.version=p.version
            JOIN conversation_turns t ON t.id=p.turn
            WHERE p.turn=? AND p.surface=? AND t.subject=? AND t.endpoint=? AND t.answer=?
            ORDER BY p.message_id""", (turn, surface, owner, endpoint, answer)).fetchall()
        assert [r[0] for r in rows] == ids


def audit(service, record_property, *, turns, cards=0):
    """Record only counts. Verify the current version on each originating surface."""
    with service.workspace._connect() as db:
        rows = db.execute("""SELECT t.channel,t.state,EXISTS(
            SELECT 1 FROM conversation_presentations p JOIN conversation_turn_contexts c
              ON c.turn=p.turn AND c.version=p.version
            WHERE p.turn=t.id AND p.surface=CASE t.channel WHEN 'web' THEN 'web' ELSE t.endpoint END)
            FROM conversation_turns t""").fetchall()
        total = db.execute("""SELECT count(*) FROM conversation_item_receipts r
            JOIN conversation_actions a ON a.action_id=r.action_id AND a.revision=r.revision
            JOIN conversation_turns t ON t.id=r.turn
            WHERE r.kind='card' AND r.state='presented'
              AND r.endpoint=CASE t.channel WHEN 'web' THEN 'web' ELSE t.endpoint END""").fetchone()[0]
        metrics = dict(turns=len(rows), web=sum(1 for channel, _, ok in rows if channel == "web" and ok),
                       telegram=sum(1 for channel, _, ok in rows if channel == "telegram" and ok),
                       cards=total, toolGroups=db.execute("SELECT count(*) FROM conversation_tool_steps").fetchone()[0],
                       toolCalls=db.execute("SELECT count(*) FROM conversation_tool_calls").fetchone()[0])
    record_property("receipts", metrics)
    assert len(rows) == turns and all(state == "answered" and ok for _, state, ok in rows)
    assert total == cards
