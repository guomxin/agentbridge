from datetime import timedelta
import pytest
from agentbridge.core import actionable_results as actions
from tests.test_conversation_cards import lab, shared_oa, paired, chats  # noqa: F401
from tests.test_conversation_cards import displayed, view, approve, execution, QUERY, OWNER
from tests.test_conversation_task_choices import codes


@pytest.mark.parametrize("chat", ["web", "telegram"])
def test_one_fresh_one_expired(lab, shared_oa, chats, chat):
    _, first = shared_oa(QUERY)
    with lab.service.tasks._connect() as db:
        db.execute(
            "UPDATE operations SET finished_at=? WHERE operation_id=(SELECT operation FROM conversation_pending WHERE task=?)",
            ((actions._now() - timedelta(minutes=11)).isoformat(), first),
        )
    _, second = shared_oa(QUERY)
    displayed(lab)
    assert first != second
    if chat == "web":
        a, t = shared_oa("办理第1项")
        assert t and t != second
    else:
        m = chats("办理第1项")
        assert m.task and m.task != second
    assert not lab.oa.writes


@pytest.mark.parametrize("profile", ["business_settlement", "missed_punch"])
def test_tg_terminal(lab, shared_oa, chats, paired, profile):
    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("synthetic-test", profile=profile)
    claim, call, endpoint = paired
    chats(QUERY)
    tid = chats("办理第1项待办").task
    (item,) = claim()
    issued = call(item, "issue")["interaction"]["presentation"]
    assert call(item, "begin")["allowed"]
    approve(lab, tid, issued["endpointId"])
    execution.cycle(lab.service)
    with lab.service.tasks._connect() as db:
        assert (
            db.execute("SELECT status FROM agent_tasks WHERE task_id=?", (tid,)).fetchone()[0] == "succeeded"
        )
        assert (
            db.execute(
                "SELECT count(*) FROM task_events WHERE task_id=? AND event_type='task.operation.succeeded'",
                (tid,),
            ).fetchone()[0]
            == 1
        )
        assert not db.execute(
            "SELECT 1 FROM task_events WHERE task_id=? AND event_type='task.completed'", (tid,)
        ).fetchone()
        assert db.execute(
            "SELECT 1 FROM telegram_notification_deliveries WHERE task_id=? AND kind='public_status'", (tid,)
        ).fetchone()
    (receipt,) = claim()
    text = call(receipt, "issue")["publicText"]
    assert ("业务结算单" if profile == "business_settlement" else "补签申请") in text
    assert "办理成功" in text and "原清单第 1 项" in text
    assert len(lab.oa.writes) == 1


def test_completed_disabled_and_exact_duplicates_not_replayed(lab, shared_oa):
    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("synthetic-row", profile="business_settlement")
    shared_oa(QUERY)
    _, tid = shared_oa("办理第1项待办")
    approve(lab, tid)
    execution.cycle(lab.service)
    current = view(lab)["messages"]
    assert current[-1]["task"]["status"] == "succeeded"
    assert current[1]["oaRows"]["rows"][0].get("reason")
    msg, other = shared_oa(current[1]["oaRows"]["prefix"] + " 第 1 项待办")
    assert tid == other and "未重复" in msg and len(lab.oa.writes) == 1


@pytest.mark.parametrize("scenario", ["same", "removed", "reorder", "incomplete", "changed"])
def test_recheck_original_ids(lab, shared_oa, monkeypatch, scenario):
    lab.oa.data["affairs"].clear()
    for name in ("synthetic-first", "synthetic-second", "synthetic-third"):
        lab.oa.add_affair(name, profile="business_settlement")
    _, first = shared_oa(QUERY)
    with lab.service.tasks._connect() as db:
        db.execute(
            "UPDATE operations SET finished_at=? WHERE operation_id=(SELECT operation FROM conversation_pending WHERE task=?)",
            ((actions._now() - timedelta(minutes=38)).isoformat(), first),
        )
        _, original = actions._source(
            db,
            OWNER,
            first,
            db.execute("select operation from conversation_pending where task=?", (first,)).fetchone()[0],
            fresh=False,
        )
    target = original["items"][1]["affair_id"]
    if scenario == "removed":
        del lab.oa.data["affairs"][target]
    elif scenario == "reorder":
        del lab.oa.data["affairs"][original["items"][0]["affair_id"]]
    calls = []
    invoke = lab.service.invoke

    def read(**kw):
        calls.append(kw["capability_name"])
        result = invoke(**kw)
        if scenario in ("incomplete", "changed") and kw["capability_name"] == "oa.workflow.pending.list":
            import json

            data = result["result"]
            if scenario == "incomplete":
                data["coverage"]["status"] = "partial"
            else:
                data["items"][1]["title"] = "changed"
            with lab.service.tasks._connect() as db:
                db.execute(
                    "UPDATE operations SET result_json=? WHERE operation_id=?",
                    (json.dumps(data), result["operationId"]),
                )
        return result

    monkeypatch.setattr(lab.service, "invoke", read)
    a, t = shared_oa("办理第2项")
    assert calls.count("oa.workflow.pending.list") == 1
    if scenario in ("same", "reorder"):
        assert t and lab.service.tasks.get_task(t, user_subject=OWNER)["summary"]["command"]["affairIds"] == [
            target
        ], a
    else:
        assert not t and len(calls) == 1
    assert not lab.oa.writes


