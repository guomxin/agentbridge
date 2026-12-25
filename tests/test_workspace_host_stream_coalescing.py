"""Keep durable host results ordered while folding redundant public snapshots."""
from unittest.mock import Mock

import pytest

from agentbridge.workspace.gateway import GatewayRequestError
from agentbridge.workspace.nanobot_gateway import NanoBotGatewayClient, PiGatewayClient


BINDING = {"user_subject": "synthetic-owner", "endpoint_id": "synthetic-endpoint",
           "endpoint_key": "workspace:synthetic", "session_key": "synthetic-session",
           "credential_ref": "synthetic-credential"}


def event(sequence, kind, text=""):
    return {"sequence": sequence, "kind": kind, "text": text}


@pytest.fixture(params=["nanobot", "pi"])
def stream_client(request, tmp_path, monkeypatch):
    from agentbridge.workspace import nanobot_gateway

    arguments = {"url": "http://127.0.0.1:1", "token_file": tmp_path / "unused-token",
                 "instance_id": "synthetic-instance"}
    client = (PiGatewayClient(**arguments, adapter_version="synthetic-version")
              if request.param == "pi" else NanoBotGatewayClient(**arguments))
    sleep = Mock()
    monkeypatch.setattr(nanobot_gateway.time, "sleep", sleep)

    def connect(pages, *, accepted="accepted", answer="authoritative final"):
        calls = []
        remaining = iter(pages)

        def respond(action, payload, **_kwargs):
            calls.append((action, payload))
            if action == "accept":
                return {"runId": "original-run", "state": accepted}
            if action == "lookup":
                return {"runId": "original-run", "state": "completed", "answer": answer}
            assert action == "events"
            expected_cursor, page = next(remaining)
            assert payload["after"] == expected_cursor
            assert payload["runId"] == "original-run"
            if isinstance(page, Exception):
                raise page
            return {"answer": answer, **page}

        monkeypatch.setattr(client, "_request", respond)
        stream = client.send_dispatch({"idempotency_key": "original-key"}, BINDING, "synthetic prompt", [], None)
        return stream, calls

    return client, connect, sleep


@pytest.mark.parametrize("count", [321, 366])
def test_backlog_preserves_first_text_and_sparse_cursor_without_full_page_sleep(stream_client, count):
    _, connect, sleep = stream_client
    raw = [event(7 + i * 3, "delta", f"片{i}🙂") for i in range(count)]
    text = "".join(row["text"] for row in raw)
    stream, calls = connect([
        (0, {"events": raw[:200]}),
        (raw[199]["sequence"], {"events": [*raw[200:], event(raw[-1]["sequence"] + 8, "completed")]}),
    ], answer=text + "。最终核对")
    assert next(stream) == {"type": "accepted", "runId": "original-run", "status": "accepted"}
    # The first text is yielded before the rest of even this page is consumed.
    assert next(stream)["text"] == raw[0]["text"]
    assert [action for action, _ in calls] == ["accept", "events"]
    rest = list(stream)
    assert [row["state"] for row in rest] == ["delta", "delta", "final"]
    assert rest[0]["text"] == "".join(row["text"] for row in raw[:200])
    assert rest[1]["text"] == text
    assert rest[2]["text"] == text + "。最终核对"
    assert [action for action, _ in calls].count("accept") == 1
    sleep.assert_not_called()


def test_control_events_flush_text_in_order_and_never_expose_tool_arguments(stream_client):
    client, connect, _ = stream_client
    stream, _ = connect([(0, {"events": [
        event(2, "delta", "甲"), event(4, "delta", "乙"),
        event(9, "tool_started", "private arguments must remain hidden"),
        event(13, "tool_finished", "private result must remain hidden"),
        event(18, "delta", "丙"), event(31, "delta", "丁"), event(40, "completed"),
    ]})], answer="甲乙丙丁")
    rows = list(stream)
    public = [(row.get("kind") or row["type"], row.get("phase") or row.get("state"), row.get("text")) for row in rows]
    expected = [("accepted", None, None), ("chat", "delta", "甲"), ("chat", "delta", "甲乙")]
    if client.host_type == "pi":
        expected += [("tool", "start", None), ("tool", "result", None)]
    expected += [("chat", "delta", "甲乙丙丁"), ("chat", "final", "甲乙丙丁")]
    assert public == expected
    assert all("private" not in str(row) for row in rows)


