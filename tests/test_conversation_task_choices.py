"""Synthetic shared Web and two independently addressed Telegram private chats."""

from itertools import count
import re
import time
from types import SimpleNamespace

import pytest

from agentbridge.core import conversation_context as context
from agentbridge.core import conversation_turns as turns
from agentbridge.core import conversations as conv
from agentbridge.core.store_transactions import store_transaction
from tests import test_conversation_context as cases
from tests.test_conversation_lifecycle import current
from tests.test_conversation_opinions import save_page

lab = cases.lab
editor = cases.editor
shared_oa = cases.shared_oa
OWNER = cases.OWNER


def displayed(lab):
    view = cases.view(lab)
    with store_transaction(lab.service.tasks) as db:
        context.presented(db, OWNER, conv.endpoints(db, OWNER),
                          dict(expectedRevision=view["revision"], context=view["context"]))


@pytest.fixture
def chats(lab, shared_oa):
    service = lab.service
    with store_transaction(service.tasks) as db:
        routes = conv.endpoints(db, OWNER)
        web = routes[lab.account["endpoint_id"]]
        web["key"] = "web"
        chats = {}
        for alias in ("one", "two"):
            endpoint, _ = service.tasks.ensure_endpoint(
                user_subject=OWNER, token_id=web["credential"], agent_host="openclaw",
                endpoint_key=f"telegram:{alias}:501", client_type="telegram", external_subject="501",
                conversation_ref="agent:main:telegram:direct:501", account_id=alias, connection=db,
                route={"channel": "telegram", "accountId": alias, "to": "501"},
            )
            eid = chats[alias] = endpoint["endpoint_id"]
            routes[eid] = dict(web, id=eid, key=f"telegram:{alias}:501", channel="telegram",
                                 routeRef=alias, generation="gen-" + alias)
            db.execute("INSERT INTO conversation_members VALUES(?,?,?)", (lab.cid, eid, "gen-" + alias))
            conv.point(db, OWNER, eid, lab.cid)

    ids = count(100, 2)

    def send(text, alias="one", *, reply=None, present=True, after_receive=None):
        n = next(ids)
        route = routes[chats[alias]]
        key = "tg:" + route["key"][9:] + f":{n}"
        data = dict(endpointKey=route["key"], routeRef=alias, requestKey=key, runId=f"test-{n}")

        def call(action, **extra):
            return turns.host_call(service.workspace, OWNER, route["credential"], lab.host,
                                   action, {**data, **extra}, service=service)

        reply_to = {} if reply is None else {"replyTo": reply}
        assert call("receive", kind="text", inputHash=turns._hash(text),
                    receivedAt=int(time.time()) + 2, **reply_to)["mode"] == "shared"
        if after_receive:
            after_receive()
        result = call("open", message=text, skillProtocol=1, hasExtras=False)
        assert result["mode"] == "shared" and not result["history"] and "skillSystem" not in result
        answer = result["directReply"]
        assert call("finish", answer=answer, **result)["allowed"]

        def delivered():
            assert call("present", answerHash=turns._hash(answer), complete=True, messageIds=[n + 1])["allowed"]

        if present:
            delivered()
        with service.tasks._connect() as db:
            task = context._link(db, result["turnId"])
        return SimpleNamespace(text=answer, task=task, mid=n + 1, turn=result["turnId"], delivered=delivered)

    return send


@pytest.fixture
def pair(lab, editor, shared_oa, chats):
    app, a, sid = editor
    _, other = shared_oa("办理第一条")
    b, _, sid_b = current(lab.service, other)
    displayed(lab)
    return app, a, sid, b, sid_b


def codes(menu):
    assert not menu.task and "只定位" in menu.text
    return re.findall(r"选 (\d{4})$", menu.text, re.M)


@pytest.mark.parametrize("target", ["one", "two", "web"])
def test_choice_only_locates_then_hands_off_by_receipt(lab, pair, chats, shared_oa, target):
    app, a, sid, b, sid_b = pair
    old_a, old_b = (app.open(s)["state"] for s in (sid, sid_b))
    menu = chats("继续刚才那个")
    assert all(text not in menu.text for text in (a["code"], b["code"], "补签", "synthetic"))
    _, code = codes(menu)
    picked = chats("选 " + code) if target != "one" else chats("选第二项", reply=menu.mid)
    assert picked.task == a["task_id"] and "请另发指令" in picked.text
    assert app.open(sid)["state"]["revision"] == old_a["revision"]
    if target == "web":
        answer, origin = shared_oa("继续原任务")
        assert a["code"] in answer and origin == a["task_id"]
        displayed(lab)
    else:
        assert chats("继续原任务", target).task == a["task_id"]
    assert app.open(sid)["state"]["revision"] == old_a["revision"]
    edited = chats("帮我拟一个审批意见", "two")
    assert edited.task == a["task_id"] and edited.text.startswith(cases.OPINION_SAVED)
    assert app.open(sid)["state"]["revision"] == old_a["revision"] + 1
    assert app.open(sid_b)["state"]["revision"] == old_b["revision"]


