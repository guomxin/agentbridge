"""Synthetic delivery boundaries for the native Telegram skill probe."""

from types import SimpleNamespace

import pytest

from tests.support import skill_three_host_telegram as tg


def sent(mid, text, target=None, *, card=False):
    row = {"message_id": mid, "text": text}
    if target:
        row["reply_parameters"] = {"message_id": target}
    if card:
        row["reply_markup"] = {"inline_keyboard": [[{"url": "https://fixture.invalid/card"}]]}
    return row


def transcript(prompt, reason="stop", model="provider"):
    return [{"role": "user", "content": prompt},
            {"role": "assistant", "model": model, "stopReason": reason, "content": "answer"}]


def observe(monkeypatch, case, frames):
    ticks = iter(range(50))
    monkeypatch.setattr(tg, "time", SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _: None))
    frames = iter(frames)
    history = []

    def visible(_):
        messages, history[:] = next(frames)
        return messages

    fixture = SimpleNamespace(
        _skill_reply_mode="message_tool",
        _skill_telegram=SimpleNamespace(receive=lambda _: (2, 10), received={2}, visible=visible),
        gateway_client=SimpleNamespace(call=lambda *_: {"messages": list(history)}),
        _skill_telegram_card_origins=("https://fixture.invalid",),
    )
    return tg.telegram_turn(fixture, {"prompt": "current", "id": "case", **case},
                            node=None, openclaw=None, timeout=12, continuous=True)


def test_waits_for_original_card_turn_final_delivery_before_advancing(monkeypatch):
    card = sent(11, "card", card=True)
    reply = sent(12, "final", 2)
    working = transcript("current", "toolUse")
    done = transcript("current")
    answer, observed, meta = observe(monkeypatch, {"output": "field"},
        [([card], working)] * 3 + [([card], done)] * 3 + [([card, reply], done)] * 3)
    assert observed and answer == "card\nfinal"
    assert meta["outboundReceipts"] == [11, 12] and meta["replyReceipts"] == [12]
    assert meta["modelTerminal"] and meta["originalReplyConfirmed"]


def test_only_old_replies_separated_and_all_current_contradictions_preserved(monkeypatch):
    old = sent(11, "late", 1, card=True)
    first = sent(12, "yes", 2)
    second = {**sent(13, "no"), "reply_to_message_id": "2"}
    unknown = sent(14, "unattributed")
    answer, card, meta = observe(monkeypatch, {"output": "empty"},
        [([old], [])] * 3 + [([old, first, second, unknown], transcript("current"))] * 3)
    assert not card and answer == "yes\nno\nunattributed"
    assert meta["outboundReceipts"] == [12, 13, 14] and meta["replyReceipts"] == [12, 13]
    prior, = meta["priorTurnDeliveries"]
    assert prior["messageId"] == 11 and prior["replyTo"] == 1 and len(prior["receiptSha256"]) == 64
    assert "late" not in str(prior) and "https" not in str(prior)


@pytest.mark.parametrize("history", [
    transcript("old"), transcript("current", "tool_use"), transcript("current", "error"),
    transcript("current", model="delivery-mirror"), transcript("old") + [{"role": "user", "content": "current"}],
])
def test_wrong_or_unfinished_transcript_cannot_end_a_model_turn(monkeypatch, history):
    with pytest.raises(TimeoutError):
        observe(monkeypatch, {"output": "field"}, [([sent(11, "card", 2, card=True)], history)] * 12)


def test_recovery_must_reply_to_current_request_and_keeps_duplicate_cards(monkeypatch):
    old = sent(11, "late", 1, card=True)
    current = [sent(12, "original", 2, card=True), sent(13, "duplicate", 2, card=True)]
    _, card, meta = observe(monkeypatch, {"output": "recover", "requires": "fill"},
        [([old], [])] * 3 + [([old, *current], [])] * 3)
    assert card and meta["replyReceipts"] == [12, 13] and len(meta["_card_urls"]) == 2
    assert not meta["modelTerminal"]


def test_conflicting_targets_are_not_set_aside_as_delayed():
    conflict = {**sent(11, "mixed", 1), "reply_to_message_id": 2}
    assert tg.turn_receipts([conflict], 2) == ([conflict], [])


@pytest.mark.parametrize("mode", ["message_tool", "automatic"])
def test_isolated_policy_never_imports_a_real_bot_or_delivers_to_another_peer(mode):
    import shutil
    fixture = SimpleNamespace(env={})
    config = {"plugins": {"allow": [], "entries": {"agentbridge-interactions": {"config": {}}}}}
    tg.configure_telegram(fixture, config, reply_mode=mode)
    try:
        assert config["channels"]["telegram"]["apiRoot"].startswith("http://127.0.0.1:")
        assert config["channels"]["telegram"]["botToken"] == tg.TOKEN
        assert ("message" in config["tools"]["allow"]) == (mode == "message_tool")
        assert config.get("messages", {}).get("visibleReplies", "automatic") == mode
        transport = fixture._skill_telegram
        with pytest.raises(ValueError):
            transport.call("sendMessage", {"chat_id": 502, "text": "wrong peer"})
        with pytest.raises(AssertionError, match="another Telegram peer"):
            transport.visible(0)
    finally:
        tg.close_telegram(fixture)
        shutil.rmtree(fixture._skill_telegram_tmp)


