"""A Web task mirrored into a requesting private chat has one terminal sender."""

import json

import pytest

from agentbridge.core import conversation_heads as heads, conversation_mirrors as mirrors
from agentbridge.core import conversation_notifications as notifications, conversation_turns as turns
from agentbridge.core import conversations as conv, telegram_notification_delivery as delivery
from agentbridge.core.endpoint_instances import endpoint_instances
from tests.test_conversation_task_choices import codes
from tests.test_conversation_cards import OWNER, QUERY, approve, chats, execution, lab, paired, shared_oa


@pytest.fixture
def modern(lab, paired, monkeypatch):
    host_call = turns.host_call
    def receive(store, subject, token, host, action, data, **kwargs):
        return host_call(store, subject, token, host, action, {**data,"headProtocol":1}, **kwargs)
    monkeypatch.setattr(turns,"host_call",receive)
    with lab.service.tasks._connect() as db:
        heads.activate(db, OWNER, conv.endpoints(db, OWNER))
    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("synthetic-single", profile="business_settlement")
    return paired


@pytest.mark.parametrize("old", [None, "pending", "unknown", "sending", "sent"])
def test_same_terminal_has_only_one_sender(lab, shared_oa, chats, modern, old):
    claim, handle, endpoint = modern
    shared_oa(QUERY)
    _, tid = shared_oa("办理第1项待办")
    assert tid
    (card,) = claim()
    eid = handle(card,"issue")["interaction"]["presentation"]["endpointId"]
    assert handle(card,"begin")["allowed"]
    assert chats("选 " + codes(chats("选择事项"))[0]).task == tid
    assert chats("继续办理").task == tid
    with lab.service.tasks._connect() as db:
        assert db.execute("SELECT 1 FROM conversation_task_views WHERE task_id=? AND endpoint=?", (tid,eid)).fetchone()
    approve(lab,tid,eid)
    execution.cycle(lab.service)
    assert len(lab.oa.writes) == 1
    with lab.service.tasks._connect() as db:
        turn = db.execute("SELECT turn FROM conversation_mirror_tasks WHERE task=?", (tid,)).fetchone()[0]
        event = db.execute("""SELECT * FROM task_events WHERE task_id=?
            AND event_type IN ('task.completed','task.operation.succeeded') ORDER BY rowid DESC LIMIT 1""",(tid,)).fetchone()
        assert event
        payload = json.loads(event["payload_json"])
        status = "SELECT * FROM telegram_notification_deliveries WHERE task_id=? AND endpoint_id=? AND kind='public_status'"
        if old:
            consumer = db.execute("SELECT * FROM telegram_notification_consumers WHERE endpoint_id=?", (eid,)).fetchone()
            assert delivery.enqueue(db,subject=OWNER,source=consumer["source"],endpoint=eid,
                event=dict(taskId=tid,eventId=event["event_id"],eventType=event["event_type"],payload=payload),
                ownership=endpoint_instances(db,OWNER),created_at=event["created_at"])
            db.execute("""UPDATE telegram_notification_deliveries SET state=?
                WHERE task_id=? AND endpoint_id=? AND kind='public_status'""",(old,tid,eid))
            assert not notifications.allowed(db,lab.service,db.execute(status,(tid,eid)).fetchone())
        for _ in range(2):
            notifications.publish(db,tid,event["event_id"],event["event_type"],payload,event["created_at"])
            mirrors.changes(db,OWNER,endpoint)
        assert len(db.execute(status,(tid,eid)).fetchall()) == int(bool(old))
        updates = db.execute("""SELECT count(DISTINCT entry_id) FROM workspace_text_deliveries
            WHERE question_id=? AND kind='update'""", (turn,)).fetchone()[0]
        assert updates == int(old in (None,"pending"))
    assert not claim()


def test_pause_during_terminal_lease_survives_resume(lab, chats, modern):
    claim, handle, _ = modern
    chats(QUERY)
    tid = chats("办理第1项待办").task
    (card,) = claim()
    eid = handle(card,"issue")["interaction"]["presentation"]["endpointId"]
    assert handle(card,"begin")["allowed"]
    approve(lab,tid,eid)
    execution.cycle(lab.service)
    (status,) = claim()
    assert handle(status,"issue")["publicText"]
    with lab.service.tasks._connect() as db:
        heads.pause(db, OWNER, eid, True)
        heads.pause(db, OWNER, eid, False)
    assert not handle(status,"begin")["allowed"]
    assert not claim()


def test_resumed_task_after_pause_still_delivers_terminal_status_to_active_viewer(lab, shared_oa, chats, modern):
    claim, handle, endpoint = modern
    shared_oa(QUERY)
    _, tid = shared_oa("办理第1项待办")
    assert tid
    (card,) = claim()
    eid = handle(card, "issue")["interaction"]["presentation"]["endpointId"]
    assert handle(card, "begin")["allowed"]
    # Pause then resume: mirror row stays paused=1, so mirror won't emit historic updates.
    with lab.service.tasks._connect() as db:
        heads.pause(db, OWNER, eid, True)
        heads.pause(db, OWNER, eid, False)
    # User explicitly continues the task in Telegram after resume and approves.
    assert chats("选 " + codes(chats("选择事项"))[0]).task == tid
    assert chats("继续办理").task == tid
    approve(lab, tid, eid)
    execution.cycle(lab.service)
    assert len(lab.oa.writes) == 1
    with lab.service.tasks._connect() as db:
        assert not mirrors.owns_terminal(db, OWNER, tid, eid)
        rows = db.execute(
            """SELECT * FROM telegram_notification_deliveries
               WHERE task_id=? AND endpoint_id=? AND kind='public_status' AND state!='revoked'""",
            (tid, eid),
        ).fetchall()
        assert len(rows) == 1
