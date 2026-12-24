"""Independent signed views, ordered private batches and the cross-tab barrier."""

import json
import time

import pytest

from agentbridge.core import conversation_presentation as evidence
from agentbridge.core import conversation_turns as turns
from agentbridge.core import conversations as conv
from agentbridge.core.store_transactions import store_transaction
from agentbridge.workspace.stores import WorkspaceConflictError
from tests import test_conversation_context as cases
from tests import test_conversation_task_choices as choices
from tests import test_conversation_turns as queue
from tests.test_conversation_oa_selection import _assert_prepared, _items

chat, projection = queue.chat, queue.projection
lab, editor, shared_oa = cases.lab, cases.editor, cases.shared_oa
pair, chats = choices.pair, choices.chats
OWNER = cases.OWNER


def _long_answer(chat):
    proof = chat.start()
    assert chat.call("check", attempt=1, **proof)["allowed"]
    answer = "合" * 4100 + "尾部更正"
    assert chat.call("finish", answer=answer, **proof)["allowed"]
    return proof["turnId"], dict(answerHash=turns._hash(answer), messageIds=[4, 6], complete=True)


@pytest.mark.parametrize("n", [3, 5, 6, 7])
@pytest.mark.parametrize("direct", [True, False])
def test_whole_delivery_must_precede_inbound_even_after_clock_jump(chat, n, direct):
    _, receipt = _long_answer(chat)
    assert chat.call("present", **receipt)["allowed"]
    assert chat.call("receive", n, receivedAt=int(time.time()) + 1,
                     **({"replyTo": 4} if direct else {}))["mode"] == "shared"
    with chat.store._connect() as db:
        row = db.execute("""SELECT c.* FROM conversation_turn_contexts c JOIN conversation_turns t
            ON c.turn=t.id ORDER BY t.ticket DESC LIMIT 1""").fetchone()
        assert bool(json.loads(row["sources"])) == (n > 6)
        assert row["selected"] == (1 if direct and n > 6 else None)
        if n <= 6:
            assert row["selection"] == ("unavailable" if direct else "incomplete")


def _workspace(lab, **body):
    return conv.workspace(lab.service.workspace, lab.account, body, service=lab.service)


def _focus(view, page, task, seq=1):
    ref = next(m["seq"] // 2 for m in view["messages"] if m["role"] == "assistant"
               and m["task"]["taskId"] == task["task_id"])
    return dict(action="taskFocus", page=str(page) * 32, expectedRevision=view["revision"],
                intentSeq=seq, context=dict(view["context"], focus=ref))


@pytest.mark.parametrize("age", [899, 900, 901])
@pytest.mark.parametrize("reverse", [True, False])
def test_expiry_before_second_page_cannot_remove_an_unresolved_choice(lab, pair, chats, age, reverse):
    app, a, sid, b, sid_b = pair
    view = cases.view(lab)
    first, second = (b, a) if reverse else (a, b)
    assert _workspace(lab, **_focus(view, 0, first))["recorded"]
    with store_transaction(lab.service.tasks) as db:
        db.execute("UPDATE conversation_task_focus SET updated=updated-? WHERE surface!='*'", (age,))
    assert _workspace(lab, **_focus(view, 1, second))["recorded"]
    menu = chats("帮我拟意见")
    assert len(choices.codes(menu)) == 2
    assert app.open(sid)["state"]["revision"] == app.open(sid_b)["state"]["revision"] == 1
    assert chats("选 " + choices.codes(menu)[1]).task == a["task_id"]
    assert chats("帮我拟意见", "two").task == a["task_id"]
    assert app.open(sid)["state"]["revision"] == 2
    assert app.open(sid_b)["state"]["revision"] == 1


def _lists(lab, ask, gap):
    _, a = ask("查询我的 OA 待办")
    first = cases.view(lab)["messages"][-1]["seq"] // 2
    choices.displayed(lab)
    for _ in range(gap):
        ask("查看文稿版本")
    prior = lab.oa.data["affairs"].pop("synthetic-attendance-choice")
    lab.oa.add_affair("synthetic-new-approval", profile="missed_punch")
    _, b = ask("查询我的 OA 待办")
    lab.oa.data["affairs"]["synthetic-attendance-choice"] = prior
    assert _items(lab, a)[1]["affair_id"] != _items(lab, b)[1]["affair_id"]
    choices.displayed(lab)
    page = cases.view(lab)
    old = _workspace(lab, action="history", conversationId=lab.cid, expectedRevision=page["revision"],
                     before=first + 1)
    _workspace(lab, action="present", expectedRevision=page["revision"], context=old["context"])
    return page, old, first, a, b


