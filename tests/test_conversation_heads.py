"""Account selection, admission and conversion. No real Telegram or OA calls."""

import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import re
import time
from uuid import uuid4

import pytest

from agentbridge.core import conversations as conv, conversation_heads as heads, conversation_turns as turns
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.test_conversation_openclaw import gateway, OWNER, HOST, TG, ROUTE


class Client:
    def __init__(self, gateway):
        self.service, original, self.token, self.initial = gateway
        self.store = self.service.workspace
        self.login = self.store.create_session(original["account_id"])
        self.account = {**original, "session_id": self.login["session_id"]}
        self.page = uuid4().hex
        self.tg = next(e["id"] for e in self.initial["endpoints"] if e["channel"] == "telegram")
        self.web = next(e["id"] for e in self.initial["endpoints"] if e["channel"] == "web")
        self.stamp = int(time.time()) + 2

    def read(self, action="read", **data):
        return conv.workspace(self.store, self.account, {"webPage": self.page, "action": action, **data},
                              service=self.service)

    def start(self, **data):
        assert conv.workspace(self.store, self.account)["capabilities"]["unified"]
        return self.read("page", headProtocol=1, **data)

    def select(self, at, target):
        return self.read("select", requestKey=uuid4().hex, conversationId=target["activeId"],
                         epoch=target["epoch"], expectedRevision=at["revision"])

    def create(self, at, name, **kw):
        return self.read("create", expectedRevision=at["revision"], title=name, **kw)

    def scope(self):
        return self.read("template", desktop=1, endpointIds=[self.web, self.tg], mode="off")

    def receive(self, number, command=None, **kw):
        intent = dict(kind="text", inputHash=sha256(b"question").hexdigest())
        if command:
            intent = dict(kind="command", command=command)
        return self.call("receive", number, **{**intent, "headProtocol": 1, "receivedAt": self.stamp, **kw})

    def call(self, action, number, **kw):
        return turns.host_call(self.store, OWNER, self.token, HOST, action,
                               dict(endpointKey=TG, requestKey=f"tg:*:10101:{number}", routeRef=ROUTE, **kw))

    def send(self, at, key, message="请帮我解释一下量子力学", **extra):
        selection = dict(create={}) if not at.get("activeId") else dict(
            id=at["activeId"], epoch=at["epoch"], context=at["context"])
        return self.store.accept_chat_request(
            account_id=self.account["account_id"], user_subject=OWNER, message=message,
            idempotency_key=key, instance_id="openclaw-default", login_id=self.login["session_id"],
            tasks=self.service.tasks, attachments=[], attachment_store=self.service.timeline_attachments,
            media_base_url=self.service.trusted_card_base_url, service=self.service,
            conversation={**selection, "revision": at["revision"], "webPage": self.page, **extra},
        )


@pytest.fixture
def client(gateway):
    return Client(gateway)


@pytest.mark.parametrize("birth", [False, True])
def test_web_turn_limits_bound_to_dispatch_across_retries(client, monkeypatch, birth):
    from agentbridge.core import conversation_tool_catalog as catalog
    view = client.start()
    if birth:
        view = client.read("archive", desktop=1, items=[view["activeDirectory"]], value=True,
                           expectedRevision=view["revision"], requestKey="park")
        assert not view["activeId"]
    flags = dict(noHistory=True, noFetch=True, noSend=True, previewOnly=True)
    for invalid in (None, [], {"unknown": True}, {"noSend": 1}, {"noFetch": "true"}, flags):
        with pytest.raises(ValueError):
            client.send(view, "controlled", turnLimits=invalid)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(
        subject=OWNER, host="openclaw", instance=HOST["hostInstanceId"], version=HOST["hostVersion"],
        channel="web", model="agentbridge-shared/demo", protocol="chat", mode="nativeStep", autonomy=True)]))
    dispatch, reused = client.send(view, "controlled", turnLimits=flags)
    assert not reused
    assert client.send(view, "controlled", turnLimits=dict(reversed(flags.items())))[1]
    for changed in ({}, {"turnLimits": dict(flags, noFetch=False)}):
        with pytest.raises(WorkspaceConflictError):
            client.send(view, "controlled", **changed)
    with client.store._connect() as db:
        turn = db.execute("SELECT * FROM conversation_turns WHERE dispatch=?", (dispatch["dispatch_id"],)).fetchone()
        context = db.execute("SELECT * FROM conversation_turn_contexts WHERE turn=?", (turn["id"],)).fetchone()
        assert json.loads(context["options"])["turnLimits"] == flags
        assert json.loads(context["sources"]) == [] and context["selected"] is None
        assert db.execute("SELECT COUNT(*) FROM conversation_turns").fetchone()[0] == 1