@pytest.mark.parametrize("method", ["quote", "number", "two_lists", "other_text", "revoked"])
def test_private_chat_origin(lab, shared_oa, chats, method):
    from agentbridge.core import conversations as conv

    first = chats(QUERY)
    with lab.service.tasks._connect() as db:
        routes = conv.endpoints(db, OWNER)
        eid = next(e for e, r in routes.items() if r.get("routeRef") == "one")
        other = conv.create(db, OWNER, "Other", routes, [eid])
        assert conv.cursor(db, OWNER, eid)["active"] == other
        if method == "revoked":
            db.execute(
                "UPDATE conversation_members SET generation='obsolete' WHERE conversation=? AND endpoint=?",
                (lab.cid, eid),
            )
    if method == "two_lists":
        chats(QUERY)
    result = chats(
        "选择清单" if method == "other_text" else "办理第2项",
        reply=first.mid if method in ("quote", "revoked") else None,
    )
    with lab.service.tasks._connect() as db:
        active = conv.cursor(db, OWNER, eid)["active"]
    if method in ("quote", "number"):
        assert result.task and active == other
        assert (
            lab.service.tasks.get_task(result.task, user_subject=OWNER)["summary"]["command"]["sourceTaskId"]
            == first.task
        )
    else:
        assert active == other and not result.task
    assert not lab.oa.writes


@pytest.mark.parametrize("chat", ["web", "telegram"])
def test_partial_list_only_notifies_and_never_reuses_the_previous_query(lab, shared_oa, chats, chat):
    from agentbridge.core import conversation_heads, conversations

    with lab.service.tasks._connect() as db:
        conversation_heads.activate(db, OWNER, conversations.endpoints(db, OWNER))
    original = chats(QUERY)
    assert original.task
    lab.oa.arm("pending_partial")
    if chat == "web":
        answer, task = shared_oa(QUERY)
        displayed(lab)
    else:
        result = chats(QUERY)
        answer, task = result.text, result.task
    assert not task and "未能核实完整" in answer and "重新发送" in answer and "第 1 项" not in answer
    last = view(lab)["messages"][-1]
    assert last["text"] == answer and not last.get("task") and not last.get("oaRows")
    lab.oa.arm(None)
    retry = chats("办理第 1 项待办")
    assert not retry.task and "未办理" in retry.text and "查询" in retry.text, retry.text
    for text in ("办理第 1 项待办", "办理最近清单第 1 项待办", "办理考勤确认单"):
        assert not chats(text, "two").task
    assert not chats("办理第 1 项待办", reply=original.mid).task
    assert not shared_oa("办理第1项")[1]
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_pending WHERE profile!='query'").fetchone()
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
    fresh = chats(QUERY)
    assert fresh.task and fresh.task != original.task
    selected = chats("办理第 1 项待办")
    assert selected.task
    assert lab.service.tasks.get_task(selected.task, user_subject=OWNER)["summary"]["command"]["sourceTaskId"] == fresh.task
    assert not lab.oa.writes


