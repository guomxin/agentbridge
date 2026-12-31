"""Confirm only via a signed owner decision on the actual rendered page."""
from tests.support.native_tool_scenarios import OWNER
from tests.support.web_items import present, post


def legacy_oa_offers(monkeypatch):
    """Seed pre-D3 pending items for compatibility tests only. Keep the real decision checks."""
    from agentbridge.core import conversation_actions as actions, conversation_tool_oa as oa
    other = actions._risk

    def prior_risk(key, args, state):
        if key in oa._MAY_MARK_READ:
            return "查询所列范围，可能标为已读"
        return other(key, args, state)

    monkeypatch.setattr(actions, "_risk", prior_risk)


def decide(client, *, answer="请核对提议。", decision="confirm"):
    client.finish(answer)
    items = present(client.service, OWNER)
    item, body = next((a, b) for a, b in items if a["kind"] == "confirm" and a["state"] == "waiting")
    return post(client.service, OWNER, body, decision=decision)


def confirm(client, call, *, answer="请核对提议。"):
    proposal, = client.call(call)
    assert proposal["status"] == "confirmation_required" and not proposal["executed"]
    return decide(client, answer=answer)["result"]