def test_one_invitation_does_not_grant_future_history_or_leak_the_active_title(client):
    a = client.start()
    assert not next(e for e in a["endpoints"] if e["channel"]=="telegram")["approved"]
    b = client.create(a, "不可泄漏的标题", requestKey="create-b")
    assert b["access"] == "active" and not next(e for e in b["endpoints"] if e["channel"]=="telegram")["activeId"]
    assert client.receive(1)["mode"] == "stop"
    threads = client.receive(2, "/threads")["reason"]
    assert "不可泄漏" not in threads and "OpenClaw" in threads
    assert "已切换" in client.receive(3, re.search("/use [0-9a-f]{8}", threads)[0])["reason"]
    assert client.read()["activeId"] == a["activeId"]
    assert "确认" in client.receive(4, "/newchat abc")["reason"]
    client.scope()
    assert "已新建" in client.receive(5, "/newchat 例会")["reason"]
    c = client.read()
    assert all(e["activeId"] == c["activeId"] for e in c["endpoints"])
    assert client.select(c,b)["activeId"] == b["activeId"]
    assert "不可泄漏" not in client.receive(6, "/threads")["reason"]


def test_conflicting_migrations_never_guess_from_recent_activity(client):
    with client.store._connect() as db:
        routes = conv.endpoints(db, OWNER)
        newer = conv.create(db, OWNER, "recent", routes, list(routes))
        for _ in range(2):
            conv.initialize(db)
    a = client.start(resume=newer)
    assert a["access"] == "choose" and a["activeId"] is None and not a["messages"]
    assert client.receive(1)["mode"] == "stop"
    with pytest.raises(WorkspaceConflictError):
        client.send(a, "old-ordinal")
    assert client.read("selection", desktop=1) == dict(access="choose", epoch=None, revision=a["revision"], activeId=None)
    b = client.select(a, dict(activeId=newer,epoch=1))
    assert b["activeId"] == newer and b["revision"] > a["revision"]
    with client.store._connect() as db:
        conv.initialize(db)
        assert db.execute("SELECT count(*) FROM conversation_switches").fetchone()[0] == 2
        assert not db.execute("SELECT 1 FROM conversation_presentations").fetchone()
    assert client.start(resume=client.initial["activeId"])["activeId"] == newer


def test_compare_and_swap_lost_response_aba_and_late_menu(client):
    a = client.start()
    client.scope()
    menu = client.receive(1, "/threads")["reason"]
    command = re.search("/use [0-9a-f]{8}", menu)[0]

    def claim(name):
        try:
            return client.create(a, name, requestKey=name)
        except WorkspaceConflictError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        (b,) = [view for view in pool.map(claim, ["first", "second"]) if view]
    name = b["conversations"][0]["title"]
    assert client.create(a, name, requestKey=name)["revision"] == b["revision"]
    with pytest.raises(WorkspaceConflictError):
        client.create(a, "changed-content", requestKey=name)
    again = client.select(b, a)
    assert again["activeId"] == a["activeId"] and again["revision"] > b["revision"]
    assert client.create(a, name, requestKey=name)["activeId"] == a["activeId"]
    assert len(client.read()["conversations"]) == 2
    with pytest.raises(WorkspaceConflictError):
        client.send(a, "unaccepted")
    assert "重新" in client.receive(2, command)["reason"]
    assert client.receive(3, receivedAt=int(time.time()) - 4)["mode"] == "stop"
    with client.store._connect() as db:
        changed = heads.cursor(db,OWNER,client.tg)["changed"]
    assert client.receive(4, receivedAt=changed)["mode"] == "stop"
    assert client.receive(8)["mode"] == "shared"
    assert client.receive(7)["mode"] == "stop"
    assert client.receive(8)["mode"] == "shared"
    with client.store._connect() as db:
        assert db.execute("SELECT count(*) FROM conversation_turns").fetchone()[0] == 1


def test_telegram_result_pinned_to_admission_even_before_open(client):
    a = client.start()
    assert client.receive(1)["mode"] == "shared"
    b = client.create(a,"other",requestKey="b")
    opened = client.call("open", 1, message="question", hasExtras=False, runId="r")
    assert opened["mode"] == "shared"
    proof = dict(runId="r", turnId=opened["turnId"], snapshotId=opened["snapshotId"])
    assert client.call("check",1,attempt=1,**proof)["allowed"]
    assert client.call("finish",1,answer="answer",**proof)["allowed"]
    assert client.call("deliver",1,runId="r",answerHash=sha256(b"answer").hexdigest())["allowed"]
    assert not client.read()["messages"]
    assert [m["text"] for m in client.select(b,a)["messages"]] == ["question","answer"]