@pytest.mark.parametrize("mode", ["explicit", "expired", "during", "telegram", "revoked", "valid", "partial"])
def test_shared_login(lab, shared_oa, chats, paired, mode, monkeypatch):
    from agentbridge.core.workspace_oa_login import reconcile

    svc = lab.service
    session = svc.sessions.find(user_subject=OWNER, system_id="oa")

    def expire():
        svc.sessions.mark_expired(session["session_id"])

    if mode == "during":
        invoke = svc.invoke

        def during(**kw):
            monkeypatch.setattr(svc, "invoke", invoke)
            expire()
            return invoke(**kw)

        monkeypatch.setattr(svc, "invoke", during)
    elif mode != "valid":
        expire()
    if mode in ("telegram", "partial"):
        result = chats(QUERY)
        text, tid = result.text, result.task
    else:
        text, tid = shared_oa("登录 OA" if mode in ("explicit", "valid") else QUERY)
    assert tid and "登录" in text and "http" not in text, text
    task = svc.tasks.get_task(tid, user_subject=OWNER)
    if mode == "valid":
        assert task["status"] == "succeeded"
        return
    assert task["status"] == "waiting_user", text
    assert view(lab)["messages"][-1]["task"]["card"]["action"] == "open"
    (item,) = paired[0]()
    assert item["notificationKind"] == "trusted_interaction"
    card = paired[1](item, "issue")["interaction"]["presentation"]
    assert bool(card.get("url")) and bool(card.get("endpointId"))
    assert paired[1](item, "begin")["allowed"]
    rec = svc.interactions.get(task["current_interaction_id"], user_subject=OWNER)
    ident = rec["resume_spec"]["challengeId"]
    csrf = svc.challenges.issue_csrf(ident)
    svc.challenges.claim(ident, csrf_token=csrf, csrf_cookie=csrf)
    principal = session["expected_principal_ref"]
    svc.sessions.activate(session["session_id"], observed_principal_ref=principal)
    svc.challenges.complete(ident, result={"principal": principal})
    if mode == "partial":
        lab.oa.arm("pending_partial")
    if mode == "revoked":
        with svc.tasks._connect() as db:
            db.execute(
                "UPDATE conversation_members SET generation='revoked' WHERE conversation=?", (lab.cid,)
            )
    reconcile(svc, None)
    reconcile(svc, None)
    task = svc.tasks.get_task(tid, user_subject=OWNER)
    assert task["status"] == ("failed" if mode == "revoked" else "succeeded"), task["status"]
    with svc.tasks._connect() as db:
        assert db.execute(
            "SELECT count(*) FROM operations WHERE user_subject=? AND capability_name='oa.workflow.pending.list' AND status='succeeded'",
            (OWNER,),
        ).fetchone()[0] == int(mode not in ("explicit", "revoked"))
    if mode == "explicit":
        assert view(lab)["messages"][-1]["task"]["card"]["label"] == "OA 登录成功"
    if mode == "partial":
        msg = view(lab)["messages"][-1]
        assert "登录已验证" in msg["text"] and "未能核实完整" in msg["text"]
        assert not msg.get("oaRows") and not msg.get("task")
        assert "未能核实完整" in _receive_text(lab, paired[2], 110)
        assert not shared_oa("办理第1项待办")[1]
    elif mode not in ("revoked", "explicit"):
        msg = view(lab)["messages"][-1]
        assert msg.get("oaRows") and "OA 待办清单" in msg["text"]
        if mode == "telegram":
            assert "OA 待办清单" in _receive_text(lab, paired[2], 110)
        reply, other = shared_oa("办理第1项待办")
        assert other and other != tid, reply
    assert not lab.oa.writes


def _receive_text(lab, endpoint, receipt):
    from agentbridge.core import workspace_text_delivery as text, conversations as conv

    with lab.service.tasks._connect() as db:
        token = conv.endpoints(db, OWNER)[lab.account["endpoint_id"]]["credential"]
    (item,) = text.claim(lab.service, OWNER, "openclaw", "openclaw-gateway", endpoint, token, 10, 30)

    def perform(action, **fields):
        return text.handle(
            lab.service,
            subject=OWNER,
            host="openclaw",
            instance="openclaw-gateway",
            endpoint_key=endpoint,
            token_id=token,
            pairing_ref=item["pairingRef"],
            delivery_id=item["deliveryId"],
            attempt_count=item["attemptCount"],
            action=action,
            **fields,
        )

    message = perform("issue")["publicText"]
    assert perform("begin")["allowed"]
    assert perform("ack", outcome="sent", receipt=receipt)["recorded"]
    return message


@pytest.mark.parametrize("kind", ["quoted", "number"])
def test_web_mirrored_list_to_other_chat(lab, shared_oa, paired, chats, kind):
    from agentbridge.core import conversations as conv

    with lab.service.tasks._connect() as db:
        routes = conv.endpoints(db, OWNER)
        eid = next(e for e, r in routes.items() if r.get("routeRef") == "one")
        other = conv.create(db, OWNER, "Other", routes, [eid])
        db.execute("UPDATE conversation_directory SET sync='results' WHERE conversation=?", (lab.cid,))
    _, source = shared_oa(QUERY)
    assert "OA 待办清单" in _receive_text(lab, paired[2], 90)
    with lab.service.tasks._connect() as db:
        assert conv.cursor(db, OWNER, eid)["active"] == other
    result = chats("办理第1项", reply=90 if kind == "quoted" else None)
    assert (
        result.task
        and lab.service.tasks.get_task(result.task, user_subject=OWNER)["summary"]["command"]["sourceTaskId"]
        == source
    )
    with lab.service.tasks._connect() as db:
        assert conv.cursor(db, OWNER, eid)["active"] == other
    assert not lab.oa.writes


def test_web_can_use_number_with_pending_tg_choice(lab, shared_oa, chats):
    shared_oa(QUERY)
    displayed(lab)
    assert codes(chats("选择清单"))
    answer, tid = shared_oa("办理第1项")
    assert tid and not lab.oa.writes, answer


@pytest.mark.parametrize(
    "text,expected",
    [
        ("登录OA", "oa"),
        ("请帮我登录泰华", "taihua"),
        ("重新登录语雀", "yuque"),
        ("登录照明系统", "smartlight"),
        ("不要登录OA", None),
        ("登录OA然后提交", None),
        ("帮我登录OA账号xx", None),
    ],
)
def test_closed_login_intents(text, expected):
    from agentbridge.core import conversation_login

    assert conversation_login.intent(text) == expected