@pytest.mark.parametrize("failure", [
    "wrong-chat", "no-private-delivery", "late-delivery", "interrupted", "new-cursor", "new-generation",
    "stale-card", "expired", "embedded-instruction", "unquoted-number", "replay", "stale-reply",
])
def test_old_or_unverifiable_choice_cannot_pick_or_act(lab, chats, pair, shared_oa, failure):
    app, a, sid, b, sid_b = pair
    menu = chats("切换事项", present=failure not in {"no-private-delivery", "late-delivery"})
    _, code = codes(menu)
    text = "选 " + code
    args = {}
    if failure == "wrong-chat":
        args["alias"] = "two"
    elif failure == "no-private-delivery":
        displayed(lab)
    elif failure == "late-delivery":
        args["after_receive"] = menu.delivered
    elif failure == "interrupted":
        shared_oa("查看原任务 " + b["code"])
        displayed(lab)
    elif failure in {"new-cursor", "new-generation", "expired"}:
        with store_transaction(lab.service.tasks) as db:
            eid = db.execute("SELECT endpoint FROM conversation_turns WHERE id=?", (menu.turn,)).fetchone()[0]
            if failure == "new-cursor":
                conv.point(db, OWNER, eid, lab.cid)
            elif failure == "new-generation":
                old = conv.endpoints(db, OWNER)[eid]
                old.update(generation="new", generations=["new", old["generation"]])
            else:
                db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.taskMenu.expires',0)
                              WHERE turn=?""", (menu.turn,))
    elif failure == "stale-card":
        save_page(app, sid, app.open(sid), "手动填写的意见")
    elif failure == "embedded-instruction":
        text += "，并取消原任务"
    elif failure == "unquoted-number":
        text = "选第一个"
    elif failure == "replay":
        assert chats(text).task == a["task_id"]
    elif failure == "stale-reply":
        chats("选择事项")
        text, args["reply"] = "选第二项", menu.mid
    old = [app.open(s)["state"]["revision"] for s in (sid, sid_b)]
    rejected = chats(text, **args)
    assert not rejected.task and "未" in rejected.text
    assert [app.open(s)["state"]["revision"] for s in (sid, sid_b)] == old


def test_pending_menu_must_not_fall_back_to_the_only_card(lab, chats, editor):
    _, task, _ = editor
    displayed(lab)
    assert len(codes(chats("选择事项"))) == 1
    rejected = chats("取消原任务")
    assert rejected.task is None and "未操作" in rejected.text
    assert current(lab.service, task["task_id"])[1]["canCancel"]


def test_ambiguous_lists_require_the_real_list_and_a_separate_request(lab, chats, shared_oa):
    _, first = shared_oa("查询我的 OA 待办")
    _, second = shared_oa("查询我的 OA 待办")
    displayed(lab)
    menu = chats("查看第二条详情")
    assert "清单尾号" in menu.text and first != second
    _, code = codes(menu)
    picked = chats("选 " + code)
    assert picked.task == first and "请另发指令" in picked.text
    detail = chats("查看第二条详情", "two")
    assert detail.task == first and "第 2 项详情" in detail.text
    assert not lab.oa.writes


def test_new_draft_does_not_renew_an_old_pick_even_on_a_fresh_web_view(lab, chats, pair, shared_oa):
    app, a, sid, _, _ = pair
    menu = chats("选择事项")
    assert "原清单第 3 项" in menu.text and "原清单第 1 项" in menu.text
    assert chats("选 " + codes(menu)[1]).task == a["task_id"]
    save_page(app, sid, app.open(sid), "人工修订")
    displayed(lab)
    answer, origin = shared_oa("帮我拟一个审批意见")
    assert not origin and "已变化" in answer
    assert app.open(sid)["state"]["values"]["opinion"] == "人工修订"


@pytest.mark.parametrize("change", ["authority", "source", "epoch", "old-code", "wrong-reference"])
def test_scope_and_authenticated_source_cannot_change_after_menu(lab, chats, pair, change):
    menu = chats("选择事项")
    code = codes(menu)[0]
    args = {}
    if change == "old-code":
        assert code not in codes(chats("选择事项", "two"))
        args["alias"] = "two"
    elif change == "wrong-reference":
        args["reply"] = menu.mid - 1
    else:
        with store_transaction(lab.service.tasks) as db:
            if change == "authority":
                db.execute("UPDATE sessions SET authority_generation=authority_generation+1 WHERE system_id='oa'")
            elif change == "source":
                db.execute("UPDATE conversation_pending SET source_hash='changed' WHERE profile='query'")
            else:
                db.execute("UPDATE conversations SET epoch=epoch+1 WHERE id=?", (lab.cid,))
    rejected = chats("选 " + code, **args)
    assert not rejected.task and "未" in rejected.text
    if change == "authority":
        assert all("只定位" not in item["text"] for item in cases.view(lab)["messages"])


def test_menu_from_uncertain_receipt_does_not_run_the_blocked_action(chats, editor):
    app, a, sid = editor
    menu = chats("帮我拟一个审批意见")
    assert chats("选 " + codes(menu)[0]).task == a["task_id"]
    assert app.open(sid)["state"]["values"]["opinion"] == ""


def test_old_code_routes_still_work_after_menu(lab, chats, pair):
    _, a, _, b, _ = pair
    menu = chats("选择事项")
    assert chats("查看原任务 " + b["code"]).task == b["task_id"]
    assert not chats("选 " + codes(menu)[1]).task
    assert chats("回到任务 " + a["code"]).task == a["task_id"]


def test_batch_menu_preserves_verified_numbers_without_copying_titles(lab, chats, shared_oa):
    shared_oa("查询我的 OA 待办")
    _, batch = shared_oa("办理第 1、2 项待办")
    displayed(lab)
    menu = chats("选择任务")
    assert "OA 批量核对" in menu.text and "原清单第 1、2 项" in menu.text
    assert chats("选 " + codes(menu)[0]).task == batch
    assert not lab.oa.writes
