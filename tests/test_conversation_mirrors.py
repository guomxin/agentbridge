"""Exercise the actual Workspace text lease, send permit, ordered ACK and reply handoff."""

from uuid import uuid4
import time

import pytest

from agentbridge.core import conversations as conv, conversation_turns as turns
from agentbridge.core import workspace_query_delivery as query, workspace_text_delivery as delivery
from tests.test_conversation_openclaw import gateway, HOST, TG, OWNER, ROUTE


def policy(g, mode):
    svc, account, _, _ = g

    def invoke(**params):
        return conv.workspace(svc.workspace, account, dict(desktop=1, **params), service=svc)

    item = invoke(action="directory")["items"][0]
    invoke(action="sync", mode=mode, **item)


def send(g, answer="原文答复"):
    svc, account, token, view = g
    store = svc.workspace
    dispatch, _ = store.accept_chat_request(
        account_id=account["account_id"],
        user_subject=OWNER,
        message="普通提问",
        idempotency_key=uuid4().hex,
        attachments=[],
        tasks=svc.tasks,
        attachment_store=svc.timeline_attachments,
        media_base_url=svc.trusted_card_base_url,
        conversation=dict(id=view["activeId"], revision=view["revision"]),
    )
    key = dispatch["idempotency_key"]
    claim = store.claim_next_host_dispatch(account_id=account["account_id"], claim_owner="fixture")
    store.record_host_dispatch_attempt(dispatch["dispatch_id"], claim_token=claim["claim_token"])
    store.mark_host_dispatch_accepted(dispatch["dispatch_id"], claim_token=claim["claim_token"], run_id=key)

    def call(action, **kw):
        return turns.host_call(
            store,
            OWNER,
            token,
            HOST,
            action,
            dict(endpointKey=account["endpoint_key"], requestKey=key, runId=key, **kw),
        )

    opened = call("open", message="普通提问", hasExtras=False)
    proof = dict(turnId=opened["turnId"], snapshotId=opened["snapshotId"])
    assert call("check", attempt=1, **proof)["allowed"]
    assert call("finish", answer=answer, **proof)["allowed"]
    assert call("finish", answer=answer, **proof)["allowed"]
    return opened["turnId"]


def claim(g, key=TG):
    return delivery.claim(g[0], OWNER, "openclaw", "openclaw-gateway", key, g[2], 10, 30)


def control(g, item, action, **fields):
    return query.handle(
        g[0],
        subject=OWNER,
        host="openclaw",
        instance="openclaw-gateway",
        token_id=g[2],
        endpoint_key=TG,
        pairing_ref=item["pairingRef"],
        delivery_id=item["deliveryId"],
        attempt_count=item["attemptCount"],
        action=action,
        **fields,
    )


def deliver(g, receipt):
    (item,) = claim(g)
    message = control(g, item, "issue")["publicText"]
    assert control(g, item, "begin")["allowed"]
    assert not control(g, item, "begin")["allowed"]
    for _ in range(2):
        assert control(g, item, "ack", outcome="sent", receipt=receipt)["recorded"]
    return message


def test_mirror_answer_and_reply(gateway):
    g = gateway
    policy(g, "all")
    turn = send(g, "原" * 3000)
    assert not claim(g, "telegram:*:90909")
    assert "普通提问" in deliver(g, 40)
    assert "1/2" in deliver(g, 41)
    with g[0].tasks._connect() as db:
        assert not db.execute("SELECT * FROM conversation_delivery_groups").fetchone()
    assert "2/2" in deliver(g, 42)
    assert not claim(g)
    with g[0].tasks._connect() as db:
        assert (
            db.execute("SELECT messages FROM conversation_delivery_groups WHERE turn=?", (turn,)).fetchone()[
                0
            ]
            == "[41, 42]"
        )
    result = turns.host_call(
        g[0].workspace,
        OWNER,
        g[2],
        HOST,
        "receive",
        dict(
            endpointKey=TG,
            routeRef=ROUTE,
            requestKey="tg:*:10101:43",
            kind="text",
            inputHash=turns._hash("继续"),
            receivedAt=int(time.time()) + 1,
            replyTo=42,
        ),
    )
    assert result["mode"] == "shared"
    with g[0].tasks._connect() as db:
        assert (
            db.execute("SELECT selection FROM conversation_turn_contexts ORDER BY rowid DESC").fetchone()[0]
            == "reply"
        )


