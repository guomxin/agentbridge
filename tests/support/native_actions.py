"""Confirm only via a signed owner decision on the actual rendered page."""
from tests.support.native_tool_scenarios import OWNER
from tests.support.web_items import present, post


def decide(client, *, answer="请核对提议。", decision="confirm"):
    client.finish(answer)
    items = present(client.service, OWNER)
    item, body = next((a, b) for a, b in items if a["kind"] == "confirm" and a["state"] == "waiting")
    return post(client.service, OWNER, body, decision=decision)


def confirm(client, call, *, answer="请核对提议。"):
    proposal, = client.call(call)
    assert proposal["status"] == "confirmation_required" and not proposal["executed"]
    return decide(client, answer=answer)["result"]
