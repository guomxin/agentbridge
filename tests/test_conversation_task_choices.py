"""Synthetic shared Web and two independently addressed Telegram private chats."""

from itertools import count
import re
import time
from types import SimpleNamespace

import pytest

from agentbridge.core import conversation_context as context
from agentbridge.core import conversation_heads as heads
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

    def send(text, alias="one", *, reply=None, present=True, after_receive=None, model=False, **protocol):
        n = next(ids)
        route = routes[chats[alias]]
        key = "tg:" + route["key"][9:] + f":{n}"
        data = dict(endpointKey=route["key"], routeRef=alias, requestKey=key, runId=f"test-{n}")
        with service.tasks._connect() as db:
            if heads.enabled(db, OWNER) or heads.pending(db, OWNER):
                data["headProtocol"] = 1

        def call(action, **extra):
            return turns.host_call(service.workspace, OWNER, route["credential"], lab.host,
                                   action, {**data, **extra}, service=service)

        reply_to = {} if reply is None else {"replyTo": reply}
        assert call("receive", kind="text", inputHash=turns._hash(text),
                    receivedAt=int(time.time()) + 2, **reply_to)["mode"] == "shared"
        if after_receive:
            after_receive()
        result = call("open", message=text, skillProtocol=1, hasExtras=False, **protocol)
        if model:
            assert "directReply" not in result and result.get("toolSession")
            return result["toolSession"]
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


@pytest.mark.parametrize("mode,command,n", [("single", "办理第 1 项待办", 1), ("batch", "办理第 1、2 项待办", 2)])
def test_telegram_selector_prepares_only_displayed_web_items(lab, chats, shared_oa, mode, command, n):
    from agentbridge.workspace.skill_choice import host_message
    from tests.test_conversation_oa_selection import _items
    from tests.test_conversation_pending import CHOICE, QUERY

    _, source = shared_oa(QUERY)
    displayed(lab)
    pin = dict(CHOICE, profile=mode)
    for text in (host_message(pin, "不要" + command), host_message(pin, command + "并提交"),
                 host_message(pin, "禁止办理，请求：" + command),
                 host_message(dict(pin, version="0.0.0"), command),
                 host_message(dict(pin, profile="batch" if n == 1 else "single"), command)):
        assert not chats(text).task
    reply = chats(host_message(pin, command))
    assert reply.task and reply.task != source, reply.text
    task = lab.service.tasks.get_task(reply.task, user_subject=OWNER)
    selection = task["summary"]["command"]
    assert task["status"] == "waiting_user" and selection["sourceTaskId"] == source
    assert selection["affairIds"] == [item["affair_id"] for item in _items(lab, source)[:n]]
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
    assert not lab.oa.writes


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
        assert a["code"] not in answer and origin == a["task_id"]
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
    assert "清单尾号" not in menu.text and "OA 待办清单" in menu.text and first != second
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


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("target", ["one", "two", "web"])
def test_expiry_latches_reselection_through_retries_and_allows_explicit_pick(
        lab, pair, chats, shared_oa, when, target):
    from tests.test_conversation_lifecycle import cancellation, decide, expire

    app, a, sid, b, _ = pair
    menu = chats("选择事项")
    if when == "before":
        expire(lab.service, b["task_id"])
        assert "失效" in chats("选 " + codes(menu)[0]).text
    else:
        assert chats("选 " + codes(menu)[0]).task == b["task_id"]
        expire(lab.service, b["task_id"])
        assert not chats("取消原任务").task
    old = app.open(sid)["state"]
    for text in ("取消原任务", "继续刚才的办理", "帮我拟一个审批意见", "取消原任务"):
        tid = shared_oa(text)[1] if target == "web" else chats(text, target).task
        assert tid is None
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_task_cancellations").fetchone()
    assert current(lab.service, a["task_id"])[1]["canCancel"]
    assert app.open(sid)["state"]["revision"] == old["revision"]
    menu = chats("选择事项")
    assert chats("选 " + codes(menu)[1]).task == a["task_id"]
    assert chats("取消原任务", "two").task == a["task_id"]
    assert decide(lab, cancellation(lab)) == {"canceled": True}
    assert current(lab.service, b["task_id"])[1]["canRestore"]