@pytest.mark.parametrize("scenario", ["off", "disable", "unknown", "revoke", "other", "archive"])
def test_no_replay_or_misdirection(gateway, scenario):
    g = gateway
    if scenario == "off":
        send(g)
        policy(g, "all")
        assert not claim(g)
        return
    policy(g, "results")
    send(g)
    if scenario == "other":
        assert "原文答复" in deliver(g, 42)
        with g[0].tasks._connect() as db:
            routes = conv.endpoints(db, OWNER)
            tg = next(e for e in routes if routes[e]["channel"] == "telegram")
            other = conv.create(db, OWNER, "B", routes, [tg])
        result = turns.host_call(
            g[0].workspace,
            OWNER,
            g[2],
            HOST,
            "receive",
            dict(
                endpointKey=TG,
                routeRef=ROUTE,
                requestKey="tg:*:10101:43",
                kind="text",
                inputHash=turns._hash("继续"),
                receivedAt=int(time.time()) + 1,
                replyTo=42,
            ),
        )
        assert result["mode"] == "stop" and "/threads" in result["reason"]
        with g[0].tasks._connect() as db:
            assert conv.cursor(db, OWNER, tg)["active"] == other
        return
    (item,) = claim(g)
    assert "原文答复" in control(g, item, "issue")["publicText"]
    if scenario == "unknown":
        assert control(g, item, "begin")["allowed"]
        assert control(g, item, "ack", outcome="delivery_unknown")["recorded"]
    elif scenario == "disable":
        policy(g, "off")
        policy(g, "results")
    elif scenario == "archive":
        conv.workspace(
            g[0].workspace,
            g[1],
            dict(
                desktop=1,
                action="archive",
                value=True,
                items=[dict(id=g[3]["activeId"], epoch=1, revision=0)],
            ),
        )
    else:
        conv.advertise(g[0].workspace, OWNER, g[2], HOST, dict(endpointKey=TG, routeRef="a" * 64))
    assert not control(g, item, "begin")["allowed"]
    assert not claim(g)


from tests.test_nanobot_workspace_chat_mirror import mirror, pair_fixture, INSTANCE
from tests.test_pi_workspace import pi
from tests.test_workspace_query_projection import register, McpIdentityTokenStore
from agentbridge.workspace.telegram_pilot_links import TelegramPilotLinks


@pytest.mark.parametrize("host", ["pi", "nanobot"])
def test_native_bot_template_and_outbox(host, request):
    if host == "nanobot":
        svc, links, accounts, owner, other, _, _ = request.getfixturevalue("mirror")
        account = svc.workspace.get_account(accounts[owner])
        token = request.getfixturevalue("pair_fixture")[0].tokens["a"]
        instance = INSTANCE
        bot = "8001"
    else:
        fixture = request.getfixturevalue("pi")
        svc, account = fixture.service, fixture.accounts["a"]
        owner, other = "user-a", "user-b"
        instance, bot = "pi-office", "8801"
        token = McpIdentityTokenStore(svc.db_path).issue(
            user_subject=owner, expected_principal_ref=owner, label="workspace-pi:pi-office:pi-a"
        )["token_id"]
        links = TelegramPilotLinks(svc)
        args = account["account_id"], instance, bot
        challenge = links.begin(*args)
        links.confirm(
            *args, challenge["challenge_id"], links.present(owner, instance, bot, "501", challenge["code"])
        )
        svc.workspace.hosts.set_default(account["account_id"], instance, expected_revision=1)
    register(svc, owner, host, instance, token)
    links.ensure_endpoint(owner, token, instance, bot, "501")
    store = svc.workspace
    conv.advertise(
        store, owner, token, dict(agentHost=host, hostInstanceId=instance, hostVersion=query.VERSIONS[host])
    )
    view = conv.workspace(store, account)
    assert len(view["endpoints"]) == 2
    conv.workspace(
        store,
        account,
        dict(desktop=1, action="template", mode="all", endpointIds=[e["id"] for e in view["endpoints"]]),
    )
    scope = conv.workspace(store, account)["defaultScope"]
    dispatch, _ = store.accept_chat_request(
        account_id=account["account_id"],
        user_subject=owner,
        message="提问内容",
        idempotency_key=uuid4().hex,
        attachments=[],
        tasks=svc.tasks,
        attachment_store=svc.timeline_attachments,
        media_base_url=svc.trusted_card_base_url,
        conversation=dict(create=dict(template=scope["template"]), revision=view["revision"]),
    )
    claimed = store.claim_next_host_dispatch(account_id=account["account_id"], claim_owner="fixture")
    store.record_host_dispatch_attempt(dispatch["dispatch_id"], claim_token=claimed["claim_token"])
    key = dispatch["idempotency_key"]
    store.mark_host_dispatch_accepted(dispatch["dispatch_id"], claim_token=claimed["claim_token"], run_id=key)

    def call(action, **kw):
        return turns.host_call(
            store,
            owner,
            token,
            dict(agentHost=host, hostInstanceId=instance),
            action,
            dict(endpointKey=dispatch["host_binding_ref"], requestKey=key, runId=key, **kw),
        )

    opened = call("open", message="提问内容", hasExtras=False)
    proof = dict(turnId=opened["turnId"], snapshotId=opened["snapshotId"])
    assert call("check", attempt=1, **proof)["allowed"]
    assert call("finish", answer="回复内容", **proof)["allowed"]
    endpoint = f"telegram:{bot}:501"

    def take(subject=owner, bot_instance=instance):
        return delivery.claim(svc, subject, host, bot_instance, endpoint, token, 10, 30)

    assert not take(other) and not take(bot_instance=instance + "-wrong")
    for i, body in enumerate(("提问内容", "回复内容"), 1):
        (item,) = take()

        def event(action, **kw):
            return query.handle(
                svc,
                subject=owner,
                host=host,
                instance=instance,
                token_id=token,
                endpoint_key=endpoint,
                pairing_ref=item["pairingRef"],
                delivery_id=item["deliveryId"],
                attempt_count=item["attemptCount"],
                action=action,
                **kw,
            )

        assert body in event("issue")["publicText"]
        assert event("begin")["allowed"]
        assert event("ack", outcome="sent", receipt=i)["recorded"]
    assert not take()