def test_old_window_alone_cannot_substitute_for_current_view(lab, shared_oa):
    page, old, first, _, _ = _lists(lab, shared_oa, 99)
    assert first not in dict(page["context"]["seen"])
    before = len(lab.service.tasks.list_tasks(user_subject=OWNER))
    ctx = dict(old["context"], reply=first)
    answer, task = cases.run(lab, cases.queued(lab, "办理最近清单第二条", context=ctx))
    assert not task and "未能核实这条引用" in answer
    assert len(lab.service.tasks.list_tasks(user_subject=OWNER)) == before


def _render(lab, state, seq, *, page="a", visible=None):
    return _workspace(lab, action="present", context=state["context"], expectedRevision=state["revision"],
                      render=dict(sequence=seq, page=page * 32,
                                  visible=visible if visible is not None else [t for t, _ in state["context"]["seen"]]))["rendered"]


@pytest.mark.parametrize("gap", [98, 99, 100])
def test_proven_active_and_history_views_are_independent(lab, shared_oa, gap):
    page, old, first, a, b = _lists(lab, shared_oa, gap)
    active = _render(lab, page, 1)
    historic = _render(lab, old, 2, visible=[first])
    assert len(historic["seen"]) == 1
    ctx = dict(active, quotation=historic, reply=first)
    before = len(lab.service.tasks.list_tasks(user_subject=OWNER))
    for invalid in (dict(historic, page="b" * 32), dict(historic, sequence=4), dict(historic, window=0),
                    _render(lab, old, 3, page="b")):
        with pytest.raises(WorkspaceConflictError):
            cases.queued(lab, "办理第二条", context=dict(ctx, quotation=invalid))
    answer, task = cases.run(lab, cases.queued(lab, "办理最近清单第二条", context=ctx))
    assert not task and "最近清单不同" in answer
    assert len(lab.service.tasks.list_tasks(user_subject=OWNER)) == before
    _, task = cases.run(lab, cases.queued(lab, "办理第二条", context=ctx))
    _assert_prepared(lab, {"taskId": task}, a, 1)
    latest = dict(active, reply=page["messages"][-1]["seq"] // 2)
    _, task = cases.run(lab, cases.queued(lab, "办理最近清单第二条", context=latest))
    _assert_prepared(lab, {"taskId": task}, b, 1)
    assert len(lab.service.tasks.list_tasks(user_subject=OWNER)) == before + 2


def test_locating_one_history_entry_never_attests_the_rest(lab, shared_oa):
    shared_oa("查询我的 OA 待办")
    first = cases.view(lab)["messages"][-1]["seq"] // 2
    shared_oa("查看文稿版本")
    page = cases.view(lab)
    old = _workspace(lab, action="history", conversationId=lab.cid, expectedRevision=page["revision"],
                     before=first + 2)
    assert len(old["context"]["seen"]) == 2
    for wrong in ([first, first], [first + 2], [first + 1, first]):
        with pytest.raises(WorkspaceConflictError):
            _render(lab, old, 1, visible=wrong)
    ack = _render(lab, old, 1, visible=[first])
    assert list(dict(ack["seen"])) == [first]
    with lab.service.tasks._connect() as db:
        assert [r[0] for r in db.execute("""SELECT t.ticket FROM conversation_renderings r
            JOIN conversation_turns t ON r.turn=t.id""")] == [first]
    active = _render(lab, page, 2)
    with pytest.raises(WorkspaceConflictError):
        cases.queued(lab, "办理第二条", context=dict(active, quotation=ack, reply=first + 1))


def test_page_replays_and_aba_change_cannot_authorize_a_queued_action(lab, pair):
    app, a, sid, b, sid_b = pair
    page = cases.view(lab)
    page["context"] = _render(lab, page, 1, page="0")
    event = _focus(page, 0, a)
    ack = _workspace(lab, **event)
    assert _workspace(lab, **event) == ack
    request = cases.queued(lab, "帮我拟意见", context=event["context"])
    assert _workspace(lab, **_focus(page, 0, b, 2))["taskRevision"] > ack["taskRevision"]
    assert _workspace(lab, **_focus(page, 0, a, 3))["recorded"]
    for stale in (event, _focus(page, 0, b, 3)):
        with pytest.raises(WorkspaceConflictError):
            _workspace(lab, **stale)
    answer, task = cases.run(lab, request)
    assert not task and "选择" in answer
    assert app.open(sid)["state"]["revision"] == app.open(sid_b)["state"]["revision"] == 1


def test_a_single_expired_unsent_intent_cannot_authorize_the_last_card(lab, pair, chats):
    app, a, sid, b, sid_b = pair
    _workspace(lab, **_focus(cases.view(lab), 0, a))
    with store_transaction(lab.service.tasks) as db:
        db.execute("UPDATE conversation_task_focus SET updated=0 WHERE surface!='*'")
    assert len(choices.codes(chats("帮我拟意见"))) == 2
    assert app.open(sid)["state"]["revision"] == app.open(sid_b)["state"]["revision"] == 1


def test_missing_or_damaged_fragments_are_not_complete_proof(chat):
    turn, receipt = _long_answer(chat)
    for change in (dict(messageIds=[4]), dict(messageIds=[6, 4]), dict(partCount=1),
                   dict(partCount=3), dict(presentationVersion=2), dict(messageIds=[1, 3])):
        assert not chat.call("present", **(receipt | change))["allowed"]
    fields = dict(answerHash=receipt["answerHash"], presentationVersion=2)
    assert not chat.call("deliver", **fields, partCount=1)["allowed"]
    assert chat.call("deliver", **fields, partCount=2) == dict(allowed=True, presentationVersion=2, partCount=2)
    before = time.time()
    assert chat.call("present", **receipt, presentationVersion=2, partCount=2)["allowed"]
    with chat.store._connect() as db:
        assert not evidence.origin(db, turn, as_of=before)
        assert evidence.origin(db, turn)
        db.execute("DELETE FROM conversation_presentations WHERE turn=? AND message_id=6", (turn,))
        assert evidence.origin_status(db, turn) == "partial"
    assert not chat.call("present", **receipt)["allowed"]
    assert chat.call("receive", 7, replyTo=4)["mode"] == "shared"
    with chat.store._connect() as db:
        assert db.execute("SELECT selection FROM conversation_turn_contexts WHERE turn<>?", (turn,)).fetchone()[0] == "unavailable"


def test_late_and_same_second_receipts_do_not_extend_a_cross_surface_snapshot(chat):
    turn, rcpt = _long_answer(chat)
    assert chat.call("receive", 2, host="nanobot", receivedAt=int(time.time()) + 2)["mode"] == "shared"
    assert chat.call("present", **rcpt)["allowed"]
    with chat.store._connect() as db:
        confirmed = db.execute("SELECT presented FROM conversation_delivery_groups WHERE turn=?", (turn,)).fetchone()[0]
    for n, stamp in [(3, int(confirmed)), (4, int(confirmed) + 1)]:
        assert chat.call("receive", n, host="nanobot", receivedAt=stamp)["mode"] == "shared"
    with chat.store._connect() as db:
        rows = db.execute("""SELECT c.sources FROM conversation_turn_contexts c JOIN conversation_turns t ON t.id=c.turn
                             WHERE t.host='nanobot' ORDER BY t.ticket""").fetchall()
        assert [bool(json.loads(r[0])) for r in rows] == [False, False, True]


def test_all_three_presentation_profiles_obey_their_advertised_limits(chat):
    from pathlib import Path
    cases = json.loads((Path(__file__).parents[1] / "schemas/agent-host/v1/test-vectors.json").read_text())
    for n, case in enumerate(cases["sharedPresentation"], start=1):
        key = 10 * n
        proof = chat.start(key)
        answer = "字" * (case["utf16"] - 2) + "😀"
        assert chat.call("check", key, attempt=1, **proof)["allowed"]
        assert chat.call("finish", key, answer=answer, **proof)["allowed"]
        with store_transaction(chat.store) as db:
            row = dict(db.execute("SELECT * FROM conversation_turns WHERE id=?", (proof["turnId"],)).fetchone())
            row["host"] = case["host"]
            ids = list(range(key+1, key+1+case["parts"]))
            payload = dict(runId=row["run"], answerHash=turns._hash(answer), complete=True,
                           presentationVersion=2, partCount=len(ids), messageIds=ids)
            assert evidence.receipt(db, row, payload) == case["bodyReceipt"]
    assert evidence._fragments("合"*4095 + "😀" + "句"*4095) == 3


def test_q07_intake_snapshot_does_not_leak_a_future_attempt_or_answer(chat, projection):
    from agentbridge.core import conversation_quality
    from tests.test_conversation_documents import finish

    text = "起草一份通知"
    assert chat.call("receive", 10, inputHash=turns._hash(text))["mode"] == "shared"
    cutoff = time.time()
    with chat.store._connect() as db:
        db.execute("CREATE TEMP TABLE skill_load_events(user_subject, dedupe_key, payload_json)")
        at_intake, = conversation_quality.events(db, "owner", as_of=cutoff)
        assert (at_intake["state"], at_intake["intent"], at_intake["delivery"]) == ("queued", "unknown", "waiting")
        assert at_intake["attempts"] == 0 and at_intake["elapsedMs"] is None
        result = chat.call("open", 10, message=text, skillProtocol=1)
        finish(chat, 10, result, "独立草稿")
        after, = conversation_quality.events(db, "owner")
        assert (after["state"], after["intent"], after["attempts"], after["delivery"]) == (
            "answered", "document", 1, "complete")
        again, = conversation_quality.events(db, "owner", as_of=cutoff)
        assert again == at_intake


def test_q07_original_evidence_survives_pairing_change_without_granting_access(chat):
    from agentbridge.core import conversation_quality

    turn, receipt = _long_answer(chat)
    assert chat.call("present", **receipt)["allowed"]
    cutoff = time.time()
    with chat.store._connect() as db:
        db.execute("CREATE TEMP TABLE skill_load_events(user_subject, dedupe_key, payload_json)")
        before, = conversation_quality.events(db, "owner", as_of=cutoff)
        assert before["delivery"] == "complete"
        source = db.execute("SELECT * FROM conversation_turns WHERE id=?", (turn,)).fetchone()
        db.execute("UPDATE conversation_members SET generation='new' WHERE endpoint='pi'")
        assert not evidence._eligible(db, source, "pi", "new", 7, time.time(), 4)
        assert not evidence._eligible(db, source, "nanobot", "first", 7, time.time())
        after, = conversation_quality.events(db, "owner", as_of=cutoff)
        assert after == before


@pytest.mark.parametrize("stop", ["cancel", "switch", "timeout"])
def test_q07_stopped_turn_is_reproducible_at_each_cutoff(chat, stop):
    from agentbridge.core import conversation_quality as quality

    assert chat.call("receive")["mode"] == "shared"
    queued = time.time()
    claim = chat.call("open")
    proof = {k: claim[k] for k in ("turnId", "snapshotId")}
    started = time.time()
    assert chat.call("check", attempt=1, **proof)["allowed"]
    first = time.time()
    assert chat.call("check", attempt=2, **proof)["allowed"]
    if stop == "switch":
        with store_transaction(chat.store) as db:
            conv.point(db, "owner", "pi", None)
    elif stop == "cancel":
        assert chat.call("stop", **proof)["allowed"]
    with chat.store._connect() as db:
        db.execute("CREATE TEMP TABLE skill_load_events(user_subject, dedupe_key, payload_json)")
        def event(cutoff):
            value, = quality.events(db, "owner", as_of=cutoff)
            return value
        assert event(queued)["state"] == "queued"
        assert event(started)["state"] == "running" and event(started)["attempts"] == 0
        assert event(first)["attempts"] == 1 and event(first)["delivery"] == "waiting"
        last = event(time.time() + 301)
        assert last["state"] == ("expired" if stop == "timeout" else "stopped")
        assert last["attempts"] == 2 and last["delivery"] == "notRequired"
        assert quality.measure([last])[0]["expectedDelivery"] == 0
        if stop != "timeout":
            assert event(None) == event(time.time()) == last


@pytest.mark.parametrize("state,ids", [("partial", [4]), ("failed", [])])
def test_q07_incomplete_never_grants_presentation(chat, state, ids):
    from agentbridge.core import conversation_context, conversation_quality as quality
    from agentbridge.workspace.stores import WorkspaceStore

    turn, receipt = _long_answer(chat)
    report = dict(receipt, presentationVersion=2, partCount=2, complete=False,
                  deliveryState=state, messageIds=ids)
    for changed in ({"messageIds": [4, 6]}, {"messageIds": [1]}, {"partCount": 1},
                    {"deliveryState": "unknown"}, {"answerHash": "0" * 64}, {"runId": "wrong"}):
        assert not chat.call("present", **(report | changed)).get("recorded")
    before = time.time()
    assert chat.call("present", **report) == {"allowed": False, "recorded": True}
    during = time.time()
    assert chat.call("present", **report) == {"allowed": False, "recorded": True}
    with chat.store._connect() as db:
        db.execute("CREATE TEMP TABLE skill_load_events(user_subject, dedupe_key, payload_json)")
        assert not db.execute("SELECT 1 FROM conversation_presentations").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_delivery_groups").fetchone()
        assert evidence.origin_status(db, turn, as_of=before) == "unknown"
        prior, = quality.events(db, "owner", as_of=during)
        assert prior["delivery"] == state and not prior["anyPresented"] and not prior["presented"]
        measured, = quality.measure([prior])
        assert measured["delivery." + state] == measured["expectedDelivery"] == measured["missingDelivery"] == 1
    assert chat.call("receive", 7, replyTo=4)["mode"] == "shared"
    chat.store = WorkspaceStore(chat.store.db_path)
    with chat.store._connect() as db:
        assert db.execute("SELECT selection FROM conversation_turn_contexts WHERE turn<>?", (turn,)).fetchone()[0] == "unavailable"
        view = conv.view(db, "owner", chat.routes)
        assert conversation_context.presented(db, "owner", chat.routes, {
            "context": view["context"], "expectedRevision": view["revision"]
        })["recorded"]
        db.execute("CREATE TEMP TABLE IF NOT EXISTS skill_load_events(user_subject, dedupe_key, payload_json)")
        after = next(quality.events(db, "owner"))
        assert after["anyPresented"] and not after["presented"] and after["delivery"] == state
        assert next(quality.events(db, "owner", as_of=during)) == prior
    if state == "partial":
        assert chat.call("present", **receipt)["allowed"]
        assert not chat.call("present", **report)["recorded"]
        with chat.store._connect() as db:
            assert evidence.origin_status(db, turn) == "complete"
            assert evidence.origin_status(db, turn, as_of=during) == "partial"
            assert evidence.origin_status(db, turn, as_of=before) == "unknown"


@pytest.mark.parametrize("host", ["pi", "nanobot"])
@pytest.mark.parametrize("outcome", ["complete", "failed", "partial", "unknown"])
def test_q07_shared_python_hosts_forward_status(chat, host, outcome, tmp_path, monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from tests.support.nanobot_telegram_loopback import TelegramPilot
    from tests.support.channel_idle import close
    from nanobot_agentbridge import telegram_reception as reception
    from nanobot_agentbridge.telegram import TelegramRejected, TelegramUnavailable

    answer = "文" * 4100
    pin = chat.start(host=host)
    assert chat.call("check", host=host, attempt=1, **pin)["allowed"]
    assert chat.call("finish", host=host, answer=answer, **pin)["allowed"]
    record = {"endpoint_key": chat.routes[host]["key"]}
    bot = int(record["endpoint_key"].split(":")[1])
    reports, calls = [], []

    async def scope(*args):
        return {"conversationVersion": 1, "generationScoped": False}

    async def invoke(name, payload, **options):
        assert name == "agentbridge_host_conversation"
        data = payload["data"]
        if payload["action"] == "present":
            reports.append(data)
        result = chat.call(payload["action"], host=host, **data)
        return SimpleNamespace(isError=False, structuredContent=result)

    @asynccontextmanager
    async def session(*args, **kwargs):
        yield SimpleNamespace(call_tool=invoke), {}, "L3"

    monkeypatch.setattr(reception, "scope", scope)
    monkeypatch.setattr("nanobot_agentbridge.session_pool.open_host_session", session)

    def gateway_call(action, body):
        assert action == "telegram-received-source"
        return asyncio.run(reception.receive(gateway, record, body))

    def send(method, **kwargs):
        assert method == "sendMessage"
        calls.append(method)
        if outcome == "failed":
            raise TelegramRejected(403)
        if outcome == "unknown" or outcome == "partial" and len(calls) == 2:
            raise TelegramUnavailable()
        return {"message_id": 1 + len(calls), "chat": {"id": 7, "type": "private"},
                "from": {"id": bot}, "reply_to_message": {"message_id": 1}}

    gateway = SimpleNamespace(host_type=host, worker_payload=lambda *args: {}, _request=gateway_call)
    pilot = TelegramPilot(tmp_path / "channel.db", api=SimpleNamespace(call=send), bot_id=bot,
                          instance=host, gateway=gateway, bindings={}, sender_subject=lambda _: "owner")
    try:
        monkeypatch.setattr(pilot, "_binding", lambda _: (record, "binding"))
        with pilot.db:
            pilot.db.execute("INSERT INTO messages VALUES(?,7,1,'owner','binding','working','run1',NULL)", (bot,))
            pilot.db.execute("INSERT INTO telegram_conversation_messages VALUES(?,7,1)", (bot,))
        pilot._send_public_reply_parts(7, 1, answer, "binding")
        assert len(calls) == (2 if outcome in {"partial", "complete"} else 1)
        assert all(r["complete"] is False for r in reports if "deliveryState" in r)
        assert [r.get("deliveryState", "complete") for r in reports] == {
            "complete": ["partial", "complete"], "failed": ["failed"], "partial": ["partial"], "unknown": []
        }[outcome]
        with chat.store._connect() as db:
            assert evidence.origin_status(db, pin["turnId"]) == outcome
    finally:
        close(pilot)


def test_q07_mismatched_complete_after_partial_is_rejected_and_independent_late_receipt_recorded(chat):
    turn, receipt = _long_answer(chat)
    partial = dict(
        receipt,
        presentationVersion=2,
        partCount=2,
        complete=False,
        deliveryState="partial",
        messageIds=[14],
    )
    assert chat.call("present", **partial) == {"allowed": False, "recorded": True}
    # A mismatched full batch cannot claim completion after partial [14].
    mismatched = dict(receipt, presentationVersion=2, partCount=2, complete=True, messageIds=[18, 20])
    assert not chat.call("present", **mismatched)["allowed"]
    with chat.store._connect() as db:
        assert evidence.origin_status(db, turn) == "partial"
    matching = dict(receipt, presentationVersion=2, partCount=2, complete=True, messageIds=[14, 16])
    assert chat.call("present", **matching)["allowed"]
    with chat.store._connect() as db:
        assert evidence.origin_status(db, turn) == "complete"

    # Switching to independent mode still accepts a legitimate late receipt
    # for an already-answered shared turn without granting new quote eligibility.
    proof2 = chat.start(20)
    assert chat.call("check", 20, attempt=1, **proof2)["allowed"]
    answer2 = "合" * 4100 + "晚到回执"
    assert chat.call("finish", 20, answer=answer2, **proof2)["allowed"]
    with store_transaction(chat.store) as db:
        conv.point(db, "owner", "pi", None)
    late = dict(answerHash=turns._hash(answer2), messageIds=[24, 26], complete=True)
    assert chat.call("present", 20, **late)["allowed"]
    with chat.store._connect() as db:
        assert evidence.origin_status(db, proof2["turnId"]) == "complete"
        source = db.execute("SELECT * FROM conversation_turns WHERE id=?", (proof2["turnId"],)).fetchone()
        assert not evidence._eligible(db, source, "pi", "new-gen", 30, time.time(), 24)


def test_t04_both_lists_beyond_window_still_detects_recent_list_conflict(lab, shared_oa):
    _, a = shared_oa("查询我的 OA 待办")
    first = cases.view(lab)["messages"][-1]["seq"] // 2
    choices.displayed(lab)
    prior = lab.oa.data["affairs"].pop("synthetic-attendance-choice")
    lab.oa.add_affair("synthetic-new-approval", profile="missed_punch")
    _, b = shared_oa("查询我的 OA 待办")
    lab.oa.data["affairs"]["synthetic-attendance-choice"] = prior
    assert _items(lab, a)[1]["affair_id"] != _items(lab, b)[1]["affair_id"]
    choices.displayed(lab)
    for _ in range(100):
        shared_oa("查看文稿版本")
    page = cases.view(lab)
    assert first not in dict(page["context"]["seen"])
    old = _workspace(
        lab, action="history", conversationId=lab.cid, expectedRevision=page["revision"], before=first + 1
    )
    active = _render(lab, page, 1)
    historic = _render(lab, old, 2, visible=[first])
    ctx = dict(active, quotation=historic, reply=first)
    before = len(lab.service.tasks.list_tasks(user_subject=OWNER))
    answer, task = cases.run(lab, cases.queued(lab, "办理最近清单第二条", context=ctx))
    assert not task and "最近清单不同" in answer
    assert len(lab.service.tasks.list_tasks(user_subject=OWNER)) == before


