"""Run tests/support/conversation_matrix.sh [--six [--skills | --writes]] [--smoke | --serve] on macOS."""

import argparse
import json
import logging
import os
import re
import signal
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import uuid4

ENDS = ("pi-web", "pi-telegram", "nanobot-web", "nanobot-telegram")


def marks(value):
    return re.findall(r"(?:INPUT|ANSWER)_[A-Z]+[0-9]+", json.dumps(value, ensure_ascii=False))


class Model:
    def __init__(self, host):
        self.host = host
        self.calls = []
        self.failures = []
        self.gate = None
        self.reject = None
        self.skill_reply = None

    def reply(self, body):
        messages = body["messages"]
        # Native private Telegram may append another user-role context block.
        # Shared mode separately requires the complete role/text sequence to match.
        tags = marks([m for m in messages if m["role"] == "user"])
        self.calls.append(body)
        if tags and tags[-1] == self.reject:
            raise ValueError("synthetic_gateway_rejection")
        if self.gate and (tags and tags[-1] == self.gate[0] or content(messages[-1]).endswith(self.gate[0])):
            _, started, release = self.gate
            started.set()
            assert release.wait(16)
        if not tags:
            if self.skill_reply:
                return self.skill_reply(messages), None
            count = sum(row["role"] == "assistant" for row in messages)
            return f"{self.host} 收到消息，当前可见 {count} 轮历史。", None
        reply = tags[-1].replace("INPUT_", "ANSWER_")
        # In this fixture the whole draft is an opaque identifier. A polished
        # answer must carry that literal from the actual source provided.
        if "润色" in content(messages[-1]) and len(messages) >= 2 and messages[-2]["role"] == "assistant":
            reply += " · " + content(messages[-2])
        return reply, None


def instance_id(host):
    return "openclaw-default" if host == "openclaw" else host + "-office"


def select_host(user, host):
    hosts = user.get("/api/hosts").raise_for_status().json()
    if hosts["default_instance_id"] != instance_id(host):
        user.post(
            "/api/hosts/default",
            json={"instanceId": instance_id(host), "expectedRevision": hosts["revision"]},
        ).raise_for_status()


class UnifiedPage:
    """Mirror the page handshake and host envelope of the Workspace client."""

    def __init__(self, client):
        self.client = client
        self.page = uuid4().hex
        self.ready = False

    def __getattr__(self, key):
        return getattr(self.client, key)

    def get(self, path, **kwargs):
        if path != "/api/conversations":
            return self.client.get(path, **kwargs)
        data = dict(action="read") if self.ready else dict(action="page", headProtocol=1)
        response = self.post(path, json=data)
        if response.is_success:
            self.ready = True
        return response

    def post(self, path, *, json, **kwargs):
        if path == "/api/conversations":
            json = dict(json, webPage=self.page)
        if path == "/api/chat/send-stream" and "conversation" in json:
            hosts = self.get("/api/hosts").raise_for_status().json()
            json = {"instanceId":hosts["default_instance_id"], "expectedRevision":hosts["revision"],
                    **json, "conversation":dict(json["conversation"], webPage=self.page)}
        return self.client.post(path, json=json, **kwargs)


def connect_pages(users, bots, labels):
    for bot in bots.values():
        # The first verified receive registers the adapter and pairing,
        # without admitting a private model turn or assuming consent.
        bot.send("/threads")
    owner = users["a"]
    initial = view(owner)
    assert initial["capabilities"]["unified"] == 1
    ids = {e["hostType"]+"-"+e["channel"]:e["id"] for e in initial["endpoints"]}
    assert set(ids) == set(labels)
    owner.post("/api/conversations", json=dict(desktop=1, action="template",
               endpointIds=list(ids.values()), mode="off")).raise_for_status()
    assert set(view(owner)["defaultScope"]["endpointIds"]) == set(ids.values())


def web_request(message, view=None):
    body = {"message": message, "idempotencyKey": "probe-" + uuid4().hex}
    if view:
        body["conversation"] = {"id": view["activeId"], "revision": view["revision"],"epoch":view["epoch"]}
        if "context" in view:
            body["conversation"]["context"] = view["context"]
    return body