def test_private_is_explanatory_and_pause_is_not_navigation(client):
    with client.store._connect() as db:
        conv.point(db, OWNER, client.tg, None)
        conv.initialize(db)
    a = client.start()
    assert next(e for e in a["endpoints"] if e["channel"]=="telegram")["paused"]
    assert "恢复" in client.receive(1,"/resume")["reason"]
    assert "统一" in client.receive(2,"/private")["reason"]
    assert not next(e for e in client.read()["endpoints"] if e["channel"]=="telegram")["paused"]
    assert "暂停" in client.receive(3,"/pause")["reason"]
    assert client.receive(4)["mode"] == "shared"
    assert client.read()["revision"] == a["revision"]
    assert client.receive(5,headProtocol=None)["mode"] == "stop"
    assert client.receive(6,headProtocol=True)["mode"] == "stop"
    assert client.call("open",7,runId="r",message="unknown",hasExtras=False)["mode"] == "stop"


def test_archive_restore_clear_and_first_turn_transaction(client, monkeypatch):
    from agentbridge.core import service_events
    a = client.start()
    old = a["activeDirectory"]
    empty = client.read("archive", desktop=1, items=[old], value=True,
                        expectedRevision=a["revision"], requestKey="archive")
    assert empty["access"] == "empty" and empty["revision"] == a["revision"]+1
    (archived,) = client.read("directory",desktop=1,archived=True)["items"]
    restored = client.read("archive",desktop=1,items=[archived],value=False,
                           expectedRevision=empty["revision"],requestKey="restore")
    assert restored == empty
    with pytest.raises(WorkspaceConflictError):
        client.send(a, "late")
    selection = dict(event="daily",number=2)

    def resolve(service, db, subject, account, event, number):
        assert service is client.service and subject == OWNER and account == client.account["account_id"]
        if event != selection["event"]:
            raise PermissionError
        return dict(event=event, number=number)

    monkeypatch.setattr(service_events, "web_digest_selection", resolve)
    query = "查询我的 OA 待办"
    with pytest.raises(WorkspaceConflictError):
        client.send(empty, "invalid", query, digestSelection=selection)
    assert client.read()["activeId"] is None
    _, reused = client.send(empty, "fresh")
    assert not reused and client.send(empty, "fresh")[1]
    b = client.read()
    assert b["activeId"] != a["activeId"] and b["conversations"][0]["title"].startswith("新对话 · ")
    with pytest.raises(PermissionError):
        client.send(b, "other", query, digestSelection=dict(event="foreign",number=2))
    with pytest.raises(WorkspaceConflictError):
        client.send(b, "wrong-text", digestSelection=selection)
    client.send(b, "daily", query, digestSelection=selection)
    with client.store._connect() as db:
        assert db.execute("SELECT count(*) FROM conversation_turns").fetchone()[0] == 2
        opts = db.execute("SELECT options FROM conversation_turn_contexts WHERE json_type(options, '$.digestSelection') IS NOT NULL").fetchone()
        assert json.loads(opts[0])["digestSelection"] == selection
    clear = client.read("clear",epoch=b["epoch"],conversationId=b["activeId"],
                        requestKey="clear",expectedRevision=b["revision"])
    assert clear["epoch"] == b["epoch"]+1 and clear["revision"] > b["revision"]
    with pytest.raises(WorkspaceConflictError):
        client.send(b,"invalid-epoch")
    closed = client.read("close", epoch=clear["epoch"],conversationId=clear["activeId"],
                         requestKey="close",expectedRevision=clear["revision"])
    assert closed["access"] == "empty" and client.receive(1)["mode"] == "stop"
    client.scope()
    assert client.receive(2)["mode"] == "shared"
    assert client.read()["access"] == "active"