@pytest.mark.parametrize("position", ["queued", "running", "undelivered"])
def test_pending_menu_survives_an_intervening_turn(lab, chats, editor, position):
    from agentbridge.core import conversation_decisions as decisions

    app, a, sid = editor
    displayed(lab)
    menu = chats("选择事项")
    assert len(codes(menu)) == 1
    tid = cases.queued(lab, "查询我的 OA 待办")
    if position == "running":
        with store_transaction(lab.service.tasks) as db:
            row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
            decisions.claim(db, row, tid, row["prompt"])
    elif position == "undelivered":
        cases.run(lab, tid)
    request = cases.queued(lab, "取消原任务")
    if position != "undelivered":
        cases.run(lab, request, wait=True)
        with store_transaction(lab.service.tasks) as db:
            db.execute("UPDATE conversation_turns SET state='stopped' WHERE id=?", (tid,))
    assert not cases.run(lab, request)[1]
    assert not chats("取消原任务", "two").task
    assert current(lab.service, a["task_id"])[1]["canCancel"]


@pytest.mark.parametrize("order", ["forward", "reverse", "simultaneous", "reopen"])
def test_two_tabs_force_a_private_choice_until_owner_resolves_it(lab, chats, pair, order):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    app, a, sid, b, sid_b = pair
    view = cases.view(lab)
    barrier = Barrier(2) if order == "simultaneous" else None

    def register(i, task):
        ref = next(m["seq"] // 2 for m in view["messages"] if m["role"] == "assistant"
                   and m["task"]["taskId"] == task["task_id"])
        body = dict(action="taskFocus", page=str(i) * 32, expectedRevision=view["revision"],
                    context=dict(view["context"], focus=ref))
        if barrier:
            barrier.wait(timeout=5)
        assert conv.workspace(lab.service.workspace, lab.account, body, service=lab.service)["recorded"]

    if barrier:
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(register, [0, 1], [a, b]))
    else:
        for i, task in enumerate([b, a] if order == "reverse" else [a, b]):
            register(i, task)
    if order == "reopen":
        # Neither page refreshes a lease. Reopen and initialize on a separate connection.
        with lab.service.tasks._connect() as db:
            conv.initialize(db)
    with store_transaction(lab.service.tasks) as db:
        db.execute("UPDATE conversation_task_focus SET updated=0 WHERE surface!='*'")
    menu = chats("帮我拟意见")
    assert len(codes(menu)) == 2

    def read_state(submission_id):
        pid = None
        if order == "reopen":
            pid = lab.service.field_submissions.create_presentation(
                submission_id,
                user_subject=OWNER,
                endpoint_id=lab.account["endpoint_id"],
            )["presentation_id"]
        return app.open(submission_id, presentation_id=pid)["state"]

    assert read_state(sid)["revision"] == read_state(sid_b)["revision"] == 1
    assert chats("选 " + codes(menu)[1]).task == a["task_id"]
    assert chats("帮我拟意见", "two").task == a["task_id"]
    assert read_state(sid)["revision"] == 2
    assert read_state(sid_b)["revision"] == 1


