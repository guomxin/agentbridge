"""The durable queue and security boundaries independent of host SDK availability."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import re
import time

import pytest

from agentbridge.core import conversations as conv
from agentbridge.core import conversation_turns as turns
from agentbridge.core.store_transactions import store_transaction
from agentbridge.core.telegram_delivery_diagnostics import timeline_message_key
from agentbridge.workspace.stores import WorkspaceConflictError, WorkspaceStore


class Chat:
    def __init__(self, path, monkeypatch):
        self.store = WorkspaceStore(path)
        self.routes = {}
        for idx, host in enumerate(("pi", "nanobot"), 1):
            self.routes[host] = dict(
                id=host,
                instanceId=host + "-1",
                channel="telegram",
                hostType=host,
                key=f"telegram:{idx}:7",
                credential=host,
                generation="first",
                label=host,
            )
        monkeypatch.setattr(conv, "endpoints", lambda db, subject: self.routes if subject == "owner" else {})
        with store_transaction(self.store) as db:
            self.cid = conv.create(db, "owner", "shared", self.routes, list(self.routes))
            conv.point(db, "owner", "web", self.cid)
            db.execute("UPDATE conversation_cursors SET changed=changed-2")

    def call(self, action, n=1, *, host="pi", owner="owner", token=None, **kwargs):
        route = self.routes[host]
        context = dict(hostInstanceId=route["instanceId"], agentHost=host)
        data = dict(
            endpointKey=route["key"], requestKey="tg:" + route["key"][9:] + ":" + str(n), runId="run" + str(n)
        )
        if action == "receive":
            data.update(
                kind="text", inputHash=sha256(f"text{n}".encode()).hexdigest(), receivedAt=int(time.time())
            )
        if action == "open":
            data.update(message=f"text{n}", hasExtras=False)
        return turns.host_call(
            self.store,
            owner,
            token or host,
            context,
            action,
            {**data, **kwargs},
            service=getattr(self, "service", None),
        )

    def start(self, n=1, host="pi"):
        assert self.call("receive", n, host=host)["mode"] == "shared"
        result = self.call("open", n, host=host)
        assert result["mode"] == "shared"
        return {k: result[k] for k in ("turnId", "snapshotId")}

    def management(self, action):
        with store_transaction(self.store) as db:
            conv.handle_web(
                db,
                "owner",
                None,
                None,
                self.routes,
                dict(
                    action=action,
                    conversationId=self.cid,
                    expectedRevision=conv.cursor(db, "owner")["revision"],
                ),
            )

    def command(self, n, text):
        return self.call("receive", n, kind="command", command=text, headProtocol=1)["reason"]


@pytest.fixture
def chat(tmp_path, monkeypatch):
    return Chat(tmp_path / "workspace.sqlite", monkeypatch)


def test_ordered_admission_restart_no_duplicate_inbound_or_terminal(chat):
    with ThreadPoolExecutor(max_workers=3) as pool:
        stamp = int(time.time())
        assert all(
            r["mode"] == "shared" for r in pool.map(lambda _: chat.call("receive", receivedAt=stamp), range(3))
        )
    assert chat.call("receive", inputHash="0" * 64, receivedAt=stamp)["mode"] == "stop"
    first = chat.call("open")
    assert first["history"] == [] and first == chat.call("open")
    proof = {k: first[k] for k in ("turnId", "snapshotId")}
    assert chat.call("receive", 2, host="nanobot")["mode"] == "shared"
    assert chat.call("open", 2, host="nanobot") == {"mode": "wait"}
    chat.store = WorkspaceStore(chat.store.db_path)
    assert chat.call("open", runId="substitute")["mode"] == "stop"
    assert not chat.call("finish", answer="early", **proof)["allowed"]
    for seq in (1, 2):
        assert chat.call("check", attempt=seq, **proof)["allowed"]
        assert not chat.call("check", attempt=seq, **proof)["allowed"]
    for _ in range(2):
        assert chat.call("finish", answer="reply", **proof)["allowed"]
    assert not chat.call("finish", answer="changed", **proof)["allowed"]
    assert chat.call("open", 2, host="nanobot")["history"] == [dict(prompt="text1", answer="reply")]
    with chat.store._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM conversation_turns").fetchone()[0] == 2


def test_abandoned_waiter_releases_only_its_own_queue_ticket(chat):
    first = chat.start()
    for n in (2, 3):
        chat.call("receive", n)
        assert chat.call("open", n) == dict(mode="wait")
    assert not chat.call("stop", 2, runId="wrong").get("allowed")
    assert chat.call("stop", 2)["allowed"]
    assert chat.call("stop", **first)["allowed"]
    assert chat.call("deliver", 2) == dict(allowed=False, stopped=True)
    assert chat.call("open", 3)["history"] == []


@pytest.mark.parametrize("change", ["switch", "clear", "close", "revoke", "expired"])
def test_inflight_revalidation(chat, change):
    proof = chat.start()
    assert chat.call("check", attempt=1, **proof)["allowed"]
    if change == "switch":
        with store_transaction(chat.store) as db:
            conv.point(db, "owner", "pi", None)
            conv.point(db, "owner", "pi", chat.cid)
    elif change == "revoke":
        chat.routes["nanobot"]["generation"] = "repaired"
    elif change == "expired":
        with store_transaction(chat.store) as db:
            db.execute("UPDATE conversation_turns SET deadline=0")
    else:
        chat.management(change)
    assert not chat.call("check", attempt=2, **proof).get("allowed")
    assert not chat.call("finish", answer="not visible", **proof).get("allowed")
    assert not chat.call("deliver", answerHash=sha256(b"not visible").hexdigest()).get("allowed")
    with chat.store._connect() as db:
        assert not conv.view(db, "owner", chat.routes)["messages"]
        if change in ("clear", "close"):
            assert tuple(db.execute("SELECT prompt,answer,state FROM conversation_turns").fetchone()) == (
                "",
                None,
                "erased",
            )


def test_wrong_principal_prompt_route_and_unsafe_text(chat):
    chat.call("receive")
    for changed in (
        dict(owner="other"),
        dict(token="other"),
        dict(message="altered"),
        dict(host="nanobot"),
        dict(hasExtras=True),
        dict(requestKey="tg:2:7:1"),
        dict(message="12345678"),
    ):
        assert chat.call("open", **changed)["mode"] == "stop"
    proof = chat.call("open")
    pin = {k: proof[k] for k in ("turnId", "snapshotId")}
    assert not chat.call("check", attempt=1, **{**pin, "snapshotId": "changed"})["allowed"]
    assert chat.call("check", attempt=1, **pin)["allowed"]
    assert not chat.call("finish", answer="12345678", **pin)["allowed"]
    assert chat.call("finish", answer="public", **pin)["allowed"]
    valid = sha256(b"public").hexdigest()
    assert chat.call("deliver", answerHash=valid)["allowed"]
    assert not chat.call("deliver", answerHash="0" * 64)["allowed"]
    chat.management("clear")
    assert not chat.call("deliver", answerHash=valid).get("allowed")
    assert chat.call("open")["mode"] == "stop"
    with chat.store._connect() as db:
        for role in ("user", "assistant"):
            key = timeline_message_key("pi", "pi-1", "pi", "tg:1:7:1", role)
            assert db.execute(
                "SELECT 1 FROM conversation_excluded_history WHERE message_key=?", (key,)
            ).fetchone()


def test_tg_choices_expire_and_are_bound_to_the_specific_chat(chat):
    def choice(n):
        listing = chat.command(n, "/threads")
        assert listing.count("当前 · ") == 1
        return re.search("/use [0-9a-f]{8}", listing)[0]

    key = choice(1)
    assert "重新" in chat.call("receive", 2, kind="command", command=key, host="nanobot", headProtocol=1)["reason"]
    with store_transaction(chat.store) as db:
        db.execute("UPDATE conversation_choices SET expires=0")
    assert "不可用" in chat.command(3, key)
    key = choice(4)
    assert "已切换" in chat.command(5, key)
    assert "不可用" in chat.command(6, key)
    assert "统一" in chat.command(7, "/private")
    assert chat.call("receive", 8, headProtocol=1)["mode"] == "shared"
    assert chat.call("receive", 9, receivedAt=int(time.time()) - 10)["mode"] == "stop"


def test_late_platform_update_after_close_never_falls_back_to_legacy(chat):
    chat.management("close")
    with chat.store._connect() as db:
        floor = conv.cursor(db, "owner", "pi")["changed"]
        for selection in ({"id": chat.cid, "revision": 1}, None, {"id": None, "revision": True}):
            with pytest.raises(WorkspaceConflictError):
                turns.web_selection(db, "owner", selection)
    for n, stamp in enumerate((floor - 1, floor), 1):
        assert chat.call("receive", n, receivedAt=stamp)["mode"] == "stop"
    assert chat.call("receive", 3, receivedAt=floor + 1)["mode"] == "stop"


def test_snapshot_is_recent_complete_pairs_only(chat):
    for n in range(1, 24):
        proof = chat.start(n)
        assert chat.call("check", n, attempt=1, **proof)["allowed"]
        assert chat.call("finish", n, answer=f"reply {n}", **proof)["allowed"]
    chat.call("receive", 24)
    assert chat.call("open", 24)["history"] == [
        dict(prompt=f"text{n}", answer=f"reply {n}") for n in range(4, 24)
    ]
    with chat.store._connect() as db:
        assert [r["prompt"] for r in conv.recent(db, chat.cid, 1, budget=14)] == ["text23"]


@pytest.fixture
def projection(chat, monkeypatch):
    from agentbridge.core import conversation_skills as skills

    state = dict(granted=True, calls=[], selection={})
    service = object()

    def resolve(_, subject, token, host, message, choice, *, turn_id, today, preference, still_active, claim):
        assert subject == "owner" and still_active()
        state["calls"].append((message, choice, preference))
        if state.get("during_read"):
            state["during_read"]()
            assert not still_active()
        selection = state["selection"]
        if "skill" in selection:
            fields = dict(version="1.0.0", profile="use", content_hash="fixed")
            return {
                **selection,
                "skill": dict(selection["skill"], **fields, source_id=None),
                "proof": dict(
                    selection["proof"],
                    **fields,
                    source_id="",
                    turn_id=turn_id,
                    instructions_sha256=sha256(selection["instructions"].encode()).hexdigest(),
                ),
            }
        return selection

    def revalidate(_, subject, proof, *, db):
        assert subject == "owner" and db.in_transaction
        return state["granted"]

    monkeypatch.setattr(skills, "resolve", resolve)
    monkeypatch.setattr(skills, "revalidate", revalidate)
    chat.service = service
    return state


def _project(chat, n, host="pi"):
    assert chat.call("receive", n, host=host)["mode"] == "shared"
    result = chat.call("open", n, host=host, skillProtocol=1)
    assert result["mode"] == "shared"
    return result, {k: result[k] for k in ("turnId", "snapshotId")}


def _answer(chat, n, result, pin, answer, host="pi"):
    receipt = {}
    if "skillSystem" in result:
        receipt["loadedHash"] = sha256(result["skillSystem"].encode()).hexdigest()
    assert chat.call("check", n, host=host, attempt=1, **receipt, **pin)["allowed"]
    assert chat.call("finish", n, host=host, answer=answer, **pin)["allowed"]


def test_open_is_single_use_and_requires_actual_skill_digest(chat, projection):
    projection["selection"] = dict(
        skill={"id": "weekly"}, proof={"binding_id": "internal"}, instructions="只用于模型的资料"
    )
    result, pin = _project(chat, 1)
    assert result["skillSystem"].endswith("只用于模型的资料")
    assert "internal" not in str(result)
    assert chat.call("open", 1, skillProtocol=1)["mode"] == "stop"
    assert len(projection["calls"]) == 1
    for load in ({}, {"loadedHash": "wrong"}):
        assert not chat.call("check", attempt=1, **load, **pin)["allowed"]
    assert not chat.call("finish", answer="wrong", **pin)["allowed"]
    _answer(chat, 1, result, pin, "approved")
    with chat.store._connect() as db:
        rows = db.execute("SELECT * FROM conversation_decisions").fetchall()
        assert len(rows) == 1 and "只用于模型的资料" not in str(tuple(rows[0]))
    assert chat.call("deliver", answerHash=sha256(b"approved").hexdigest())["allowed"]
    projection["granted"] = False
    assert not chat.call("deliver", answerHash=sha256(b"approved").hexdigest()).get("allowed")


def test_revocation_hides_transitive_paraphrases_but_not_unrelated_history(chat, projection):
    from tests.test_conversation_documents import send

    send(chat, 10, "text1", "public")
    projection["selection"] = dict(
        skill={"id": "review"}, proof={"binding_id": "receipt"}, instructions="material", clearHistory=True
    )
    result = send(chat, 20, "查记录", "restricted")
    assert not result["history"]
    projection["selection"] = {}
    result = send(chat, 30, "解释这一条", "derived", reply=21)
    assert result["history"] == [{"prompt": "查记录", "answer": "restricted"}]
    assert "material" not in str(result)
    result = send(chat, 40, "复述这一条", "second", reply=31)
    assert result["history"] == [{"prompt": "解释这一条", "answer": "derived"}]
    result = send(chat, 50, "另一个问题", "ordinary", host="nanobot")
    assert result["history"] == [{"prompt": "text1", "answer": "public"}]
    assert chat.call("receive", 60, replyTo=41)["mode"] == "shared"
    result = chat.call("open", 60, skillProtocol=1)
    pin = {k: result[k] for k in ("turnId", "snapshotId")}
    assert result["history"][-1]["answer"] == "second"
    projection["granted"] = False
    assert not chat.call("check", 60, attempt=1, **pin).get("allowed")
    for n, answer in [(20, b"restricted"), (30, b"derived"), (40, b"second")]:
        assert not chat.call("deliver", n, answerHash=sha256(answer).hexdigest()).get("allowed")
    result, _ = _project(chat, 70)
    assert [r["answer"] for r in result["history"]] == ["public", "ordinary"]
    chat.management("clear")
    with chat.store._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_decisions").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_provenance").fetchone()


def test_directory_reply_is_pinned_and_excluded_from_next_model_request(chat, projection):
    projection["selection"] = {"reply": "目录"}
    result, pin = _project(chat, 1)
    assert result["directReply"] == "目录"
    assert not chat.call("check", attempt=1, **pin)["allowed"]
    assert not chat.call("finish", answer="目录被替换", **pin)["allowed"]
    assert chat.call("finish", answer="目录", **pin)["allowed"]
    projection["selection"] = {}
    assert _project(chat, 2)[0]["history"] == []


def test_inflight_clear_releases_writer_and_prevents_material_receipt(chat, projection):
    projection["during_read"] = lambda: chat.management("clear")
    assert chat.call("receive")["mode"] == "shared"
    assert chat.call("open", skillProtocol=1)["mode"] == "stop"
    assert len(projection["calls"]) == 1
    with chat.store._connect() as db:
        assert db.execute("SELECT state FROM conversation_turns").fetchone()[0] == "erased"


def test_unupgraded_host_never_triggers_an_implicit_skill_read(chat, projection):
    assert chat.call("receive")["mode"] == "shared"
    assert chat.call("open")["mode"] == "stop"
    assert chat.call("open", skillProtocol=1)["mode"] == "stop"
    assert not projection["calls"]
def test_private_delivery_proof_is_not_a_delivery_check_or_a_forwarded_quote(chat):
    proof = chat.start()
    assert chat.call("check", attempt=1, **proof)["allowed"]
    assert chat.call("finish", answer="reply", **proof)["allowed"]
    rcpt = {"answerHash": sha256(b"reply").hexdigest(), "messageIds": [4, 5], "complete": True}
    assert chat.call("deliver", **rcpt)["allowed"]
    with chat.store._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_presentations").fetchone()
    for change in ({"messageIds": [4, 4]}, {"complete": False}, {"answerHash": "a"*64}, {"runId": "bad"}):
        assert not chat.call("present", **(rcpt | change))["allowed"]
    assert chat.call("present", **rcpt)["allowed"]
    assert chat.call("present", **rcpt)["allowed"]
    assert not chat.call("present", **(rcpt | {"messageIds": [4]}))["allowed"]
    for host in ("pi", "nanobot"):
        assert chat.call("receive", 8, host=host, replyTo=5)["mode"] == "shared"
        assert chat.call("receive", 8, host=host, replyTo=4)["mode"] == "stop"
        with chat.store._connect() as db:
            r = db.execute("""SELECT selected,selection FROM conversation_turn_contexts c
                JOIN conversation_turns t ON t.id=c.turn WHERE t.host=? ORDER BY t.ticket DESC LIMIT 1""",
                           (host,)).fetchone()
        if host == "pi":
            assert tuple(r) == (1, "reply")
        else:
            assert tuple(r) == (None, "unavailable")
    chat.management("clear")
    with chat.store._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_presentations").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_turn_contexts").fetchone()


def test_streamable_gate_and_first_token_at_validation(chat):
    import json as _json
    import time as _time

    # Register an active web member on the shared conversation.
    chat.routes["web-pi"] = dict(
        id="web-pi",
        instanceId="pi-1",
        channel="web",
        hostType="pi",
        key="web:pi-1",
        credential="pi",
        generation="first",
        label="web-pi",
    )
    with store_transaction(chat.store) as db:
        db.execute("INSERT INTO conversation_members VALUES(?,?,?)", (chat.cid, "web-pi", "first"))
        conv.point(db, "owner", "web-pi", chat.cid)
        req_key = turns.web_key("stream-web-1")
        turns._enqueue(
            db, "owner", chat.cid, chat.routes, "web-pi", req_key,
            sha256("普通问答测试流式".encode()).hexdigest(), prompt="普通问答测试流式",
        )

    # 1. Ordinary web turn gets streamable=True on open and accepts validated firstTokenAt on finish.
    ctx = dict(hostInstanceId="pi-1", agentHost="pi")
    web_base = dict(endpointKey="web:pi-1", requestKey=req_key, runId="run-web-1")
    opened = turns.host_call(
        chat.store, "owner", "pi", ctx, "open",
        {**web_base, "message": "普通问答测试流式", "hasExtras": False},
    )
    assert opened["mode"] == "shared"
    assert opened.get("streamable") is True
    pin = {k: opened[k] for k in ("turnId", "snapshotId")}
    assert turns.host_call(
        chat.store, "owner", "pi", ctx, "check",
        {**web_base, "attempt": 1, "loadedHash": None, **pin},
    )["allowed"]
    ft_ts = _time.time()
    assert turns.host_call(
        chat.store, "owner", "pi", ctx, "finish",
        {**web_base, "answer": "这是普通回答", "firstTokenAt": ft_ts, "firstTokenSource": "host_delta", **pin},
    )["allowed"]
    with chat.store._connect() as db:
        opts = _json.loads(
            db.execute("SELECT options FROM conversation_turn_contexts WHERE turn=?", (opened["turnId"],)).fetchone()[0]
        )
    assert opts.get("streamable") is True
    assert isinstance(opts.get("firstTokenAt"), (int, float))
    assert opts.get("firstTokenSource") == "host_delta"

    # 2. Telegram turn never receives streamable=True, and out-of-range firstTokenAt is ignored.
    assert chat.call("receive", 50)["mode"] == "shared"
    tg_opened = chat.call("open", 50)
    assert tg_opened["mode"] == "shared"
    assert "streamable" not in tg_opened
    tg_pin = {k: tg_opened[k] for k in ("turnId", "snapshotId")}
    assert chat.call("check", 50, attempt=1, loadedHash=None, **tg_pin)["allowed"]
    assert chat.call(
        "finish", 50, answer="电报回答",
        firstTokenAt=1.0, firstTokenSource="host_delta", **tg_pin,
    )["allowed"]
    with chat.store._connect() as db:
        tg_opts = _json.loads(
            db.execute("SELECT options FROM conversation_turn_contexts WHERE turn=?", (tg_opened["turnId"],)).fetchone()[0]
        )
    assert "streamable" not in tg_opts
    assert "firstTokenAt" not in tg_opts
