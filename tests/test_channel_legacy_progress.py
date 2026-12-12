"""A slow compatible attachment must leave text permits and known receipts moving."""

import hashlib
import json
import threading
import time
from uuid import uuid4

import pytest

from agentbridge.workspace.gateway import GatewayRequestError
from tests.test_workspace_query_delivery import setup, deadline, drain, PAIR
from nanobot_agentbridge.channel_steps import ChannelSteps
from nanobot_agentbridge.pi_workspace_images import poll_steps, recovery_steps
from nanobot_agentbridge.telegram_files import file_steps


def progress(check, advance):
    end = time.monotonic() + 3
    while not check():
        assert time.monotonic() < end
        advance()
        time.sleep(.001)


@pytest.mark.parametrize("kind", ["image", "artifact"])
def test_slow_media_read_leaves_text_progress_and_known_ack_never_resends(setup, kind):
    pilot, terminal, gateway, binding = setup
    pilot.instance = "synthetic-instance"
    binding.update(endpoint_key="telegram:8001:501", session_key="synthetic-session", credential_ref="tg-" + PAIR)
    digest = hashlib.sha256(json.dumps([pilot.instance, pilot.bot_id, 501, binding],
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    pilot._binding = lambda _: (binding, digest)
    pilot.control_executor = terminal.workspace_queries.executor
    steps = ChannelSteps(pilot)
    owner, entered, release = threading.get_ident(), threading.Event(), threading.Event()
    delivery, artifact = str(uuid4()), str(uuid4())
    sent, acknowledgements = [], []
    state = {"claimed": False, "fail_ack": True}
    original_request = gateway._request
    gateway.result = {"available": True, "publicText": "独立文字", "leaseExpiresAt": deadline()}

    def network(route, body, **kwargs):
        assert threading.get_ident() != owner
        if route == "telegram-workspace-result-view":
            return original_request(route, body, **kwargs)
        if (route == "telegram-workspace-media" and body["action"] == "read"
                or route == "telegram-artifact-file" and body["withBody"]):
            entered.set()
            assert release.wait(4)
        if route == "telegram-workspace-media":
            action = body["action"]
            if action == "claim":
                if state["claimed"]:
                    return {"available": False}
                state["claimed"] = True
                return {"available": True, "deliveryId": delivery, "attempt": 1, "ordinal": 0}
            if action == "read":
                return {"available": True, "contentType": "image/png", "byteSize": 3,
                    "sha256": hashlib.sha256(b"abc").hexdigest(), "contentBase64": "YWJj"}
            if action == "begin":
                return {"available": True}
        elif route == "telegram-artifact-file":
            return {"allowed": True, "artifactId": artifact, "file": {"filename": "synthetic.pdf",
                "contentType": "application/pdf", "size": 3, "contentBase64": "YWJj"}}
        else:
            assert route == "telegram-notification-receipt"
        acknowledgements.append(dict(body))
        if state["fail_ack"]:
            raise GatewayRequestError("GATEWAY_TIMEOUT", "synthetic lost receipt")
        return {"recorded": True}

    def document(*args):
        assert threading.get_ident() == owner
        sent.append(args)
        return {"message_id": 99, "from": {"id": pilot.bot_id}, "chat": {"id": 501, "type": "private"},
                "document": {"file_id": "synthetic", "file_size": 3}}

    gateway._request, pilot.api.send_document = network, document
    event = {"artifactId": artifact, "deliveryId": delivery, "attempt": 1}
    job = poll_steps(pilot, 501, binding, digest) if kind == "image" else file_steps(pilot, 501, binding, digest, event)
    try:
        steps.submit((kind, delivery), job)
        progress(entered.is_set, steps.drain)
        text_id = str(uuid4())
        terminal.workspace_queries.claim(501, binding, digest, {"kind": "workspace_text_v2", "deliveryId": text_id,
            "attempt": 1, "pairingRef": PAIR, "sourceEntryId": str(uuid4()), "partIndex": 1, "partCount": 1})
        drain(terminal)
        assert len(pilot.sent) == 1 and pilot.sent[0]["text"] == "独立文字" and not sent
        release.set()
        progress(lambda: not steps.pending, steps.drain)
        assert len(sent) == len(acknowledgements) == 1
        state["fail_ack"] = False
        pilot._binding = lambda _: pytest.fail("Known receipt recovery must never verify a new send")
        if kind == "image":
            with pilot.db:
                pilot.db.execute("UPDATE pi_workspace_image_receipts SET next_ack=0")
            recovery = recovery_steps(pilot)
        else:
            recovery = file_steps(pilot, 501, binding, digest, event)
        steps.submit((kind, delivery), recovery)
        progress(lambda: not steps.pending, steps.drain)
        assert len(sent) == 1 and len(acknowledgements) == 2
        assert acknowledgements[-1]["binding"] == binding
        if kind == "image":
            assert pilot.db.execute("SELECT receipt,acknowledged FROM pi_workspace_image_receipts").fetchone()[:] == (99, 1)
        else:
            assert acknowledgements[-1]["artifactOutcome"] == "attachment_sent"
    finally:
        release.set()
        steps.close()


@pytest.mark.parametrize("setup", ["pi"], indirect=True)
def test_blocked_pi_image_claim_leaves_result_card_and_receipt_moving(setup):
    pilot, terminal, gateway, binding = setup
    pilot.control_executor = terminal.workspace_queries.executor
    steps = ChannelSteps(pilot)
    entered, release = threading.Event(), threading.Event()
    original_request = gateway._request
    probes = []

    def network(route, body, **kwargs):
        if route != "telegram-workspace-media":
            return original_request(route, body, **kwargs)
        assert body["action"] == "claim"
        probes.append(body["binding"]["endpoint_id"])
        if len(probes) == 1:
            entered.set()
            assert release.wait(5)
            raise GatewayRequestError("GATEWAY_TIMEOUT", "Synthetic image claim timeout")
        return {"available": False}

    gateway._request = network
    try:
        assert steps.submit(("images", 501), poll_steps(pilot, 501, binding, "digest"))
        assert entered.wait(1)
        assert not steps.submit(("images", 501), poll_steps(pilot, 501, binding, "digest"))
        other = {**binding, "endpoint_id": str(uuid4())}
        assert steps.submit(("images", 502), poll_steps(pilot, 502, other, "other"))
        terminal.workspace_queries.claim(501, binding, "digest", gateway.event)
        drain(terminal)
        assert [item["action"] for item in gateway.actions] == ["issue", "begin", "ack"]
        assert len(pilot.sent) == 1 and pilot.sent[0]["reply_markup"]["inline_keyboard"]
        assert gateway.actions[-1]["outcome"] == "sent" and gateway.actions[-1]["receipt"] == 7
        assert not steps.pending[("images", 501)][2].done()
        assert not steps.pending[("images", 502)][2].running()
        assert probes == [binding["endpoint_id"]]
        release.set()
        progress(lambda: not steps.pending, steps.drain)
        assert probes == [binding["endpoint_id"], other["endpoint_id"]]
        assert len(pilot.sent) == 1
    finally:
        release.set()
        steps.close()