@pytest.mark.parametrize("target", ["one", "two", "web"])
def test_original_ordinal_replaces_focus_without_replacing_the_card(lab, chats, pair, shared_oa, target):
    app, a, sid, b, sid_b = pair
    assert shared_oa("帮我拟一个审批意见 " + a["code"])[1] == a["task_id"]
    shared_oa("查看原任务 " + b["code"])
    displayed(lab)
    before = len(lab.service.tasks.list_tasks(user_subject=OWNER))
    text = "回到刚才第三条，把审批意见改短一点"
    if target == "web":
        view = cases.view(lab)
        ctx = dict(view["context"], focus=view["messages"][-1]["seq"] // 2)
        with store_transaction(lab.service.tasks) as db:
            turn = turns._enqueue(db, OWNER, lab.cid, conv.endpoints(db, OWNER), lab.account["endpoint_id"],
                                  turns.web_key("attempt-1"), turns._hash(text), text, context=ctx)
        answer, tid = cases.run(lab, turn)
        assert cases.view(lab)["messages"][-1]["contextUsage"]["taskSwitch"] == conv.digest("attempt-1")
    else:
        assert chats("选 " + codes(chats("选择事项"))[0]).task == b["task_id"]
        result = chats(text, target)
        answer, tid = result.text, result.task
    assert tid == a["task_id"] and answer.startswith(cases.OPINION_SAVED)
    assert app.open(sid)["state"]["revision"] == 3 and app.open(sid_b)["state"]["revision"] == 1
    assert len(lab.service.tasks.list_tasks(user_subject=OWNER)) == before


@pytest.mark.parametrize("fault", ["expired", "decline", "replay", "draft", "superseded",
                                    "owner", "proof", "authority", "generation", "disabled", "restored"])
def test_cancel_requires_current_one_time_workspace_confirmation(lab, chats, editor, fault, monkeypatch):
    from agentbridge.workspace.stores import WorkspaceConflictError
    from tests.test_conversation_lifecycle import cancellation, decide, expire

    app, task, sid = editor
    displayed(lab)
    response = chats("取消原任务")
    assert response.task == task["task_id"] and "尚未取消" in response.text
    challenge = cancellation(lab)
    assert challenge["proof"] not in response.text
    if fault in ("decline", "replay"):
        accept = fault == "replay"
        assert decide(lab, dict(challenge, confirm=accept)) == {"canceled": accept}
    elif fault == "draft":
        save_page(app, sid, app.open(sid), "个人内容")
    elif fault == "superseded":
        chats("取消原任务 " + task["code"])
    elif fault == "owner":
        lab.account = {**lab.account, "user_subject": "other"}
    elif fault == "proof":
        challenge["proof"] = "invalid"
    elif fault == "disabled":
        monkeypatch.setenv("AGENTBRIDGE_CONTEXT_DISABLED", "task-actions")
    elif fault == "restored":
        expire(lab.service, task["task_id"])
        assert "已恢复" in chats("恢复原任务 " + task["code"]).text
        assert current(lab.service, task["task_id"])[2] != sid
    else:
        with store_transaction(lab.service.tasks) as db:
            if fault == "expired":
                db.execute("UPDATE conversation_task_cancellations SET expires=0")
            elif fault == "generation":
                endpoint = db.execute("SELECT endpoint FROM conversation_turns WHERE id=?", (response.turn,)).fetchone()[0]
                conv.endpoints(db, OWNER)[endpoint]["generation"] = "new"
            else:
                db.execute("UPDATE sessions SET authority_generation=authority_generation+1 WHERE system_id='oa'")
    with pytest.raises(WorkspaceConflictError):
        decide(lab, challenge)
    state = current(lab.service, task["task_id"])[1]
    assert state["status"] == ("canceled" if fault == "replay" else "waiting_user")


def test_disabled_actions_never_choose_an_older_path(lab, editor, shared_oa, monkeypatch):
    app, task, sid = editor
    monkeypatch.setenv("AGENTBRIDGE_CONTEXT_DISABLED", "task-actions")
    for prompt in ("取消原任务", "帮我拟一个审批意见", "办理第一条", "继续原任务"):
        text, tid = shared_oa(prompt)
        assert tid is None and "暂停" in text
    assert shared_oa("查看原任务 " + task["code"])[1] == task["task_id"]
    assert app.open(sid)["state"]["revision"] == 1


def test_workspace_exit_invalidates_a_live_menu_without_creating_another_ticket(lab, pair, chats):
    menu = chats("选择事项")
    view = cases.view(lab)
    body = dict(action="taskFocus", page="a" * 32, expectedRevision=view["revision"],
                context=dict(view["context"], detached=True))
    assert conv.workspace(lab.service.workspace, lab.account, body, service=lab.service)["recorded"]
    assert "失效" in chats("选 " + codes(menu)[0]).text
    assert not chats("继续原任务", "two").task
    assert chats("选 " + codes(chats("选择事项"))[0]).task == pair[3]["task_id"]


def test_independent_latest_and_quoted_detail_must_agree_with_the_requested_row(lab, shared_oa):
    from tests.test_conversation_oa_selection import _assert_prepared, _items

    _, first = shared_oa("查询我的 OA 待办")
    first_ticket = cases.view(lab)["messages"][-1]["seq"] // 2
    del lab.oa.data["affairs"]["synthetic-attendance-choice"]
    lab.oa.add_affair("synthetic-new-approval", profile="missed_punch")
    _, second = shared_oa("查询我的 OA 待办")
    assert _items(lab, first)[1]["affair_id"] != _items(lab, second)[1]["affair_id"]
    before = len(lab.service.tasks.list_tasks(user_subject=OWNER))

    def quote(ticket, text):
        ctx = dict(cases.view(lab)["context"], reply=ticket)
        return cases.run(lab, cases.queued(lab, text, context=ctx))

    answer, task = quote(first_ticket, "办理最近清单第 2 项")
    assert not task and "最近清单不同" in answer
    assert shared_oa("查看最近清单第一条详情")[1] == second
    detail = cases.view(lab)["messages"][-1]["seq"] // 2
    answer, task = quote(detail, "办理第二条")
    assert not task and "详情与指定行不一致" in answer
    assert len(lab.service.tasks.list_tasks(user_subject=OWNER)) == before
    _, task = quote(detail, "办理第一条")
    _assert_prepared(lab, {"taskId":task}, second, 0)
    assert len(lab.service.tasks.list_tasks(user_subject=OWNER)) == before + 1


def test_empty_menu_does_not_require_a_reselection_before_the_first_card(lab, chats, shared_oa):
    assert "没有可核实" in chats("选择事项").text
    assert shared_oa("查询我的 OA 待办")[1]
    displayed(lab)
    card = chats("办理第一条", "two")
    assert card.task and current(lab.service, card.task)[1]["canCancel"]


def navigation(lab, monkeypatch, *, autonomy=True):
    import json
    from agentbridge.core import conversation_tool_catalog as catalog
    from tests.test_native_six_endpoints import ROUTE

    host = lab.host
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(
        ROUTE, navigation=True, autonomy=autonomy, channel="telegram", subject=OWNER, host=host["agentHost"],
        instance=host["hostInstanceId"], version=host["hostVersion"])]))
    with store_transaction(lab.service.tasks) as db:
        routes = conv.endpoints(db, OWNER)
        heads.activate(db, OWNER, routes)
    return dict(toolProtocol=1, contextProtocol=1, toolRoute=ROUTE)