@pytest.mark.parametrize("used", [True, False])
def test_closed_private_list_does_not_mask_new_web_list(lab, shared_oa, chats, used):
    from agentbridge.core import conversations as conv

    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("synthetic-old", profile="business_settlement")
    with lab.service.tasks._connect() as db:
        routes = conv.endpoints(db, OWNER)
        eid = next(e for e, r in routes.items() if r.get("routeRef") == "one")
        conv.create(db, OWNER, "Older", routes, [eid])
    old = chats(QUERY)
    assert old.task
    if used:
        first = chats("办理第1项")
        assert first.task
        from tests.test_conversation_lifecycle import current

        from agentbridge.core.store_transactions import store_transaction

        task, _, sid = current(lab.service, first.task)
        with store_transaction(lab.service.tasks) as db:
            lab.service.field_submissions.supersede(sid, user_subject=OWNER, pending_only=True, connection=db)
            lab.service.tasks.cancel_task(
                task_id=first.task,
                user_subject=OWNER,
                reason="user_canceled_unsubmitted_task",
                causation_ref=task["current_interaction_id"],
                connection=db,
            )
    with lab.service.tasks._connect() as db:
        conv.point(db, OWNER, eid, lab.cid)
    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("synthetic-current", profile="missed_punch")
    _, source = shared_oa(QUERY)
    displayed(lab)
    result = chats("办理第1项")
    if used:
        assert result.task, result.text
        task = lab.service.tasks.get_task(result.task, user_subject=OWNER)
        assert task["summary"]["command"]["sourceTaskId"] == source
    else:
        assert not result.task and "清单" in result.text
    assert not lab.oa.writes


def test_business_names_are_closed_and_cover_catalog():
    from agentbridge.adapters.seeyon_pending_batch import PENDING_BATCH_TYPES
    from agentbridge.core.conversation_oa_selection import WORKFLOW_NAMES, scope_request, selection

    assert set(WORKFLOW_NAMES) == set(PENDING_BATCH_TYPES)
    for workflow, name in WORKFLOW_NAMES.items():
        for text in ("办理所有的" + name, "请帮我处理" + name, "把" + name + "都办理"):
            assert scope_request(text).workflow == workflow
            assert selection(text) is None
        assert not scope_request("不要办理" + name)
        assert not scope_request("办理" + name + "并提交")
    for name in ("报销单", "差旅报销单", "差旅费报销单"):
        assert scope_request("办理" + name).workflow == "travel_expense"


@pytest.mark.parametrize("quote", [False, True])
def test_settlement_continuity(lab, shared_oa, paired, chats, quote):
    from agentbridge.core import conversations as conv

    lab.oa.data["affairs"].clear()
    for n, profile in enumerate(("business_settlement", "missed_punch", "business_settlement")):
        lab.oa.add_affair(f"synthetic-{n}", profile=profile)
    with lab.service.tasks._connect() as db:
        routes = conv.endpoints(db, OWNER)
        eid = next(e for e, r in routes.items() if r.get("routeRef") == "one")
        other = conv.create(db, OWNER, "Other", routes, [eid])
        before = conv.cursor(db, OWNER, eid)
        db.execute("UPDATE conversation_directory SET sync='results' WHERE conversation=?", (lab.cid,))
    _, original = shared_oa(QUERY)
    _receive_text(lab, paired[2], 90)
    preview = chats("办理所有的业务结算单", reply=90 if quote else None)
    assert "匹配 2 项" in preview.text and "1、3" in preview.text, preview.text
    result = chats("办理候选 第 1、3 项待办", reply=preview.mid if quote else None)
    assert result.task and result.task != original, result.text
    command = lab.service.tasks.get_task(result.task, user_subject=OWNER)["summary"]["command"]
    assert command["sourceTaskId"] == original and len(command["selectedItems"]) == 2
    assert len(paired[0]()) == 1
    follow = chats("继续办理")
    assert follow.task == result.task, follow.text
    chats("选择清单")
    with lab.service.tasks._connect() as db:
        assert conv.cursor(db, OWNER, eid) == before
        assert db.execute("SELECT conversation FROM conversation_turns ORDER BY ticket DESC LIMIT 1").fetchone()[0] == other
    assert not lab.oa.writes