def test_repair_invalidates_card_and_projection_without_reauthorizing_old_history(client):
    a = client.start()
    client.scope()
    assert client.receive(1)["mode"] == "shared"
    conv.advertise(client.store,OWNER,client.token,HOST,dict(endpointKey=TG,routeRef=sha256(b"new").hexdigest()))
    denied = client.read()
    assert denied["access"] == "unavailable" and denied["activeId"] is None
    assert not denied["conversations"] and not denied["messages"] and not denied.get("context")
    assert not next(e for e in denied["endpoints"] if e["channel"]=="telegram")["approved"]
    assert client.call("open",1,runId="r",message="question",hasExtras=False)["mode"] == "stop"
    with pytest.raises(WorkspaceConflictError):
        client.send(a,"stale")
    with pytest.raises(WorkspaceConflictError):
        client.select(denied,a)


def test_six_routes_one_head_and_only_one_concurrent_winner(client, monkeypatch):
    with client.store._connect() as db:
        routes = conv.endpoints(db, OWNER)
    for number, host in enumerate(("pi","nanobot"),1):
        for channel, source in (("telegram",client.tg), ("web",client.web)):
            eid = host + "-" + channel
            routes[eid] = dict(routes[source], id=eid, generation=eid, generations=(eid,),
                               key=f"{channel}:{number}:10101", hostType=host,
                               credential=host, instanceId=host+"-1")
    monkeypatch.setattr(conv,"endpoints",lambda db, subject: routes if subject == OWNER else {})
    a = client.start()
    client.read("template", desktop=1, endpointIds=list(routes), mode="off")
    b = client.create(a, "B", requestKey="create-b")
    assert len(b["endpoints"]) == 6 and all(e["activeId"] == b["activeId"] for e in b["endpoints"])
    other = uuid4().hex
    view = client.read("page", headProtocol=1, webPage=other, resume=a["activeId"])
    assert view["activeId"] == b["activeId"]

    def receive(host, number, text, stamp):
        route = routes[host+"-telegram"]
        return turns.host_call(client.store, OWNER, route["credential"],
            dict(agentHost=host, hostInstanceId=route["instanceId"]), "receive", dict(
                endpointKey=route["key"], requestKey="tg:"+route["key"][9:]+":"+str(number),
                kind="command", command=text, receivedAt=stamp, headProtocol=1))

    # Two authorized chats have the same numeric message id. A web selection
    # races them at the same second, so only the first audited operation wins.
    timestamp = client.stamp
    monkeypatch.setattr(time, "time", lambda: timestamp)
    def choose():
        try:
            return client.select(b, a)
        except WorkspaceConflictError:
            return None

    with ThreadPoolExecutor(max_workers=3) as pool:
        two = [pool.submit(receive, host, 1, "/newchat "+host, timestamp) for host in ("pi","nanobot")]
        one = pool.submit(choose)
        results = [event.result() for event in two]
        web_won = one.result() is not None
    assert sum("已新建" in r["reason"] for r in results) + web_won == 1
    state = client.read("selection", webPage=other, desktop=1)
    assert state["revision"] == b["revision"]+1
    with client.store._connect() as db:
        assert all(conv.cursor(db,OWNER,e)["active"] == state["activeId"] for e in routes)
        assert not db.execute("SELECT 1 FROM conversation_turns").fetchone()
    for host in ("pi","nanobot"):
        assert "B" in receive(host, 2,"/threads", timestamp+1)["reason"]


def test_waiting_routes_are_hidden_and_migrated_after_authenticated_reconnect(client, monkeypatch):
    with client.store._connect() as db:
        conv.initialize(db)
    with monkeypatch.context() as offline:
        offline.setattr(conv, "endpoints", lambda db, subject: {})
        view = client.start()
        assert view["access"] == "unavailable" and not view["activeId"]
        assert not view["conversations"] and not view["messages"]
        assert client.read("selection",desktop=1)["access"] == "unavailable"
        with pytest.raises(WorkspaceConflictError):
            client.send(view,"offline")
    restored = client.read("selection", desktop=1)
    assert restored["access"] == "active" and restored["activeId"] == client.initial["activeId"]


def test_upgrade_preserves_current_inflight_but_cannot_revive_stale_receipts(client):
    intake = dict(kind="text", inputHash=sha256(b"question").hexdigest(), receivedAt=client.stamp)
    assert client.call("receive", 1, **intake)["mode"] == "shared"
    with client.store._connect() as db:
        conv.initialize(db)
    a = client.start()
    client.create(a, "other", requestKey="create")
    assert client.call("open", 1, runId="r", message="question",hasExtras=False)["mode"] == "shared"
    with client.store._connect() as db:
        assert db.execute("SELECT count(*) FROM conversation_bound_turns").fetchone()[0] == 1
    assert client.call("receive", 1, **intake)["mode"] == "stop"