def web_receipt(user, body):
    response = user.post("/api/chat/send-stream", json=body).raise_for_status()
    assert response.headers["content-type"].startswith("text/event-stream")
    events = [
        json.loads(line)
        for text in response.text.splitlines()
        if (line := text.removeprefix("data:").strip()).startswith("{")
    ]
    end = next(
        e
        for e in reversed(events)
        if e.get("type") == "chat" and e.get("state") in {"final", "error", "aborted"}
    )
    assert end["state"] == "final" and end["runId"] and end["dispatchId"]
    return end


def view(user):
    response = user.get("/api/conversations").raise_for_status().json()
    if response.get("messages") and response.get("context"):
        user.post("/api/conversations", json={"action": "present", "expectedRevision": response["revision"],
                                               "context": response["context"]}).raise_for_status()
    return response


def change(user, old, action, **fields):
    if action in {"create", "select", "clear", "close"}:
        fields["requestKey"] = uuid4().hex
        if action == "create":
            expected = fields.pop("endpointIds")
            if old.get("defaultScope"):
                assert set(expected)==set(old["defaultScope"]["endpointIds"])
        else:
            fields["epoch"] = next(c["epoch"] for c in old["conversations"] if c["id"] == fields["conversationId"])
    new = user.post(
        "/api/conversations", json=dict(action=action, expectedRevision=old["revision"], **fields)
    )
    changed = new.raise_for_status().json()
    if action == "preference":
        # Preference changes do not move the global selection.
        assert changed["revision"] == old["revision"] and changed["activeId"] == old["activeId"]
        chosen = next(c for c in changed["conversations"] if c["id"] == fields["conversationId"])
        assert chosen.get("skillChoice") == fields["skillChoice"]
    else:
        assert changed["revision"] > old["revision"]
    if action in {"create", "select", "clear", "close", "preference"}:
        # A Telegram timestamp cannot disambiguate the order of two events
        # across different clients in a single calendar second.
        time.sleep(1.01)
    return changed


def content(row):
    text = row["content"]
    if isinstance(text, list):
        return "".join(part["text"] for part in text)
    return text


def send(user, bots, models, end, code, shared=None, retry_body=None):
    host, channel = end.split("-")
    prompt = "INPUT_" + code
    answer = "ANSWER_" + code
    before = {name: len(model.calls) for name, model in models.items()}
    if channel == "web":
        select_host(user, host)
        body = retry_body or web_request(prompt, shared)
        receipt = web_receipt(user, body)
        if retry_body:
            retry = web_receipt(user, body)
            assert all(retry[key] == receipt[key] for key in ("dispatchId", "runId", "text"))
        reply = receipt["text"]
    else:
        reply = bots[host].send(prompt)
    print(code, end, "receipt", marks(reply))
    assert marks(reply) == [answer] and (not shared or reply.strip() == answer)
    for name, model in models.items():
        assert len(model.calls) == before[name] + (host == name)
        assert not model.failures
    return models[host].calls[-1]


def check_messages(state, history):
    assert [(m["role"], m["text"], m["hostType"] + "-" + m["channel"]) for m in state["messages"]] == history
    seq = [m["seq"] for m in state["messages"]]
    assert seq == sorted(set(seq))
    assert all(m["instanceId"] == instance_id(m["hostType"]) and m["createdAt"] for m in state["messages"])


