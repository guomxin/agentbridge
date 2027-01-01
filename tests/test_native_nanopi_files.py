"""Synthetic Bot API and authenticated host session for both Python Telegram pilots."""

import asyncio
import base64
from contextlib import asynccontextmanager
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from agentbridge.workspace.gateway import GatewayRequestError
from agentbridge.workspace.nanobot_gateway import NanoBotGatewayClient, PiGatewayClient
from tests.support.channel_idle import close
from tests.support.nanobot_telegram_loopback import TelegramPilot
from nanobot_agentbridge import telegram_reception as reception
from nanobot_agentbridge.telegram import TelegramUnavailable


def _file(index):
    name, mime = [("示例扫描件.pdf", "application/pdf"), ("导出.csv", "text/csv; charset=utf-8")][index]
    body = b"private-fixture-body-" + str(index).encode()
    return dict(id=str(index) * 32, filename=name, contentType=mime,
                contentBase64=base64.b64encode(body).decode(), sha256=sha256(body).hexdigest())


@pytest.fixture(params=("nanobot", "pi"))
def channel(request, tmp_path, monkeypatch):
    host = request.param
    bot = 8001
    answer = "收到文字收据后核验附件。" * 420
    digest = sha256(answer.encode()).hexdigest()
    record = {"endpoint_key": "telegram:8001:7"}
    state = SimpleNamespace(binding=(record, "bound"), actions=[], messages=[], uploads=[], claims=0,
                            files=[_file(0), _file(1)], outcome="ok", count=2, acks=[], tails=None,
                            wire=[], answer=answer)

    async def scope(*args):
        return {"conversationVersion": 1, "generationScoped": False}

    async def invoke(name, payload, **options):
        assert name == "agentbridge_host_conversation"
        action, data = payload["action"], payload["data"]
        state.actions.append(action)
        base = dict(endpointKey=record["endpoint_key"], requestKey="tg:8001:7:1", runId="run1", answerHash=digest)
        assert base.items() <= data.items()
        if action == "deliver":
            assert data["presentationVersion"] == 3 and "partCount" not in data
            result = dict(allowed=True, presentationVersion=2, partCount=2)
            if state.tails:
                digest_input = "\n\n".join([answer, *state.tails])
                shown = sha256(digest_input.encode()).hexdigest()
                result.update(presentationVersion=3, displayHash=shown, tails=state.tails)
                if state.outcome == "hash":
                    result.update(displayHash=digest)
                if state.outcome == "count":
                    result.update(partCount=1)
            if state.count is not None:
                result["fileCount"] = state.count
            if state.outcome == f"rebind_at_part_{len(state.messages) + 1}":
                state.binding = ({"endpoint_key": "telegram:8001:8"}, "new-pair")
        elif action == "present":
            if state.tails:
                assert data["displayHash"] == sha256("\n\n".join([answer, *state.tails]).encode()).hexdigest()
                assert data["presentationVersion"] == 3 and data["partCount"] == 2
            assert data["complete"] is (len(state.messages) == 2)
            assert data["messageIds"] == state.messages
            if state.outcome == "presentation_lost" and data["complete"]:
                raise TelegramUnavailable()
            result = dict(allowed=state.outcome != "presentation_denied" and data["complete"])
        elif action == "fileClaim":
            assert data == base and len(state.messages) == 2
            file = state.files[state.claims]
            state.claims += 1
            if state.outcome == "changed":
                state.binding = (None, None)
            result = dict(allowed=state.outcome != "denied", file={**file, "secret": "ignored"})
        else:
            assert action == "fileAck"
            index = len(state.acks)
            file = state.files[index]
            assert data == dict(base, fileId=file["id"], sha256=file["sha256"], messageId=30 + index)
            state.acks.append(data)
            if state.outcome == "ack_lost":
                raise GatewayRequestError("GATEWAY_CONNECTION_CLOSED", "Lost")
            result = dict(allowed=state.outcome != "ack_denied")
        return SimpleNamespace(isError=False, structuredContent=result)

    @asynccontextmanager
    async def session(*args, **kwargs):
        yield SimpleNamespace(call_tool=invoke), {}, "L3"

    monkeypatch.setattr(reception, "scope", scope)
    monkeypatch.setattr("nanobot_agentbridge.session_pool.open_host_session", session)

    def gateway_call(action, body, **options):
        assert action == "telegram-received-source" and body["binding"] == record and body["messageId"] == 1
        status = asyncio.run(reception.receive(gateway, record, body))
        if body["conversation"]["kind"] == "fileClaim":
            assert ("file" in status) == status["allowed"]
            assert "secret" not in str(status)
        return status

    def send(method, **kwargs):
        assert method == "sendMessage"
        assert kwargs["chat_id"] == 7
        assert kwargs["reply_parameters"] == {"message_id": 1, "allow_sending_without_reply": False}
        if state.outcome == "text_lost" and state.messages:
            raise TelegramUnavailable()
        state.wire.append(kwargs["text"])
        state.messages.append(10 + len(state.messages))
        return {"message_id": state.messages[-1], "chat": {"id": 7, "type": "private"},
                "from": {"id": bot}, "reply_to_message": {"message_id": 1}}

    def upload(chat, filename, mime, body):
        assert chat == 7
        index = len(state.uploads)
        state.uploads.append((filename, mime, body))
        if state.outcome == "send_lost":
            raise TelegramUnavailable()
        if state.outcome == "binding_after_send":
            state.binding = (None, None)
        receipt = {"missing": None, "duplicate_text": 11, "duplicate_file": 30}.get(state.outcome, 30 + index)
        return {"message_id": receipt, "chat": {"id": 8 if state.outcome == "wrong_chat" else chat,
                                               "type": "private"},
                "from": {"id": bot}, "document": {"file_id": "opaque", "file_size": len(body)}}

    gateway = SimpleNamespace(host_type=host, worker_payload=lambda *args: {}, _request=gateway_call)
    pilot = TelegramPilot(tmp_path / "channel.db", bot_id=bot, instance=host, gateway=gateway, bindings={},
                          api=SimpleNamespace(call=send, send_document=upload), sender_subject=lambda _: "owner")
    try:
        monkeypatch.setattr(pilot, "_binding", lambda _: state.binding)
        with pilot.db:
            pilot.db.execute("INSERT INTO messages VALUES(?,7,1,'owner','bound','working','run1',NULL)", (bot,))
            pilot.db.execute("INSERT INTO telegram_conversation_messages VALUES(?,7,1)", (bot,))
        state.send = lambda: pilot._send_public_reply_parts(7, 1, answer, "bound")
        state.saved = lambda: list(pilot.db.execute("SELECT state,receipt FROM telegram_shared_files ORDER BY rowid"))
        yield state
        stored = "\n".join(pilot.db.iterdump())
        for file in state.files:
            assert file["filename"] not in stored and file["contentBase64"] not in stored
        assert "private-fixture-body" not in stored
    finally:
        close(pilot)