def test_old_web_writes_epoch_and_endpoint_generation_fail_closed(client):
    a = client.start()
    with pytest.raises(WorkspaceConflictError):
        conv.workspace(client.store, client.account, dict(
            action="create",expectedRevision=a["revision"],requestKey="missing-page",title="other"))
    with pytest.raises(WorkspaceConflictError):
        client.send(a, "wrong-epoch", epoch=a["epoch"]+1)
    with pytest.raises(WorkspaceConflictError):
        client.send(a, "invalid-epoch", epoch=True)
    assert client.read("template", desktop=1, endpointIds=[client.web], mode="off")["saved"]
    assert client.read()["defaultScope"]["endpointIds"] == [client.web]
    with pytest.raises(WorkspaceConflictError):
        client.create(a, "override", requestKey="force-add", endpointIds=[client.web,client.tg])
    with pytest.raises(WorkspaceConflictError, match="CONVERSATION_CHANGED"):
        client.store.accept_chat_request(
            account_id=client.account["account_id"], user_subject=OWNER, message="继续原任务",
            idempotency_key="legacy-continuation", instance_id="openclaw-default",
            login_id=client.login["session_id"], tasks=client.service.tasks, attachments=[],
            attachment_store=client.service.timeline_attachments, media_base_url=client.service.trusted_card_base_url,
            continuation_task_id=str(uuid4()), service=client.service)
    assert not client.read()["pendingTurns"]


def test_results_refresh_other_clients_without_changing_selection(client):
    topic = client.start()
    head = client.read("selection", desktop=1)
    assert head["activity"] == topic["activity"]
    assert client.receive(1)["mode"] == "shared"
    opened = client.call("open", 1, message="question", hasExtras=False, runId="visible")
    proof = dict(runId="visible", turnId=opened["turnId"], snapshotId=opened["snapshotId"])
    assert client.call("check", 1, attempt=1, **proof)["allowed"]
    pending = client.read("selection", desktop=1)
    assert client.call("finish", 1, answer="answer", **proof)["allowed"]
    result = client.read("selection", desktop=1)
    assert len({head["activity"], pending["activity"], result["activity"]}) == 3
    assert head["revision"] == pending["revision"] == result["revision"]
    assert "messages" not in result and client.read()["activity"] == result["activity"]


def test_sync_and_delivery_pause_wake_other_pages_without_moving_selection(client, monkeypatch):
    from agentbridge.core.commit_notifications import current_version

    monkeypatch.setenv("AGENTBRIDGE_NOTIFICATION_WAKEUPS", "1")
    before = client.start()
    item = before["activeDirectory"]
    policy = dict(desktop=1, id=item["id"], epoch=item["epoch"], syncRevision=item["syncRevision"],
                  mode="off", modes={"openclaw-default": "results"})

    def version():
        return current_version(client.service.db_path, user_subject=OWNER, topic="conversation")

    def verify_change(action, previous):
        prior = version()
        action()
        assert version() > prior
        head = client.read("selection", desktop=1)
        assert head["activity"] != previous["activity"]
        assert head["revision"] == before["revision"] and head["activeId"] == before["activeId"]
        full = client.read()
        assert full["activity"] == head["activity"]
        return full

    synced = verify_change(lambda: client.read("sync", **policy), before)
    assert synced["activeDirectory"]["modes"] == policy["modes"]
    assert synced["activeDirectory"]["syncRevision"] == policy["syncRevision"] + 1
    prior = version()
    with pytest.raises(WorkspaceConflictError):
        client.read("sync", **policy)
    assert version() == prior

    paused = verify_change(lambda: client.receive(1, "/pause"), synced)
    assert next(e for e in paused["endpoints"] if e["id"] == client.tg)["paused"]
    resumed = verify_change(lambda: client.receive(2, "/resume"), paused)
    assert resumed["activity"] == synced["activity"]


