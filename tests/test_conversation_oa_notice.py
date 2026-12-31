"""A real TG-origin confirmation, web-only read and receipted text delivery. Synthetic OA."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentbridge.core import conversation_oa_notice as notice, conversation_mirrors as mirrors
from agentbridge.core import conversation_heads as heads, conversations as conv
from agentbridge.core import workspace_text_delivery as delivery, workspace_query_delivery as query
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.support.web_items import present, post
from tests.test_conversation_cards import chats, paired
from tests.test_native_cross_endpoint import _checked, _finish, _hash
from tests.test_native_multisource import _group
from tests.test_native_private_items import _private_session
from tests.test_native_tool_oa import DETAIL, ITEM, OPINIONS, QUERY, SENT, TEMPORAL, _ok, _pages
from tests.test_native_trusted_routes import OWNER, ephemeral_key, lab, shared_oa, make_start


@pytest.fixture
def route(lab, paired, monkeypatch, ephemeral_key):
    from tests.support.native_actions import legacy_oa_offers
    legacy_oa_offers(monkeypatch)
    service = lab.service
    web = make_start(lab, monkeypatch)
    telegram = _private_session(lab, monkeypatch, include_web=True)
    with service.tasks._connect() as db:
        tg = next(r for r in conv.endpoints(db, OWNER).values() if r.get("routeRef") == "one")
    monkeypatch.setattr(service, "invoke", lambda **kw: _ok(**_pages()[-1]))
    params = (service, OWNER, "openclaw", "openclaw-gateway", paired[2], tg["credential"])

    def handle(item, action, **fields):
        return query.handle(service, subject=OWNER, host=params[2], instance=params[3],
            endpoint_key=params[4], token_id=params[5], pairing_ref=item["pairingRef"],
            delivery_id=item["deliveryId"], attempt_count=item["attemptCount"], action=action, **fields)

    return SimpleNamespace(service=service, web=web, tg=telegram, endpoint=tg["id"], cid=lab.cid,
                           claim=lambda: delivery.claim(*params, 10, 30), handle=handle)


def _request(route, *, web=False):
    op, opened, *_ = (route.web if web else route.tg)("按原题核对内部明细。")
    view, (item,) = _group(op, opened, (QUERY, TEMPORAL))
    assert item["status"] == "confirmation_required"
    _answer(op, view, web)
    (control,) = present(route.service, OWNER)
    return control


def _answer(op, view, web=False):
    answer = "请核对后确认。"
    if web:
        _finish(op, view, answer)
    else:
        assert op("finish", **_checked(op, view), answer=answer)["allowed"]
        proof = dict(answerHash=_hash(answer), presentationVersion=3)
        shown = op("deliver", **proof)
        assert shown["allowed"]
        assert op("present", **proof, complete=True, messageIds=[101], displayHash=shown["displayHash"],
                  partCount=shown["partCount"])["allowed"]


def _confirm(route, notify=True):
    item, button = _request(route)
    assert item.get("canNotifyOrigin")
    fields = dict(notifyOrigin=True) if notify else {}
    assert post(route.service, OWNER, button, decision="confirm", **fields)["state"] == "completed"
    assert not route.claim()
    (control,) = present(route.service, OWNER)
    return control


def _read(route, control, *, stop=False):
    item, shown = control
    assert item["canSummarize"]
    context = dict(shown["context"], reply=shown["ticket"], confirmedItem=[item["actionId"], item["revision"]])
    with patch("tests.test_native_trusted_routes.view", return_value=dict(context=context)):
        op, opened = route.web("按原题整理。", turn_limits={"noFetch": True, "noSend": True})
    assert {t["name"] for t in opened["toolSession"]["tools"]} == {"list_results", "read_result"}
    view, (listed,) = _group(op, opened, ("list_results", {}))
    ref = listed["result"]["items"][0]["resultRef"]
    view, (page,) = _group(op, view, ("read_result", dict(resultRef=ref)))
    assert "内部明细" in page["text"]
    assert not route.claim()
    if stop:
        assert op("stop", turnId=view["turnId"], snapshotId=view["snapshotId"])["allowed"]
    else:
        _finish(op, view, "这是内部明细，不能发送。")
    return view["turnId"]


def test_opt_in_only_one_fixed_notice_to_private_origin(route):
    child = _read(route, _confirm(route))
    with route.service.tasks._connect() as db:
        notice.completed(db, route.service, child)
        parent = db.execute("SELECT question_id FROM workspace_text_deliveries").fetchone()[0]
        mirrors.project(db, parent)
        assert db.execute("SELECT count(*) FROM workspace_text_deliveries").fetchone()[0] == 1
    with route.service.tasks._connect() as db:
        tg = conv.endpoints(db, OWNER)[route.endpoint]
    assert not delivery.claim(route.service, OWNER, "openclaw", "openclaw-gateway",
                              "telegram:two:502", tg["credential"], 10, 30)
    (item,) = route.claim()
    assert route.handle(item, "issue")["publicText"] == "本次整理已完成，请在工作台原会话查看。"
    assert route.handle(item, "begin")["allowed"]
    assert not route.handle(item, "begin")["allowed"]
    for _ in range(2):
        assert route.handle(item, "ack", outcome="sent", receipt=301)["recorded"]
    assert not route.claim()
    with route.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_presentations WHERE message_id=301").fetchone()


@pytest.mark.parametrize("checked", [(True, False), (True, True), (False, False)])
def test_same_row_permissions_remain_independent_but_progress_is_per_answer(route, checked):
    op, view, _ = route.tg("按原题核对内部明细、正文和意见。")
    with patch.object(route.service, "invoke", return_value=_ok(collection="sent", items=[ITEM])):
        view, (listing,) = _group(op, view, (SENT, {}))
    ref = listing["result"]["items"][0]["rowRef"]
    for key in (DETAIL, OPINIONS):
        view, (item,) = _group(op, view, (key, dict(rowRef=ref)))
        assert item["status"] == "confirmation_required"
    _answer(op, view)
    values = [dict(detail=dict(text="正文", textLength=2, returnedTextLength=2, textOffset=0, textTruncated=False)),
              dict(count=1, items=[dict(handler="甲", opinion="同意")])]
    for index, notify in enumerate(checked):
        item, button = present(route.service, OWNER)[index]
        assert item["canNotifyOrigin"] and item["readProgress"]["total"] == 2
        fields = dict(notifyOrigin=True) if notify else {}
        with patch.object(route.service, "invoke", return_value=_ok(collection="sent", source_item=ITEM, **values[index])):
            assert post(route.service, OWNER, button, decision="confirm", **fields)["state"] == "completed"
        assert not route.claim()
    _read(route, present(route.service, OWNER)[-1])
    sent = route.claim()
    assert len(sent) == int(any(checked))
    if sent:
        assert route.handle(sent[0], "issue")["publicText"] == notice.MESSAGE


@pytest.mark.parametrize("reason", ["default", "stopped", "paused", "off"])
def test_no_notice_on_incomplete_or_unselected_read(route, reason):
    control = _confirm(route, notify=reason != "default")
    with route.service.tasks._connect() as db:
        if reason == "paused":
            heads.pause(db, OWNER, route.endpoint, True)
            heads.pause(db, OWNER, route.endpoint, False)
        elif reason == "off":
            db.execute("UPDATE conversation_directory SET sync='off' WHERE conversation=?", (route.cid,))
    _read(route, control, stop=reason == "stopped")
    assert not route.claim()
    with route.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM workspace_text_deliveries").fetchone()


@pytest.mark.parametrize("scenario", ["web", "off", "instance", "paused", "noSend", "consumer"])
def test_missing_opt_in_offer_refuses_forged_selection(route, scenario):
    with route.service.tasks._connect() as db:
        if scenario == "off":
            db.execute("UPDATE conversation_directory SET sync='off' WHERE conversation=?", (route.cid,))
        elif scenario == "instance":
            tg = conv.endpoints(db, OWNER)[route.endpoint]
            db.execute("INSERT INTO conversation_mirror_settings VALUES(?,?,'off')", (route.cid, tg["instanceId"]))
        elif scenario == "paused":
            heads.pause(db, OWNER, route.endpoint, True)
        elif scenario == "consumer":
            db.execute("DELETE FROM telegram_notification_consumers")
    if scenario == "noSend":
        from agentbridge.core import conversation_turns
        original = conversation_turns._enqueue

        def limited(db, *args, **kwargs):
            kwargs["incoming"] = {**kwargs["incoming"], "turnLimits": {"noSend": True}}
            return original(db, *args, **kwargs)

        with patch.object(conversation_turns, "_enqueue", limited):
            item, button = _request(route)
    else:
        item, button = _request(route, web=scenario == "web")
    assert not item.get("canNotifyOrigin")
    if scenario == "paused":
        with route.service.tasks._connect() as db:
            heads.pause(db, OWNER, route.endpoint, False)
    with pytest.raises(WorkspaceConflictError):
        post(route.service, OWNER, button, decision="confirm", notifyOrigin=True)


@pytest.mark.parametrize("reason", ["pause", "policy", "consumer", "revoke", "archive", "membership", "expired",
                                    "account", "replacement", "corrupt"])
def test_recheck_at_begin_after_issue(route, reason):
    _read(route, _confirm(route))
    (item,) = route.claim()
    assert route.handle(item, "issue")["publicText"] == notice.MESSAGE
    with route.service.tasks._connect() as db:
        if reason == "pause":
            heads.pause(db, OWNER, route.endpoint, True)
            heads.pause(db, OWNER, route.endpoint, False)
        elif reason == "policy":
            db.execute("UPDATE conversation_directory SET sync_revision=sync_revision+1")
        elif reason == "consumer":
            db.execute("UPDATE telegram_notification_consumers SET pair_proof='changed'")
        elif reason == "archive":
            db.execute("UPDATE conversation_directory SET archived=1")
        elif reason == "membership":
            db.execute("UPDATE conversation_members SET generation='changed' WHERE endpoint=?", (route.endpoint,))
        elif reason == "expired":
            db.execute("UPDATE conversation_actions SET expires=0")
        elif reason == "account":
            db.execute("UPDATE workspace_accounts SET state='disabled' WHERE user_subject=?", (OWNER,))
        elif reason == "replacement":
            db.execute("UPDATE workspace_accounts SET account_id='replacement' WHERE user_subject=?", (OWNER,))
        elif reason == "corrupt":
            db.execute("UPDATE conversation_result_versions SET sealed=X'00'")
    if reason == "revoke":
        from tests.authorization_fixtures import grant_permissions
        grant_permissions(route.service.user_grants, OWNER, set())
    assert not route.handle(item, "begin")["allowed"]


def test_unknown_notice_does_not_resend(route):
    child = _read(route, _confirm(route))
    (item,) = route.claim()
    assert route.handle(item, "issue")["available"]
    assert route.handle(item, "begin")["allowed"]
    assert route.handle(item, "ack", outcome="delivery_unknown")["recorded"]
    with route.service.tasks._connect() as db:
        notice.completed(db, route.service, child)
    assert not route.claim()


def test_telegram_read_offer_uses_one_authoritative_workbench_instruction(route):
    from tests.support.nanobot_telegram_loopback import TelegramPilot

    op, view, _ = route.tg("核对正文和意见。")
    with patch.object(route.service, "invoke", return_value=_ok(collection="sent", items=[ITEM])):
        view, (listing,) = _group(op, view, (SENT, {}))
    ref = listing["result"]["items"][0]["rowRef"]
    for key in (DETAIL, OPINIONS):
        view, (item,) = _group(op, view, (key, dict(rowRef=ref)))
        assert item["status"] == "confirmation_required" and "工作台" in item["nextStep"]
    wrong = "请在当前 Telegram 私聊的核对卡中逐项确认或拒绝。"
    assert op("finish", **_checked(op, view), answer=wrong)["allowed"]
    proof = dict(answerHash=_hash(wrong), presentationVersion=3)
    shown = op("deliver", **proof)
    parts, digest = TelegramPilot._display_parts(wrong, shown)
    text, = parts
    assert wrong not in text and text.count("工作台") == 1 and "正文、审批意见" in text
    assert digest == _hash(text) and "可能标为已读" in text
    assert op("present", **proof, complete=True, messageIds=[101], displayHash=digest, partCount=1)["allowed"]
    assert len(present(route.service, OWNER)) == 2 and not route.claim()
