"""Verify ordinary chat across the isolated Workspace and Telegram transports."""

import json
import sqlite3
import time
from contextlib import ExitStack
from uuid import uuid4

import httpx

from agentbridge.core.tasks import TaskHubStore
from tests.support.conversation_matrix import UnifiedPage, change, view, web_request
from tests.support.nanobot_b4_files import login


def wait_for(check, description):
    deadline = time.monotonic() + 50
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.4)
    raise AssertionError(f"Timed out waiting for {description}")


def run(home):
    public = json.loads((home / "public.json").read_text())
    ports = json.loads((home / "b4host/telegram/fixture-ports.json").read_text())
    web_text = ("合成网页问答", "合成网页答复")
    telegram_text = ("合成电报问答", "合成电报答复")

    def timeline(client, instance="nanobot-office"):
        response = client.get("/api/timeline", params={"entry_type": "chat_message", "view_instance": instance})
        response.raise_for_status()
        return [(item["role"], item["text"]) for item in response.json()["items"]]

    with ExitStack() as resources:
        web = resources.enter_context(login(public["signin"]["a"], "pilota"))
        other_web = resources.enter_context(login(public["signin"]["b"], "pilotb"))

        def bot(who, host):
            url = f"http://{host}:{ports[who]}"
            client = resources.enter_context(httpx.Client(base_url=url, headers={"Origin": url}, trust_env=False, timeout=45))
            client.get("/").raise_for_status()
            return client

        private, other_private = bot("501", "127.0.0.1"), bot("502", "localhost")
        before = private.get("/state").json()
        assert not before["rows"], "Fresh binding must receive a mirror before its first Telegram run"
        # Register the verified adapter without opening a model run.
        private.post("/action", json={"command": "threads"}).raise_for_status()
        wait_for(lambda: private.get("/state").json()["rows"][-1]["state"] == "delivered", "adapter registration")
        web = UnifiedPage(web)
        initial = view(web)
        ids = {e["hostType"] + "-" + e["channel"]: e["id"] for e in initial["endpoints"]}
        assert set(ids) == {"nanobot-web", "nanobot-telegram"} and len(initial["endpoints"]) == 2
        web.post("/api/conversations", json=dict(
            desktop=1, action="template", endpointIds=list(ids.values()), mode="all")).raise_for_status()
        fresh = change(web, view(web), "create", title="合成消息验证", endpointIds=list(ids.values()))
        response = web.post("/api/chat/send-stream", json=web_request(web_text[0], fresh))
        response.raise_for_status()
        assert web_text[1] in response.text
        wait_for(lambda: len(private.get("/state").json()["mirrors"]) >= 2, "two private Telegram mirror receipts")
        mirrors = private.get("/state").json()["mirrors"]
        assert len(mirrors) == 2 and all(text in mirror for text, mirror in zip(web_text, mirrors, strict=True))
        assert other_private.get("/state").json()["mirrors"] == []

        private.post("/action", json={"command": "chat"}).raise_for_status()
        expected = [("user", telegram_text[0]), ("assistant", telegram_text[1])]
        def telegram_entries():
            current = view(web)
            assert current["activeId"] == fresh["activeId"]
            return [(m["role"], m["text"]) for m in current["messages"] if m["channel"] == "telegram"]
        wait_for(lambda: telegram_entries() == expected, "two Telegram roles on the Workspace timeline")
        wait_for(lambda: private.get("/state").json()["rows"][-1]["state"] == "delivered", "TG reply")
        private.post("/action", json={"command": "replay"}).raise_for_status()
        private.post("/action", json={"command": "restart"}).raise_for_status()
        state = private.get("/state").json()
        assert len(state["rows"]) == 2 and not state["rows"][0]["run"] and state["rows"][1]["run"]
        assert all(row["state"] == "delivered" and row["sendCalls"] == 1 for row in state["rows"])
        assert not state["notifications"]
        assert not view(UnifiedPage(other_web))["messages"]
        assert state["mirrors"] == mirrors
        assert state["hostRuns"] == before["hostRuns"] + 2
        assert telegram_entries() == expected
        for visible in (timeline(other_web), timeline(web, "openclaw-default")):
            assert all(text not in web_text + telegram_text for _, text in visible)

        private.post("/action", json={"command": "long-chat"}).raise_for_status()
        long_answer = "合成长文开始" + "甲🟢" * 3200 + "合成长文结束"
        wait_for(lambda: telegram_entries().count(("assistant", long_answer)) == 1
                 and private.get("/state").json()["rows"][-1]["state"] == "delivered", "one complete multipart reply")
        long_receipt = private.get("/state").json()["rows"][-1]
        assert long_receipt["sendCalls"] == 3 and long_receipt["state"] == "delivered"
        assert not other_private.get("/state").json()["mirrors"]

        legacy = "校验原宿主普通通道"
        assert web.post("/api/chat/send-stream", json=web_request(legacy)).status_code == 409
        database = home / "mcp/central/agentbridge.db"
        with sqlite3.connect(database) as db:
            assert not db.execute("SELECT 1 FROM user_timeline WHERE text=?", (legacy,)).fetchone()
            # Exercise historical timeline routing independently of new unified turns.
            owner, source = db.execute("""SELECT a.user_subject,a.endpoint_id FROM workspace_accounts a
                JOIN client_endpoints e ON e.endpoint_id=a.endpoint_id AND a.user_subject=e.user_subject
                WHERE a.username='pilota' AND e.agent_host='openclaw' AND e.client_type='web'""").fetchone()
            TaskHubStore(database, maintain_on_startup=False).append_timeline_message(
                user_subject=owner, source_endpoint_id=source, message_key="fixture:" + uuid4().hex,
                role="user", text=legacy)
            destinations = db.execute("""SELECT e.agent_host,e.client_type,o.state,u.role,o.attempt_count
                FROM notification_outbox o JOIN user_timeline u ON o.event_id=u.entry_id
                JOIN client_endpoints e ON e.endpoint_id=o.endpoint_id
                WHERE o.payload_type='timeline_message' AND u.text IN (?,?,?,?) ORDER BY u.sequence""",
                (*web_text, *telegram_text)).fetchall()
            # The upgraded pairing has one sender: the old mirror must never
            # send, and each new ordered text delivery needs its platform receipt.
            assert destinations == [], destinations
            deliveries = db.execute("""SELECT e.agent_host,e.client_type,d.state,d.kind,d.attempt,d.receipt
                FROM workspace_text_deliveries d JOIN workspace_query_destinations p USING(question_id)
                JOIN conversation_turns u ON u.id=d.question_id
                JOIN client_endpoints e ON e.endpoint_id=p.endpoint_id
                WHERE u.prompt IN (?,?) ORDER BY d.rowid""", (web_text[0], telegram_text[0])).fetchall()
            assert [row[:5] for row in deliveries] == [
                ("nanobot", "telegram", "sent", role, 1) for role in ("user", "assistant")], deliveries
            assert all(type(row[5]) is int and row[5] > 0 for row in deliveries), deliveries
            assert len({row[5] for row in deliveries}) == 2
            original = db.execute("""SELECT e.agent_host,e.external_subject FROM notification_outbox o
                JOIN user_timeline u ON o.event_id=u.entry_id JOIN client_endpoints e ON e.endpoint_id=o.endpoint_id
                WHERE o.payload_type='timeline_message' AND u.text=?""", (legacy,)).fetchall()
            assert original == [("openclaw", "501")], original
        return {"webToTelegramRoles": 2, "telegramToWebRoles": 2, "ordinaryHostRuns": 2, "longReplyParts": 3,
                "crossAccountOrOpenClaw": 0, "duplicateSends": 0, "durableTextReceipts": 2, "legacyMirrorSends": 0}