def test_empty_state_at_50_active_limit_stops_cleanly_and_invalidated_do_not_consume_quota(client):
    a = client.start()
    client.scope()
    with client.store._connect() as db:
        routes = conv.endpoints(db, OWNER)
        for i in range(49):
            conv.create(db, OWNER, f"t{i}", routes, list(routes), activate_private=False)
    closed = client.read("close", epoch=a["epoch"], conversationId=a["activeId"],
                         requestKey="close-at-50", expectedRevision=a["revision"])
    assert closed["access"] == "empty"
    with client.store._connect() as db:
        routes = conv.endpoints(db, OWNER)
        conv.create(db, OWNER, "t49", routes, list(routes), activate_private=False)
    assert conv.telegram_active(client.store, OWNER, client.tg) is True
    # At 50 active threads, a TG message in empty state stops cleanly instead of raising ValueError.
    stopped = client.receive(1)
    assert stopped["mode"] == "stop" and "上限" in stopped["reason"]
    # Invalidating one route's stale threads frees quota so new conversations are never permanently trapped.
    with client.store._connect() as db:
        first_extra = db.execute(
            "SELECT id FROM conversations WHERE subject=? AND title='t0'", (OWNER,)
        ).fetchone()[0]
        db.execute("UPDATE conversation_members SET generation='stale-gen' WHERE conversation=?", (first_extra,))
    ok = client.receive(2)
    assert ok["mode"] == "shared"


def test_same_bot_clock_skew_jitter_rename_activity_and_threads_order(client, monkeypatch):
    a = client.start()
    client.scope()
    b = client.create(a, "第二话题", requestKey="create-second")
    # Pin first conversation; /threads must list pinned before newer unpinned.
    first_dir = next(i for i in client.read("directory", desktop=1)["items"] if i["id"] == a["activeId"])
    client.read("pin", desktop=1, items=[first_dir], value=True)
    # Simulate Central server clock 10s ahead of Telegram clock during /newchat.
    tg_now = int(time.time()) + 5
    monkeypatch.setattr(time, "time", lambda: float(tg_now + 10))
    assert "已新建" in client.receive(10, "/newchat 同步测试", receivedAt=tg_now)["reason"]
    # Immediate follow-up message with Telegram's clock (and even 1s edge jitter) is accepted.
    assert client.receive(11, receivedAt=tg_now)["mode"] == "shared"
    assert client.receive(12, receivedAt=tg_now - 1)["mode"] == "shared"
    # Verify /threads puts the pinned conversation before unpinned ones.
    listing = client.receive(13, "/threads", receivedAt=tg_now + 1)["reason"]
    assert listing.index(first_dir["title"]) < listing.index("第二话题")
    # Rename active conversation and verify selection().activity changes immediately.
    cur = client.read()
    before_activity = client.read("selection", desktop=1)["activity"]
    client.read("rename", desktop=1, **{**cur["activeDirectory"], "title": "重命名后的同步测试"})
    after_activity = client.read("selection", desktop=1)["activity"]
    assert after_activity != before_activity
    # /newchat surfaces specific title validation reasons and allows YYYYMMDD dates with text.
    rejected = client.receive(14, "/newchat 20261223", receivedAt=tg_now + 2)["reason"]
    assert "无法创建" in rejected and "纯 8 位数字" in rejected
    assert "已新建" in client.receive(15, "/newchat OA待办20261223", receivedAt=tg_now + 3)["reason"]


def test_unified_template_keeps_remaining_approved_tg_sync_after_one_route_repairs(client, monkeypatch):
    with client.store._connect() as db:
        routes = conv.endpoints(db, OWNER)
    routes["pi-telegram"] = dict(routes[client.tg], id="pi-telegram", generation="pi-gen-1",
                                 generations=("pi-gen-1",), key="telegram:2:10101",
                                 hostType="pi", credential="pi-cred", instanceId="pi-1")
    monkeypatch.setattr(conv, "endpoints", lambda db, subject: routes if subject == OWNER else {})
    a = client.start()
    client.read("template", desktop=1, endpointIds=[client.web, client.tg, "pi-telegram"], mode="results")
    assert client.read()["defaultScope"]["mode"] == "results"
    # Re-pair only pi-telegram (its generation rotates while client.tg stays valid).
    routes["pi-telegram"] = dict(routes["pi-telegram"], generation="pi-gen-2", generations=("pi-gen-2",))
    view = client.read()
    assert view["defaultScope"]["mode"] == "results"
    assert set(view["defaultScope"]["endpointIds"]) == {client.web, client.tg}
    b = client.create(view, "重绑后新建", requestKey="create-after-one-repair")
    assert b["activeDirectory"]["sync"] == "results"
    # Once the last approved TG also rotates, sync safely drops to off without re-approving rotated routes.
    routes[client.tg] = dict(routes[client.tg], generation="oc-gen-2", generations=("oc-gen-2",))
    view2 = client.read()
    assert view2["defaultScope"]["mode"] == "off"
    assert view2["defaultScope"]["endpointIds"] == [client.web]
    c = client.create(view2, "全部重绑后新建", requestKey="create-after-all-repair")
    assert c["activeDirectory"]["sync"] == "off"