@pytest.mark.parametrize("case", ["similar", "similar-paraphrase", "pending-single", "pending-batch"])
def test_duplicate_private_finals_do_not_pass(monkeypatch, case):
    frames = [([sent(11, "one", 2), sent(12, "two", 2)], transcript("current"))] * 3
    with pytest.raises(AssertionError, match="exactly one"):
        observe(monkeypatch, {"id": case}, frames)
    _, _, meta = observe(monkeypatch, {"id": case}, [([sent(11, "one", 2)], transcript("current"))] * 3)
    assert meta["replyMode"] == "message_tool" and meta["replyReceipts"] == [11]


@pytest.mark.parametrize("mismatch", [None, "peer", "tool", "other", "old", "id", "unfinished", "failed"])
def test_private_message_tool_requires_actual_matching_bot_receipt(tmp_path, mismatch):
    import json

    folder = tmp_path / "openclaw/agents/main/sessions"
    folder.mkdir(parents=True)
    fixture = SimpleNamespace(home=tmp_path, _skill_reply_mode="message_tool")
    messages = [
        {"role": "user", "sourceChannel": "telegram", "senderId": "502" if mismatch == "peer" else "501",
         "content": "old" if mismatch == "old" else "query"},
        {"role": "assistant", "stopReason": "toolUse", "content": [
            {"type": "toolCall", "id": "t1", "name": "message", "arguments": {"action": "send"}}]},
        {"role": "toolResult", "toolName": "message", "toolCallId": "bad" if mismatch == "tool" else "t1",
         "isError": False, "content": [{"type": "toolResult", "text": json.dumps(
             {"ok": True, "messageId": "12" if mismatch == "id" else "11"})}]},
    ]
    key = {"threadId": "thread", "turnId": "turn"}
    records = [{"type": "model.completed", "data": {**key, "messagesSnapshot": messages}}]
    if mismatch != "unfinished":
        records.append({"type": "session.ended", "data": {**key, "status": "error" if mismatch == "failed" else "success"}})
    (folder / "test.jsonl").write_text("\n".join(map(json.dumps, records)))
    wire = {**sent(11, "answer", 3 if mismatch == "other" else None), "chat": {"id": 501}}
    assert tg.native_send_receipt(fixture, "query", [wire], 2) == (None if mismatch else 11)


def test_message_only_standalone_fill_requires_the_terminal_and_one_original_card(monkeypatch):
    card = sent(11, "待填写", card=True)
    done = transcript("current")
    _, seen, meta = observe(monkeypatch, {"id": "fill", "output": "field"}, [([card], done)] * 3)
    assert seen and meta["standaloneCard"] and not meta["originalReplyConfirmed"]
    with pytest.raises(TimeoutError):
        observe(monkeypatch, {"id": "fill", "output": "field"},
                [([card, sent(12, "dup", card=True)], done)] * 12)


@pytest.mark.parametrize("wrong", [None, "tool", "prompt", "session", "error"])
def test_only_completed_current_plan_can_explain_a_host_projection(tmp_path, wrong):
    import json

    fixture = SimpleNamespace(home=tmp_path, _skill_reply_mode="message_tool")
    folder = tmp_path / "openclaw/agents/main/sessions"
    folder.mkdir(parents=True)
    plan = "agentbridge_task_plan_prepare"
    messages = [{"role": "user", "sourceChannel": "telegram", "senderId": "501", "content": "query"}]
    for key, name in [("notice", "message"), ("task", plan), ("other", "message")]:
        messages.extend([
            {"role": "assistant", "stopReason": "toolUse", "content": [
                {"type": "toolCall", "name": name, "id": key, "arguments": {"action": "send"}}]},
            {"role": "toolResult", "toolName": name, "toolCallId": "unknown" if name == plan and wrong == "tool" else key,
             "isError": wrong == "error", "content": [{"type": "toolResult", "text": json.dumps(
                 {"ok": True, "messageId": "11" if key == "notice" else "12"})}]},
        ])
    data = {"threadId": "thread", "turnId": "turn"}
    frames = [{"type": "model.completed", "data": {**data, "messagesSnapshot": messages}},
              {"type": "session.ended", "data": {**data, "status": "success" if wrong != "session" else "interrupted"}}]
    (folder / "original.jsonl").write_text("\n".join(map(json.dumps, frames)))
    wire = [{**sent(mid, "text"), "chat": {"id": 501}} for mid in (11, 12)]
    assert tg.native_send_receipt(fixture, "other" if wrong == "prompt" else "query", wire, 1,
                                  plan=True) == (None if wrong else [11])