@pytest.mark.parametrize("fault", ["none", "identity", "event", "grant", "tamper"])
def test_same_account_history_is_never_authority(lab, shared_oa, fault):
    from agentbridge.core import conversation_pending
    from tests.authorization_fixtures import grant_permissions

    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("synthetic-history", profile="business_settlement")
    _, query = shared_oa(QUERY)
    displayed(lab)
    old = view(lab)["messages"][-1]["oaRows"]["prefix"]
    _, tid = shared_oa("办理第1项")
    approve(lab, tid)
    execution.cycle(lab.service)
    service = lab.service
    sessions = service.sessions
    session = sessions.find(user_subject=OWNER, system_id="oa")
    sid = session["session_id"]
    sessions.mark_expired(sid)
    assert not view(lab)["messages"]
    sessions.mark_awaiting_login(sid)
    sessions.activate(sid, observed_principal_ref=session["expected_principal_ref"])
    with service.tasks._connect() as db:
        if fault == "identity":
            db.execute("UPDATE sessions SET expected_principal_ref='other',downstream_principal_ref='other' WHERE session_id=?", (sid,))
        if fault == "event":
            db.execute("DELETE FROM session_events WHERE session_id=?", (sid,))
        if fault == "grant":
            grants = service.user_grants
            original = grants.get(OWNER)["permissions"]
            grant_permissions(grants, OWNER, [])
            grant_permissions(grants, OWNER, original)
        if fault == "tamper":
            db.execute("UPDATE conversation_pending SET authority='untrusted'")
        for task in (query, tid):
            assert not conversation_pending.permitted(service, db, OWNER, task)
    after = view(lab)
    assert not after["context"]["seen"]
    if fault == "none":
        listing, receipt = after["messages"]
        assert "历史清单" in listing["text"] and "勾选" not in listing["text"]
        assert "业务结算单" in receipt["text"] and "办理成功" in receipt["text"]
        for message in (listing, receipt):
            assert message["readOnlyHistory"] and "task" not in message and "oaRows" not in message
        assert not shared_oa(old + " 第 1 项待办")[1]
    else:
        assert not after["messages"]
    assert len(lab.oa.writes) == 1


@pytest.mark.parametrize("scenario", ["unchanged", "added", "removed", "after_preview", "expired_login"])
def test_named_scope_revalidates_snapshot(lab, shared_oa, scenario):
    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("synthetic-match", profile="business_settlement")
    _, original = shared_oa(QUERY)
    displayed(lab)
    with lab.service.tasks._connect() as db:
        db.execute(
            "UPDATE operations SET finished_at=? WHERE operation_id=(SELECT operation FROM conversation_pending WHERE task=?)",
            ((actions._now() - timedelta(minutes=35)).isoformat(), original),
        )
    if scenario == "expired_login":
        sessions = lab.service.sessions
        sessions.mark_expired(sessions.find(user_subject=OWNER, system_id="oa")["session_id"])
    elif scenario == "added":
        lab.oa.add_affair("another-match", profile="business_settlement")
    elif scenario == "removed":
        del lab.oa.data["affairs"]["synthetic-match"]
    text, _ = shared_oa("办理所有的业务结算单")
    if scenario in ("added", "removed"):
        assert "办理候选" not in text and "变化" in text, text
    elif scenario == "expired_login":
        assert "登录" in text and view(lab)["messages"][-1]["task"]["kind"] == "login"
    else:
        assert "匹配 1 项" in text, text
        candidate = view(lab)["messages"][-1]["oaRows"]["prefix"]
        displayed(lab)
        if scenario == "after_preview":
            del lab.oa.data["affairs"]["synthetic-match"]
        _, tid = shared_oa(candidate + " 第 1 项待办")
        assert bool(tid) == (scenario == "unchanged")
    assert not lab.oa.writes


@pytest.mark.parametrize("first_message", [False, True])
def test_web_locates_presented_origin_without_importing_its_authority(lab, shared_oa, monkeypatch, first_message):
    from agentbridge.core import conversations as conv

    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("synthetic-first", profile="business_settlement")
    _, task = shared_oa(QUERY)
    displayed(lab)
    original = lab.cid
    eid = lab.account["endpoint_id"]
    with lab.service.tasks._connect() as db:
        routes = conv.endpoints(db, OWNER)
        lab.cid = conv.create(db, OWNER, "Other", routes, [eid])
        for surface in (eid, "web"):
            conv.point(db, OWNER, surface, lab.cid)
    if first_message:
        from agentbridge.core import conversation_turns
        enqueue = conversation_turns._enqueue

        def first(*args, **kwargs):
            return enqueue(*args, **dict(kwargs, context=None))

        monkeypatch.setattr(conversation_turns, "_enqueue", first)
    else:
        assert not shared_oa("办理补签单")[1]
        assert "businessOrigins" not in view(lab)["messages"][-1]
    answer, tid = shared_oa("办理所有的业务结算单")
    current = view(lab)
    assert not tid and current["activeId"] == lab.cid, answer
    hint = current["messages"][-1]
    assert [entry["id"] for entry in hint["businessOrigins"]] == [original]
    assert task not in str(hint) and "oaRows" not in hint
    with lab.service.tasks._connect() as db:
        db.execute("UPDATE conversation_directory SET archived=1 WHERE conversation=?", (original,))
    assert "businessOrigins" not in view(lab)["messages"][-1]
    assert not lab.oa.writes