def test_page_tail_and_empty_pages_preserve_progress_before_card_changes(stream_client):
    _, connect, sleep = stream_client
    stream, calls = connect([
        (0, {"hasPrivateCard": True, "cardRevision": 1,
             "events": [event(2, "delta", "甲"), event(7, "delta", "乙")]}),
        (7, {"hasPrivateCard": True, "cardRevision": 2, "events": []}),
        (7, {"hasPrivateCard": False, "events": [event(12, "delta", "丙"), event(90, "completed")]}),
    ], answer="甲乙丙")
    rows = list(stream)
    assert [(row.get("status"), row.get("cardRevision"), row.get("text")) for row in rows if row["type"] == "progress"] == [
        ("waiting_private", 1, "请在本人工作台打开可信卡。"),
        ("waiting_private", 2, "请在本人工作台打开可信卡。"), ("closed", 2, None),
    ]
    assert [row["text"] for row in rows if row.get("state") == "delta"] == ["甲", "甲乙", "甲乙丙"]
    assert [body["after"] for action, body in calls if action == "events"] == [0, 7, 7]
    assert [call.args for call in sleep.call_args_list] == [(0.25,), (0.25,)]


def test_terminal_arriving_after_full_page_and_empty_poll_keeps_original_cursor(stream_client):
    _, connect, sleep = stream_client
    raw = [event(5 + i * 2, "delta", "甲") for i in range(200)]
    cursor = raw[-1]["sequence"]
    stream, calls = connect([
        (0, {"events": raw}), (cursor, {"events": []}),
        (cursor, {"events": [event(cursor + 9, "completed")]}),
    ], answer="甲" * 200)
    rows = list(stream)
    assert [row["text"] for row in rows if row.get("state") == "delta"] == ["甲", "甲" * 200]
    assert rows[-1]["state"] == "final" and rows[-1]["text"] == "甲" * 200
    assert [body["after"] for action, body in calls if action == "events"] == [0, cursor, cursor]
    sleep.assert_called_once_with(0.25)


def test_empty_fragments_do_not_delay_first_nonempty_text(stream_client):
    _, connect, _ = stream_client
    stream, _ = connect([(0, {"events": [
        event(1, "delta"), event(3, "delta"), event(8, "delta", "首段"),
        event(10, "delta", "余文"), event(20, "completed"),
    ]})], answer="首段余文")
    assert next(stream)["type"] == "accepted"
    assert next(stream)["text"] == "首段"
    assert [row["text"] for row in stream] == ["首段余文", "首段余文"]


@pytest.mark.parametrize("ending", ["stopped", "unknown", "disconnect"])
def test_partial_text_never_becomes_success_or_restarts_an_accepted_run(stream_client, ending):
    client, connect, _ = stream_client
    if ending == "disconnect":
        pages = [(0, {"events": [event(3, "delta", "甲"), event(8, "delta", "乙")]}),
                 (8, GatewayRequestError("GATEWAY_CONNECTION_CLOSED", "synthetic disconnection"))]
    else:
        pages = [(0, {"events": [event(3, "delta", "甲"), event(8, "delta", "乙"), event(13, ending)]})]
    stream, calls = connect(pages)
    rows = []
    if ending == "stopped":
        rows = list(stream)
        assert rows[-1]["state"] == "aborted"
        if client.host_type == "pi":
            assert rows[-1]["safeToRetry"] is False
    else:
        with pytest.raises(GatewayRequestError) as raised:
            rows.extend(stream)
        assert raised.value.code == "GATEWAY_CONNECTION_CLOSED"
    assert [row["text"] for row in rows if row.get("state") == "delta"] == ["甲", "甲乙"]
    assert not any(row.get("state") == "final" for row in rows)
    assert [action for action, _ in calls].count("accept") == 1


def test_finished_original_uses_authoritative_lookup_without_replaying_old_deltas(stream_client):
    _, connect, sleep = stream_client
    stream, calls = connect([], accepted="completed", answer="原运行权威终答")
    rows = list(stream)
    assert [action for action, _ in calls] == ["accept", "lookup"]
    assert rows[-1] == {"type": "chat", "state": "final", "runId": "original-run", "text": "原运行权威终答"}
    sleep.assert_not_called()


def test_long_poll_events_pass_wait_ms_and_skip_fixed_poll_sleep(stream_client):
    _, connect, sleep = stream_client
    stream, calls = connect([
        (0, {"longPoll": True, "events": [event(2, "delta", "首段")]}),
        (2, {"longPoll": True, "events": [event(5, "delta", "续段")]}),
        (5, {"longPoll": True, "events": [event(9, "completed")]}),
    ], answer="首段续段")
    rows = list(stream)
    assert [row["text"] for row in rows if row.get("state") == "delta"] == ["首段", "首段续段"]
    assert rows[-1] == {"type": "chat", "state": "final", "runId": "original-run", "text": "首段续段"}
    event_calls = [body for action, body in calls if action == "events"]
    assert len(event_calls) == 3
    assert all(body.get("waitMs") == 200 for body in event_calls)
    sleep.assert_not_called()