@pytest.mark.parametrize("command", ["/stop", "/cancel"])
@pytest.mark.parametrize("autonomy,selection", [(False, "1"), (True, "1"), (True, "选第一项"), (True, "code")])
def test_private_navigation_uses_verified_menu_and_keeps_cancel_pending(
    lab, chats, editor, command, monkeypatch, autonomy, selection,
):
    _, task, _ = editor
    protocol = navigation(lab, monkeypatch, autonomy=autonomy)
    if autonomy:
        from agentbridge.core import conversation_tasks as tasks
        monkeypatch.setattr(tasks, "route", lambda *a: pytest.fail("Unexpected legacy business dispatch"))
    displayed(lab)
    menu = chats("/pending", **protocol)
    assert len(codes(menu)) == 1
    choice = (chats("选 " + codes(menu)[0], **protocol) if selection == "code"
              else chats(selection, reply=menu.mid, **protocol))
    assert choice.task == task["task_id"] and "未执行操作" in choice.text
    shown = chats("/continue", reply=choice.mid, **protocol)
    assert shown.task == task["task_id"] and "已提交" not in shown.text
    requested = chats(command, reply=shown.mid, **protocol)
    assert requested.task == task["task_id"] and "尚未取消" in requested.text
    assert current(lab.service, task["task_id"])[1]["status"] == "waiting_user"
    assert not lab.oa.writes


@pytest.mark.parametrize("text,quote", [("1", None), ("1", "status"), ("选第一项", "status"),
                                         ("停止1", "menu"), ("继续办理", "menu"), ("选第一项并办理", "menu")])
def test_private_navigation_only_claims_bound_selections(lab, chats, editor, monkeypatch, text, quote):
    protocol = navigation(lab, monkeypatch)
    displayed(lab)
    prior = chats("/status" if quote == "status" else "/agentbridge pending", **protocol)
    chats(text, reply=prior.mid if quote else None, model=True, **protocol)
    assert not lab.oa.writes


def test_private_navigation_stale_menu_does_not_select_a_new_target(lab, chats, editor, monkeypatch):
    protocol = navigation(lab, monkeypatch)
    displayed(lab)
    old = chats("/pending", **protocol)
    fresh = chats("/pending", **protocol)
    assert codes(old) != codes(fresh)
    answer = chats("1", reply=old.mid, **protocol)
    assert not answer.task and "失效" in answer.text and not lab.oa.writes