def test_borrowed_card_stops_on_manual_switch(lab, shared_oa, paired, chats):
    from agentbridge.core import conversations as conv

    chats(QUERY)
    with lab.service.tasks._connect() as db:
        routes = conv.endpoints(db, OWNER)
        eid = next(e for e, route in routes.items() if route.get("routeRef") == "one")
        other = conv.create(db, OWNER, "Other", routes, [eid])
    task = chats("办理第 1 项").task
    assert task
    (card,) = paired[0]()
    assert paired[1](card, "issue")["interaction"]["presentation"]["endpointId"] == eid
    with lab.service.tasks._connect() as db:
        conv.point(db, OWNER, eid, None)
        conv.point(db, OWNER, eid, other)
    assert not paired[1](card, "begin")["allowed"]
    assert not lab.oa.writes


def test_current_rendered_scope_outranks_previous_private_delivery(lab, shared_oa, chats):
    from agentbridge.core import conversations as conv

    lab.oa.data["affairs"].clear()
    lab.oa.add_affair("synthetic-first", profile="missed_punch")
    before = chats(QUERY)
    web = lab.account["endpoint_id"]
    with lab.service.tasks._connect() as db:
        routes = conv.endpoints(db, OWNER)
        eid = next(e for e, route in routes.items() if route.get("routeRef") == "one")
        lab.cid = conv.create(db, OWNER, "Another list", routes, [eid, web])
        for surface in (web, "web"):
            conv.point(db, OWNER, surface, lab.cid)
    lab.oa.add_affair("synthetic-second", profile="missed_punch")
    _, latest = shared_oa(QUERY)
    displayed(lab)
    result = chats("处理上面的所有补签申请")
    assert result.task == latest and latest != before.task and "匹配 2 项" in result.text, result.text
    assert not chats("办理所有补签单").task
    assert not lab.oa.writes


def test_failed_oa_query_sets_boundary_and_closes_task(lab, shared_oa, chats, monkeypatch):
    from agentbridge.core import conversation_heads, conversations

    with lab.service.tasks._connect() as db:
        conversation_heads.activate(db, OWNER, conversations.endpoints(db, OWNER))
    original = chats(QUERY)
    assert original.task
    real_invoke = lab.service.invoke

    def timed_out(**kwargs):
        if kwargs.get("capability_name") == "oa.workflow.pending.list":
            return {"status": "failed", "error": {"code": "OA_TIMEOUT", "message": "timeout"}}
        return real_invoke(**kwargs)

    monkeypatch.setattr(lab.service, "invoke", timed_out)
    failed = chats(QUERY)
    assert not failed.task and "未取得完整待办清单" in failed.text
    with lab.service.tasks._connect() as db:
        failed_row = db.execute(
            """SELECT p.task, p.code, p.operation, a.status,
                      (SELECT count(*) FROM conversation_task_turns l WHERE l.turn=p.turn AND l.task_id=p.task) AS links
               FROM conversation_pending p JOIN agent_tasks a ON a.task_id=p.task
               WHERE p.subject=? AND p.profile='query' AND p.task!=?""",
            (OWNER, original.task),
        ).fetchone()
        assert failed_row is not None
        assert failed_row["code"] is None and failed_row["operation"] is None
        assert failed_row["status"] == "failed" and failed_row["links"] == 0
    monkeypatch.setattr(lab.service, "invoke", real_invoke)
    blocked = chats("办理第 1 项待办")
    assert not blocked.task and "查询" in blocked.text
    assert not chats("办理第 1 项待办", reply=original.mid).task
    assert not lab.oa.writes


@pytest.fixture
def reordered_unified_lists(lab, shared_oa, chats):
    from agentbridge.core import conversation_heads, conversations

    with lab.service.tasks._connect() as db:
        conversation_heads.activate(db, OWNER, conversations.endpoints(db, OWNER))
    affairs = lab.oa.data["affairs"]
    affairs.clear()
    lab.oa.add_affair("synthetic-settlement", profile="business_settlement")
    lab.oa.add_affair("synthetic-punch", profile="missed_punch")
    lab.oa.add_affair("synthetic-leave", profile="leave")
    original = chats(QUERY)
    # The Telegram window still shows the first list when the Web query
    # swaps rows 1 and 2 and drops the only leave request.
    del affairs["synthetic-leave"]
    affairs["synthetic-settlement"] = affairs.pop("synthetic-settlement")
    lab.oa.persist()
    _, latest = shared_oa(QUERY)
    displayed(lab)
    assert original.task and latest and original.task != latest
    return original, latest


@pytest.mark.parametrize("origin", ["web", "telegram", "telegram_reply", "web_row"])
def test_unified_ordinal_uses_latest_query_unless_quoted(lab, shared_oa, chats, reordered_unified_lists, origin):
    original, latest = reordered_unified_lists
    quoted = origin in ("telegram_reply", "web_row")
    if origin == "web_row":
        first = next(m for m in view(lab)["messages"] if m.get("oaRows"))
        answer, task_id = shared_oa(first["oaRows"]["prefix"] + " 第 1 项待办")
    elif origin == "web":
        answer, task_id = shared_oa("办理第 1 项待办")
    else:
        result = chats("办理第 1 项待办", reply=original.mid if quoted else None)
        answer, task_id = result.text, result.task
    assert task_id, answer
    task = lab.service.tasks.get_task(task_id, user_subject=OWNER)
    command = task["summary"]["command"]
    assert task["status"] == "waiting_user"
    assert command["sourceTaskId"] == (original.task if quoted else latest)
    assert command["affairIds"] == ["synthetic-settlement" if quoted else "synthetic-punch"]
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
    assert not lab.oa.writes