@pytest.mark.parametrize("count", [1, 2, 20])
def test_claim_and_ack_after_all_parts_only_once(channel, count):
    channel.count = count
    channel.files = [dict(_file(i % 2), id=f"{i:032x}") for i in range(count)]
    channel.send()
    channel.send()
    assert channel.actions == ["deliver", "present"] * 2 + ["fileClaim", "fileAck"] * count
    assert channel.uploads == [(f["filename"], f["contentType"], base64.b64decode(f["contentBase64"]))
                               for f in channel.files]
    assert [tuple(row) for row in channel.saved()] == [("attachment_sent", 30 + i) for i in range(count)]


@pytest.mark.parametrize("outcome,claims,uploads,acks", [
    ("text_lost", 0, 0, 0), ("presentation_denied", 0, 0, 0), ("denied", 1, 0, 0),
    ("changed", 1, 0, 0), ("binding_after_send", 1, 1, 0), ("send_lost", 1, 1, 0),
    ("missing", 1, 1, 0), ("wrong_chat", 1, 1, 0), ("duplicate_text", 1, 1, 0),
    ("duplicate_file", 2, 2, 1), ("ack_lost", 1, 1, 1), ("ack_denied", 1, 1, 1),
])
def test_incomplete_or_ambiguous_delivery_stops_batch(channel, outcome, claims, uploads, acks):
    channel.outcome = outcome
    channel.send()
    if outcome != "text_lost":
        channel.send()
    assert (channel.claims, len(channel.uploads), len(channel.acks)) == (claims, uploads, acks)
    if outcome in ("missing", "wrong_chat", "send_lost", "duplicate_text", "duplicate_file"):
        assert tuple(channel.saved()[-1]) == ("delivery_unknown", None)