def matrix(users, bots, models, labels):
    from tests.support.conversation_matrix_fixture import VERSIONS

    user = users["a"]
    initial = view(user)
    ends = {e["hostType"] + "-" + e["channel"]: e["id"] for e in initial["endpoints"]}
    print("Available routes", sorted(ends))
    assert set(ends) == set(labels) and not initial["messages"]
    six = "openclaw" in models
    title_main = "六端接续" if six else "四端接续"
    first = change(user, initial, "create", title=title_main, endpointIds=list(ends.values()))
    assert first["activeId"] and first["conversations"][0]["available"]
    assert set(first["conversations"][0]["endpointIds"]) == set(ends.values())
    records = []

    def turn(state, history, end, code, account=user, retry_body=None):
        body = send(account, bots, models, end, code, state, retry_body=retry_body)
        # Inspect the actual OpenAI-format JSON sent by each SDK on the wire.
        prompt = "INPUT_" + code
        expected = [(role, text) for role, text, _ in history[-40:]] + [("user", prompt)]
        actual = [(row["role"], content(row)) for row in body["messages"] if row["role"] != "system"]
        assert actual == expected
        assert len(body["messages"]) == len(expected) + 1 and body["messages"][0]["role"] == "system"
        assert marks(body) == [text for role, text in expected]
        assert not (body.get("tools") or body.get("previous_response_id"))
        assert "FILE_SENTINEL_" not in json.dumps(body)
        records.append(
            {
                "source": history[-1][2] if history else None,
                "target": end,
                "probe": code,
                "exactHistoricalPairs": min(20, len(history) // 2),
                "droppedHistoricalPairs": max(0, len(history) // 2 - 20),
                "receipt": "delivered" if end.endswith("telegram") else "final",
            }
        )
        history.extend([("user", prompt, end), ("assistant", "ANSWER_" + code, end)])
        if state is None:  # Telegram-only threads have no active web endpoint.
            return None
        current = view(account)
        assert current["activeId"] == state["activeId"]
        check_messages(current, history)
        return current

    # Order-two de Bruijn cycle. Every source/target pair is adjacent exactly once.
    sequence = []
    for i in range(len(labels)):
        sequence.append(i)
        for j in range(i + 1, len(labels)):
            sequence.extend([i, j])
    sequence.append(0)
    primary = []
    for i, idx in enumerate(sequence):
        first = turn(first, primary, labels[idx], "M" + str(i))
    pairs = {(r["source"], r["target"]) for r in records[1:]}
    assert len(records) == len(labels) ** 2 + 1 and pairs == {(a, b) for a in labels for b in labels}
    print(len(labels), "x", len(labels), "transitions passed")
    if six:
        # Prove each SDK and each client received a sliding 20-pair window.
        clipped = {r["target"] for r in records if r["droppedHistoricalPairs"]}
        for i, label in enumerate(labels):
            if label not in clipped:
                first = turn(first, primary, label, "W" + str(i))
        assert {r["target"] for r in records if r["droppedHistoricalPairs"]} == set(labels)
    other = users["b"]
    isolated = view(other)
    assert not isolated["messages"] and not isolated["conversations"]
    denied = other.post(
        "/api/conversations",
        json={
            "action": "select", "epoch":first["epoch"], "requestKey":uuid4().hex,
            "conversationId": first["activeId"],
            "expectedRevision": isolated["revision"],
        },
    )
    assert denied.status_code in {403, 404, 409}
    assert not view(other)["messages"]
    own_end = next(e["id"] for e in isolated["endpoints"] if e["channel"] == "web" and e["hostType"] == "pi")
    own = change(other, isolated, "create", title="另一位使用者", endpointIds=[own_end])
    turn(own, [], "pi-web", "B1", account=other)
    check_messages(view(user), primary)

    second = change(user, first, "create", title="独立记录", endpointIds=list(ends.values()))
    assert first["activeId"] != second["activeId"] and not second["messages"]
    stale = user.post(
        "/api/chat/send-stream",
        json={
            "message": "INPUT_X0",
            "idempotencyKey": "probe-" + uuid4().hex,
            "conversation": {"id": first["activeId"], "revision": first["revision"]},
        },
    )
    assert stale.status_code == 409
    nested = []
    second = turn(second, nested, "pi-telegram", "S1")
    second = turn(second, nested, "nanobot-web", "S2")
    resumed = change(user, second, "select", conversationId=first["activeId"])
    check_messages(resumed, primary)
    resumed = turn(resumed, primary, "pi-web", "S3")
    selected = change(user, resumed, "select", conversationId=second["activeId"])
    check_messages(selected, nested)
    cleared = change(user, selected, "clear", conversationId=second["activeId"])
    assert not cleared["messages"]
    reset = []
    cleared = turn(cleared, reset, "nanobot-telegram", "C1")
    cleared = turn(cleared, reset, "pi-web", "C2")
    resumed = change(user, cleared, "select", conversationId=first["activeId"])
    for index, (host, bot) in enumerate(bots.items()):
        end = host + "-telegram"
        calls = len(models[host].calls)
        time.sleep(1.02 - time.time() % 1)
        listing = bot.send("/threads")
        assert "当前 · " + title_main in listing
        title = host + "新话题"
        assert "已新建" in bot.send("/newchat " + title)
        new = view(user)
        assert new["activeId"] != first["activeId"] and not new["messages"]
        listing = bot.send("/threads")
        assert "当前 · " + title in listing
        row = next(line for line in listing.splitlines() if title_main in line)
        command = re.search(r"/use [A-Za-z0-9]{8}\b", row)
        assert command and len(models[host].calls) == calls
        turn(new, [], end, "N" + str(index))
        assert title_main in bot.send(command.group())
        resumed = view(user)
        check_messages(resumed, primary)
        resumed = turn(resumed, primary, end, "T" + str(index))
        assert "统一会话" in bot.send("/private")
        assert "暂停" in bot.send("/pause") and "恢复" in bot.send("/resume")
        assert len(models[host].calls) == calls + 2
        assert view(user)["revision"] == resumed["revision"]
        check_messages(view(user), primary)
        print(host, "Telegram follows global topic; independent mode refused")
    left = resumed
    assert user.post("/api/conversations",json=dict(action="leave",conversationId=first["activeId"],
                     expectedRevision=resumed["revision"])).status_code == 409
    for host in bots:
        select_host(user, host)
        for route in ("/api/chat/history", "/api/timeline", "/api/chat/dispatches?active_only=false"):
            legacy_view = user.get(route).raise_for_status().json()
            assert all("_L" in value for value in marks(legacy_view))
    after_race, late_seconds = check_concurrent_turns(user, bots, models, ends, left)
    if six:
        from tests.support.conversation_matrix_gateway import check_gateway_failures

        after_race = check_gateway_failures(user, bots["openclaw"], models, ends, after_race, turn)
    check_closure_and_revocation(user, bots, models, ends, after_race, turn, title_main)
    result = {
        "sdk": {"pi": "1.6.0", "nanobot": "0.4.2"},
        "adapters": dict(VERSIONS),
        "versionSource": "working-tree",
        "transport": "loopback only, synthetic model and Telegram Bot API",
        "unifiedEndpoints": list(labels),
        "directedPairs": len(pairs),
        "turns": records,
        "otherAccountBlocked": denied.status_code,
        "otherAccountIsolated": True,
        "staleWebBlocked": stale.status_code,
        "isolatedNewConversation": True,
        "resumed": True,
        "cleared": True,
        "telegramCommands": {host: ["/threads", "/newchat", "/use", "/private"] for host in bots},
        "privateModeRefused": list(bots),
        "legacyWebHistoryIsolated": list(bots),
        "legacyLeaveDenied": True,
        "concurrentWebAndTelegramOrdered": True,
        "lateReplyAfterClearBlocked": True,
        "lateSseErrorSeconds": round(late_seconds, 3),
        "lateWebHost": "openclaw" if six else "pi",
        "sseReplaySingleExecution": True,
        "closedConversationUnreadable": True,
        "revokedMemberBlocksRemainingWebAndTelegram": True,
    }
    directory = "conversation-matrix"
    if six:
        from tests.support.conversation_matrix_gateway import ADAPTER, SDK

        result["sdk"]["openclaw"] = SDK
        result["adapters"]["openclaw"] = ADAPTER
        result["slidingWindowPairs"] = 20
        result["gatewayProviderRejectionAndRecovery"] = ["web", "telegram"]
        result["gatewaySseReplaySingleExecution"] = True
        result["gatewayBlockedAfterMemberRevocation"] = ["web", "telegram"]
        directory = "conversation-matrix-six"
    report = Path("output/context-isolation-lab") / directory / "results.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=report.parent, delete=False) as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    Path(stream.name).replace(report)
    print(report)


def check_concurrent_turns(user, bots, models, ends, left):
    host = "openclaw" if "openclaw" in models else "pi"
    select_host(user, host)
    active = change(user, left, "create", title="并发复验", endpointIds=list(ends.values()))
    model = models[host]
    nano = models["nanobot"]
    previous = len(nano.calls)
    with ThreadPoolExecutor(max_workers=1) as executor:
        # Hold the first HTTP model response until the other host has accepted
        # its private Telegram turn. Only then let the first one commit.
        started, release = Event(), Event()
        model.gate = ("INPUT_Q1", started, release)
        first = executor.submit(web_receipt, user, web_request("INPUT_Q1", active))
        try:
            assert started.wait(10)
            assert marks(model.calls[-1]) == ["INPUT_Q1"]

            def after_accept():
                assert len(nano.calls) == previous and not view(user)["messages"]
                release.set()

            second = bots["nanobot"].send("INPUT_Q2", when_working=after_accept)
            assert release.is_set() and second == "ANSWER_Q2"
        finally:
            model.gate = None
            release.set()
        assert first.result(timeout=10)["text"] == "ANSWER_Q1"
        assert marks(nano.calls[-1]) == ["INPUT_Q1", "ANSWER_Q1", "INPUT_Q2"]
        check_messages(
            view(user),
            [
                ("user", "INPUT_Q1", host + "-web"),
                ("assistant", "ANSWER_Q1", host + "-web"),
                ("user", "INPUT_Q2", "nanobot-telegram"),
                ("assistant", "ANSWER_Q2", "nanobot-telegram"),
            ],
        )
        # A late model answer must not reappear on SSE or in the new epoch.
        started, release = Event(), Event()
        model.gate = ("INPUT_Q3", started, release)
        start = time.monotonic()
        late = executor.submit(user.post, "/api/chat/send-stream", json=web_request("INPUT_Q3", active))
        try:
            assert started.wait(10)
            cleared = change(user, active, "clear", conversationId=active["activeId"])
        finally:
            model.gate = None
            release.set()
        result = late.result(timeout=max(0, start + 15 - time.monotonic())).raise_for_status().text
        elapsed = time.monotonic() - start
        assert elapsed < 15
        assert not marks(result) and '"error"' in result and not view(user)["messages"]
    print("Concurrent ordering and late SSE error after clear passed", host, round(elapsed, 3), "s")
    return change(user, cleared, "close", conversationId=cleared["activeId"]), elapsed


def check_closure_and_revocation(user, bots, models, ends, left, turn, title_main):
    closing = change(user, left, "create", title="关闭测试", endpointIds=list(ends.values()))
    request = web_request("INPUT_F1", closing)
    # Two SSE requests must have a single run, SDK call and persisted turn.
    closing = turn(closing, [], "pi-web", "F1", retry_body=request)
    closed_id = closing["activeId"]
    closed = change(user, closing, "close", conversationId=closed_id)
    assert not closed["messages"] and not closed["activeId"]
    assert all(row["id"] != closed_id for row in view(user)["conversations"])
    calls = {host: len(model.calls) for host, model in models.items()}
    old = user.post("/api/chat/send-stream", json=request)
    assert old.status_code == 409 and not marks(old.text)
    denied = user.post(
        "/api/conversations",
        json={"action": "select", "conversationId": closed_id, "expectedRevision": closed["revision"]},
    )
    assert denied.status_code == 409 and not marks(denied.text)
    for bot in bots.values():
        listing = bot.send("/threads")
        assert title_main in listing and "关闭测试" not in listing
    assert calls == {host: len(model.calls) for host, model in models.items()}

    # Verify the remaining host saw the source's actual text before revocation.
    group = change(user, closed, "create", title="撤销测试", endpointIds=list(ends.values()))
    history = []
    group = turn(group, history, "pi-telegram", "R1")
    group = turn(group, history, "nanobot-web", "R2")
    calls = {host: len(model.calls) for host, model in models.items()}
    revoked = user.post("/api/hosts/telegram/revoke", json={"instance_id": "pi-office"})
    assert revoked.raise_for_status().json()["state"] == "unlinked"
    current = view(user)
    remaining = {row["id"] for row in current["endpoints"]}
    assert ends["pi-telegram"] not in remaining
    assert {ends["nanobot-telegram"], ends["nanobot-web"]} <= remaining
    assert not current["messages"] and current["activeId"] is None and current["access"]=="unavailable"
    assert all(row["id"] != group["activeId"] for row in current["conversations"])
    for host, bot in bots.items():
        if host == "pi":
            continue
        select_host(user, host)
        blocked = user.post("/api/chat/send-stream", json=web_request("INPUT_R3", current))
        assert blocked.status_code == 409 and not marks(blocked.text)
        notice = bot.send("INPUT_R4")
        assert "/threads" in notice and not marks(notice) and not view(user)["messages"]
        listing = bot.send("/threads")
        assert "撤销测试" not in listing
    assert calls == {host: len(model.calls) for host, model in models.items()}
    print("SSE replay, closure and member revocation passed")


def serve(url, bots):
    print(url)
    if not sys.stdin.isatty():
        while True:
            signal.pause()
    print("Telegram", ", ".join(bots), "[optional text] or exit")
    while True:
        try:
            host, _, prompt = input().strip().partition(" ")
        except EOFError:
            return
        if host == "exit":
            return
        if host in bots:
            text = bots[host].send(prompt or f"从 {host} 的 Telegram 发来一条验收消息")
            print("Telegram delivered", host, len(text), "characters")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("node")
    parser.add_argument("sdk")
    parser.add_argument("nano")
    parser.add_argument("--six", action="store_true", help="Include the installed OpenClaw Gateway")
    suite = parser.add_mutually_exclusive_group()
    suite.add_argument("--continuity", action="store_true", help="One continuous six-route thread per host")
    suite.add_argument("--media",action="store_true",help="Verify selected pages and explicit model consent")
    suite.add_argument("--layers", action="store_true", help="Exercise document references and context layers")
    suite.add_argument(
        "--skills", action="store_true", help="Exercise central Skills with synthetic business data"
    )
    suite.add_argument(
        "--writes",
        action="store_true",
        help="Exercise original task handoffs against synthetic OA and Taihua",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--serve", action="store_true")
    mode.add_argument("--smoke", action="store_true")
    parser.add_argument("--runtime", action="store_true", help="Use native plugin LLM for the Gateway")
    parser.add_argument("--cross", action="store_true", help="Exercise all 36 directed shared turn combinations")
    parser.add_argument("--scopes", action="store_true",help="Verify the 36 read-only OA handoffs")
    args = parser.parse_args()
    if args.scopes and not (args.cross and args.writes):
        parser.error("--scopes requires --six --writes --cross")
    if args.cross and not (args.writes or args.skills or args.layers or args.media):
        parser.error("--cross selects extended coverage for a suite")
    if "AB_FIXTURE_PAGE_PIPE" in os.environ:
        from tests.support.conversation_matrix_extractor import connect
        connect()
    if args.continuity and not args.six:
        parser.error("--continuity requires --six")
    if args.runtime or args.layers or args.media or args.cross or args.continuity:
        if not args.six:
            parser.error("--runtime requires --six")
        os.environ["AB_MATRIX_RUNTIME"] = "1"
    if (args.skills or args.writes) and not args.six:
        parser.error("--skills and --writes require --six")
    if os.environ.get("AB_CONVERSATION_MATRIX") != "1" or not __debug__:
        raise SystemExit("Use tests/support/conversation_matrix.sh with assertions enabled")
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory(prefix="ab-conversations-", dir="/private/tmp") as home:
        directory = Path(home)
        os.environ.update(HOME=home, TMPDIR=home, USER="lab")
        from tests.support.conversation_matrix_fixture import BOTS, fixture
        if args.media:
            import subprocess
            subprocess.run([args.nano, "-I", "-B", "tests/support/conversation_matrix_oauth.py"],
                           check=True,timeout=40)

        models = {host: Model(host) for host in BOTS}
        labels = ENDS
        if args.six:
            models["openclaw"] = Model("openclaw")
            labels += ("openclaw-web", "openclaw-telegram")
        with fixture(
            directory, args.node, args.sdk, args.nano, models, skills=args.skills,
            writes=args.writes or args.continuity, continuity=args.continuity
        ) as (url, users, bots, skills):
            print("Telegram ready", sorted(bots))
            if skills:
                skills.check_catalog(users, models)
            connect_pages(users, bots, labels)
            if args.serve:
                if args.writes:
                    skills.add_pending(2)
                    skills.add_pending(profile="missed_punch")
                return serve(url, bots)
            if args.smoke:
                user = users["a"]
                initial = view(user)
                change(user, initial, "create", title="统一入口", endpointIds=initial["defaultScope"]["endpointIds"])
                for index, end in enumerate(labels):
                    send(user, bots, models, end, "L" + str(index), view(user))
            if args.scopes:
                from tests.support.conversation_matrix_scopes import run
                run(skills,users,bots,models,labels)
            elif args.media:
                from tests.support.conversation_matrix_media import run
                run(users,bots,models,labels,cross=args.cross)
            elif args.layers:
                from tests.support.conversation_matrix_layers import run
                run(users,bots,models,labels,cross=args.cross)
            elif not args.smoke:
                if skills:
                    skills.run(users, bots, models, labels, cross=args.cross)
                else:
                    matrix(users, bots, models, labels)
    print("OK")


def report_failure(error, value, trace):
    # No request data, user messages, private links or credentials in diagnostics.
    for frame in traceback.extract_tb(trace):
        print(Path(frame.filename).name, frame.lineno, frame.name)
    print(error.__name__, getattr(getattr(value, "response", None), "status_code", None))


if __name__ == "__main__":
    sys.excepthook = report_failure
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