def test_unified_workflow_preview_keeps_latest_row_number(lab, chats, reordered_unified_lists):
    _, latest = reordered_unified_lists
    preview = chats("办理所有的业务结算单")
    assert preview.task == latest and "匹配 1 项" in preview.text and "第 2 项" in preview.text, preview.text
    assert not lab.oa.writes


@pytest.mark.parametrize(
    "request_text,expected",
    [("办理所有的请假申请", "没有符合条件"), ("办理第 3 项待办", "只能选择")],
)
def test_unified_missing_workflow_or_row_never_falls_back(
    lab, shared_oa, reordered_unified_lists, request_text, expected
):
    answer, task_id = shared_oa(request_text)
    assert not task_id and expected in answer, answer
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_candidates").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_pending WHERE profile!='query'").fetchone()
    assert not lab.oa.writes


def test_unified_new_conversation_list_ignores_stale_list_on_other_bot(lab, shared_oa, chats):
    from agentbridge.core import conversation_heads, conversations

    with lab.service.tasks._connect() as db:
        routes = conversations.endpoints(db, OWNER)
        conversation_heads.activate(db, OWNER, routes)
        eid_two = next(e for e, r in routes.items() if r.get("routeRef") == "two")
        db.execute("INSERT OR IGNORE INTO conversation_members VALUES(?,?,?)",
                   (lab.cid, eid_two, routes[eid_two]["generation"]))
    # Bot "one" receives an open list in conversation A.
    first = chats(QUERY)
    assert first.task
    # Switch unified head to conversation B (includes web + both bots).
    with lab.service.tasks._connect() as db:
        routes = conversations.endpoints(db, OWNER)
        conv_b = conversations.create(db, OWNER, "New Topic", routes, list(routes), activate_private=False)
        head = conversation_heads.cursor(db, OWNER, "web")
        prepared = conversation_heads.prepare(db, OWNER, "web", "switch-b", head["revision"], {"to": conv_b})
        conversation_heads.move(db, prepared, conv_b, "select")
    lab.cid = conv_b
    # Conversation B gets a list on Web (not mirrored on bot "one").
    _, list_b = shared_oa(QUERY)
    displayed(lab)
    assert list_b and list_b != first.task
    # In unified mode, unquoted ordinal on bot "one" targets Conv B's active list
    # without being blocked by an older list from Conv A.
    prepared_turn = chats("办理第 1 项待办")
    assert prepared_turn.task, prepared_turn.text
    assert lab.service.tasks.get_task(prepared_turn.task, user_subject=OWNER)["summary"]["command"]["sourceTaskId"] == list_b
    assert not lab.oa.writes