@pytest.mark.parametrize("count", [None, False, True, "1", 0, -1, 10000])
def test_no_claim_without_valid_count(channel, count):
    channel.count = count
    channel.send()
    assert channel.actions == ["deliver", "present"] * 2


@pytest.mark.parametrize("change", [
    dict(filename="../scan.pdf"), dict(filename="scan\r.pdf"), dict(contentBase64="bogus!"),
    dict(contentType="image/png"), dict(sha256="b" * 64), dict(id=""),
])
def test_invalid_file_never_reaches_telegram(channel, change):
    channel.files[0].update(change)
    channel.send()
    assert channel.claims == 1 and not channel.uploads and not channel.acks


def test_repeated_file_id_never_reaches_telegram_twice(channel):
    channel.files[1] = channel.files[0]
    channel.send()
    assert channel.claims == 2 and len(channel.uploads) == len(channel.acks) == 1


@pytest.mark.parametrize("host", ["nanobot", "pi"])
def test_only_claim_can_receive_large_files_and_never_retries(host, tmp_path, monkeypatch):
    from agentbridge.workspace import nanobot_gateway
    from unittest.mock import MagicMock
    spec = dict(url="http://127.0.0.1:8888", instance_id="host", token_file=tmp_path / "unused")
    gateway = (PiGatewayClient(**spec, adapter_version="fixture") if host == "pi" else NanoBotGatewayClient(**spec))
    monkeypatch.setattr(nanobot_gateway, "_private_text", lambda _: "x" * 32)
    connection = MagicMock()
    monkeypatch.setattr(nanobot_gateway.http.client, "HTTPConnection", lambda *args, **kw: connection)
    body = json.dumps(dict(instance="host", hostType=host, adapterVersion="fixture",
                           file={"contentBase64": "a" * (2 * 1024 * 1024)})).encode()
    response = connection.getresponse.return_value
    response.status = 200
    response.read.side_effect = lambda size: body[:size]

    def run(kind):
        return gateway._request("telegram-received-source", {"conversation": {"kind": kind}})

    for action in ("deliver", "fileAck"):
        with pytest.raises(GatewayRequestError):
            run(action)
    assert run("fileClaim")["file"]
    connection.getresponse.side_effect = TimeoutError
    with pytest.raises(GatewayRequestError):
        run("fileClaim")
    assert connection.request.call_count == 4


@pytest.mark.parametrize("fault", ["ok", "hash", "count", "text_lost", "presentation_denied"])
def test_display_confirmation_and_file_are_independent(channel, fault):
    channel.tails = ["第1项：请回到工作台确认。", "第2项：需要登录。"]
    channel.outcome = fault
    channel.send()
    if fault in ("hash", "count"):
        assert not channel.messages
    elif fault == "text_lost":
        assert channel.messages == [10]
    else:
        assert "".join(channel.wire) == "\n\n".join([channel.answer, *channel.tails])
    assert len(channel.acks) == (2 if fault == "ok" else 0)
    before = list(channel.actions)
    channel.send()
    assert channel.actions == before


def test_lost_final_presentation_resumes_only_the_exact_receipt(channel):
    channel.tails = ["第1项：请回到工作台确认。"]
    channel.outcome = "presentation_lost"
    channel.send()
    assert channel.messages == [10, 11] and not channel.acks
    channel.outcome = "ok"
    channel.send()
    assert channel.messages == [10, 11] and len(channel.acks) == 2
    assert channel.actions == ["deliver", "present"] * 3 + ["fileClaim", "fileAck"] * 2


@pytest.mark.parametrize("part", [1, 2])
def test_changed_pairing_during_delivery_stops_before_sending_fragment(channel, part):
    channel.tails = ["第 1 项需要本人确认。"]
    channel.outcome = f"rebind_at_part_{part}"
    channel.send()
    channel.send()
    assert channel.messages == [10][:part - 1]
    assert channel.actions == ["deliver", "present"] * (part - 1) + ["deliver"]
    assert not channel.claims and not channel.uploads