def test_unified_unsupported_workflow_prepare_surfaces_reason_releases_claim_and_avoids_duplicate_deadlock(
    lab, shared_oa, chats, monkeypatch
):
    from agentbridge.core import conversation_heads, conversations

    with lab.service.tasks._connect() as db:
        routes = conversations.endpoints(db, OWNER)
        conversation_heads.activate(db, OWNER, routes)
    _, list_task = shared_oa(QUERY)
    displayed(lab)
    assert list_task

    real_invoke = lab.service.invoke

    def fake_invoke(*args, **kwargs):
        cap = kwargs.get("capability_name") or (args[1] if len(args) > 1 else "")
        if str(cap).endswith(".prepare"):
            task_id = kwargs.get("task_id")
            if task_id:
                lab.service.fail_host_task(
                    user_subject=OWNER,
                    task_id=task_id,
                    error_code="WORKFLOW_NOT_SUPPORTED",
                    message="The pending workflow exposes fields outside the registered profile.",
                    causation_ref=kwargs.get("request_id") or "unsupported",
                )
            return {
                "status": "failed",
                "operationId": "op-unsupported-test",
                "error": {
                    "code": "WORKFLOW_NOT_SUPPORTED",
                    "message": "The pending workflow exposes fields outside the registered profile.",
                },
                "result": None,
            }
        return real_invoke(*args, **kwargs)

    monkeypatch.setattr(lab.service, "invoke", fake_invoke)

    first = chats("办理第 1 项待办")
    assert "暂不支持自动办理" in first.text and "OA 人工处理" in first.text, first.text
    assert "查看原任务" not in first.text
    with lab.service.tasks._connect() as db:
        reason1 = db.execute(
            "SELECT json_extract(options,'$.decision.reason') FROM conversation_turn_contexts WHERE turn=?",
            (first.turn,),
        ).fetchone()[0]
        assert reason1 == "pending_unsupported"
        # Dead target claim for the failed prepare must be released immediately.
        dead_claims = db.execute(
            """SELECT count(*) FROM business_target_claims c
               JOIN agent_tasks t ON t.task_id=c.owner
               WHERE c.consumed IS NULL AND t.status='failed'"""
        ).fetchone()[0]
        assert dead_claims == 0
        task_count_after_first = db.execute("SELECT count(*) FROM agent_tasks").fetchone()[0]

    # Repeat attempt on the same list must ALSO report unsupported workflow cleanly,
    # never falsely claiming "已有办理任务，请从原任务继续", and without spawning a second failed task.
    second = chats("办理第 1 项待办")
    assert "暂不支持自动办理" in second.text and "OA 人工处理" in second.text, second.text
    assert "已有办理任务" not in second.text and "原任务继续" not in second.text
    with lab.service.tasks._connect() as db:
        reason2 = db.execute(
            "SELECT json_extract(options,'$.decision.reason') FROM conversation_turn_contexts WHERE turn=?",
            (second.turn,),
        ).fetchone()[0]
        assert reason2 == "pending_unsupported"
        assert db.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == task_count_after_first
        assert db.execute("SELECT count(*) FROM business_target_claims WHERE consumed IS NULL").fetchone()[0] == 0

    # Cross-endpoint attempt (Web after Telegram) on the same list must ALSO report
    # unsupported workflow cleanly via _source_preparations without duplicate tasks.
    web_reply, web_task = shared_oa("办理第 1 项待办")
    assert web_task is None
    assert "暂不支持自动办理" in web_reply and "OA 人工处理" in web_reply, web_reply
    assert "已有办理任务" not in web_reply and "原任务继续" not in web_reply
    with lab.service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == task_count_after_first
        assert db.execute("SELECT count(*) FROM business_target_claims WHERE consumed IS NULL").fetchone()[0] == 0
    assert not lab.oa.writes


def test_clean_failed_prepare_releases_claim_and_allows_retry_while_unknown_keeps_lock(
    lab, shared_oa, chats, monkeypatch
):
    from agentbridge.core import business_target_claims, conversation_heads, conversations

    with lab.service.tasks._connect() as db:
        routes = conversations.endpoints(db, OWNER)
        conversation_heads.activate(db, OWNER, routes)
    _, list_task = shared_oa(QUERY)
    displayed(lab)
    assert list_task

    real_invoke = lab.service.invoke
    fail_once = {"remaining": 1}

    def flaky_invoke(*args, **kwargs):
        cap = kwargs.get("capability_name") or (args[1] if len(args) > 1 else "")
        if str(cap).endswith(".prepare") and fail_once["remaining"] > 0:
            fail_once["remaining"] -= 1
            task_id = kwargs.get("task_id")
            if task_id:
                lab.service.fail_host_task(
                    user_subject=OWNER,
                    task_id=task_id,
                    error_code="TRANSIENT_UPSTREAM_TIMEOUT",
                    message="temporary timeout before card creation",
                    causation_ref=kwargs.get("request_id") or "flaky",
                )
            return {
                "status": "failed",
                "operationId": "op-transient-test",
                "error": {"code": "TRANSIENT_UPSTREAM_TIMEOUT", "message": "temporary timeout"},
                "result": None,
            }
        return real_invoke(*args, **kwargs)

    monkeypatch.setattr(lab.service, "invoke", flaky_invoke)

    first = chats("办理第 1 项待办")
    assert "未完成" in first.text and "未提交" in first.text
    with lab.service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM business_target_claims WHERE consumed IS NULL").fetchone()[0] == 0

    # Retrying after a clean pre-card transient failure succeeds instead of hitting pending_duplicate.
    retry = chats("办理第 1 项待办")
    assert retry.task and "发起核对" in retry.text, retry.text
    assert not lab.oa.writes

    # Guard check: release_dead_owner NEVER deletes a claim if the task has an unknown operation.
    with lab.service.tasks._connect() as db:
        op_id = db.execute(
            "SELECT operation_id FROM task_operations WHERE task_id=? AND user_subject=? LIMIT 1",
            (retry.task, OWNER),
        ).fetchone()[0]
        db.execute("UPDATE agent_tasks SET status='failed' WHERE task_id=?", (retry.task,))
        db.execute("UPDATE operations SET status='unknown' WHERE operation_id=?", (op_id,))
        # Ensure an unconsumed claim exists for retry.task and confirm release_dead_owner refuses to release it.
        db.execute(
            "INSERT OR REPLACE INTO business_target_claims(target,owner) VALUES('t-unknown-guard',?)",
            (retry.task,),
        )
        assert business_target_claims.release_dead_owner(db, OWNER, retry.task) == 0
        assert db.execute(
            "SELECT 1 FROM business_target_claims WHERE target='t-unknown-guard' AND owner=?",
            (retry.task,),
        ).fetchone() is not None
