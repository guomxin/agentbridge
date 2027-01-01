"""Batch 2 (M4 + M5 + M6) regression tests:
- M4: same-principal re-login preserves answered history while invalidating handles;
      24h media sweep preserves answered Q&A text while deleting bytes & blocking re-read;
      offline idle backup member keeps conversation available while rotated/contributing members still fence;
      multi-turn & tool-free turns survive unrelated grant updates.
- M5: Web-confirmed Telegram export files queue via workspace_media_v2 on NanoBot/Pi;
      /pending merges legacy taskMenu and native conversation_actions deduplicated by task_id;
      proposed memory defaults to audience='both';
      cross-host inspect_material reuse + Web confirm autoContinue flag for read-only actions.
- M6: OA single-workflow optional opinion prefill (19 approvals, excluded on meeting reply);
      18 pure read-only tools + bounded 16 KB yuque_document_read projection in _SNAPSHOTS;
      task-mode method_reference, noHistory preferred_method guard, explicit choice <=4KB auto-injection;
      Web plain-text upload parity (.csv/.txt/.md/.json/.yaml) and practical styled/numeric/200-row .xlsx.
"""
import base64
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from agentbridge.core import (
    conversation_media as media,
    conversation_memory as memory,
    conversation_skills as skills,
    conversation_tool_catalog as catalog,
    conversation_tool_prepare as prepare,
    conversation_tool_progress as progress,
    conversation_tool_proposal as proposal,
    conversation_tool_resources as resources,
    conversation_turns as turns,
    conversations as conv,
    workspace_media_delivery as media_delivery,
)
from agentbridge.core.store_transactions import store_transaction
from agentbridge.workspace.formatting import _validated_chat_attachments
from tests.support.native_tool_scenarios import OWNER
from tests.support.shared_media_samples import attachment, pdf
from tests.support.web_items import post, present
from tests.test_native_actions import _group
from tests.test_native_cross_endpoint import ROUTE, _checked, _finish, _hash, conversation  # noqa: F401
from tests.test_native_revalidation import ANSWER, NEEDED, OTHER, _change, _read, reads, shared  # noqa: F401
from tests.test_native_tool_oa import CONSENT, DETAIL, ITEM, SENT, _client, _ok


# ---------------------------------------------------------------------------
# M4: History visibility & handle lifecycle decoupling
# ---------------------------------------------------------------------------

def test_m4_same_principal_expiry_and_relogin_keep_history_while_rebind_hides(reads):
    _read(reads)
    service = reads.service
    item = service.sessions.find(user_subject=OWNER, system_id="smartlight")
    # 1. Cookie expires (even before user re-logs in): answered Q&A text remains visible.
    service.sessions.mark_expired(item["session_id"])
    assert ANSWER in reads.visible()
    # 2. Same user re-logs in: history stays visible and follow-up turn works end-to-end,
    #    while old handles (list_results) are strictly invalidated.
    service.sessions.activate(item["session_id"], observed_principal_ref=OWNER)
    assert ANSWER in reads.visible()
    op, view = reads.start("pi-web", "继续聊聊刚才的结论。")
    assert ANSWER in str(view["toolSession"]["history"])
    view, (listed,) = _group(op, view, ("list_results", {}))
    assert not listed["result"]["items"]
    _finish(op, view, "已总结。")
    assert "已总结。" in reads.visible()
    # 3. Admin rebinds downstream account to another person: history MUST hide immediately.
    service.sessions.rebind_expected_principal(
        item["session_id"], expected_principal_ref="other-person", reason="rebind test",
    )
    assert ANSWER not in reads.visible()


def test_m4_tool_free_and_multiturn_snapshot_survive_unrelated_grant_change(reads):
    # Turn 1: pure tool-free chat turn.
    op1, view1 = reads.start("pi-web", "你好，打个招呼。")
    _finish(op1, view1, "你好！有什么可以帮您？")
    # Turn 2: snapshot read turn (has historySources referencing Turn 1!).
    _read(reads)
    assert "你好！有什么可以帮您？" in reads.visible()
    assert ANSWER in reads.visible()
    # Admin adds an unrelated permission (grant revision increments).
    _change(reads, OTHER)
    # Both the tool-free turn AND Turn 2 (with historySources!) stay visible.
    visible = reads.visible()
    assert "你好！有什么可以帮您？" in visible
    assert ANSWER in visible
    # Revoking the actual used permission still hides Turn 2 immediately.
    _change(reads, NEEDED)
    assert ANSWER not in reads.visible()
    assert "你好！有什么可以帮您？" in reads.visible()


def test_m4_offline_idle_backup_endpoint_keeps_conversation_available(reads):
    with reads.store._connect() as db:
        cid = conv.cursor(db, OWNER)["active"]
        routes = conv.endpoints(db, OWNER)
    # Remove an idle endpoint that has never authored turns in cid (simulating offline backup host).
    idle_eid = "nanobot-telegram"
    assert idle_eid in routes
    reduced = {k: v for k, v in routes.items() if k != idle_eid}
    with reads.store._connect() as db:
        assert conv.available(db, cid, reduced) is True
        # Rotating an idle endpoint's generation (explicit re-pair/revocation) STILL fences.
        rotated = {**routes, idle_eid: {**routes[idle_eid], "generation": "repaired-gen"}}
        assert conv.available(db, cid, rotated) is False
    # After pi-web authors a turn, removing pi-web MUST fence the conversation.
    _read(reads)
    without_author = {k: v for k, v in routes.items() if k != "pi-web"}
    with reads.store._connect() as db:
        assert conv.available(db, cid, without_author) is False


# ---------------------------------------------------------------------------
# M5: Telegram file delivery, /pending merge, memory audience, cross-host images & autoContinue
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("host", ["nanobot", "openclaw", "pi"])
def test_m5_web_confirmed_export_queues_workspace_media_v2(conversation, monkeypatch, late, host):
    service, start, _ = conversation
    rules = [dict(r, autonomy=True, oa=True, files=True, links=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    sid = service.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref=OWNER)["session_id"]
    oa_session = service.sessions.activate(sid, observed_principal_ref=OWNER)

    def fake_invoke(**kw):
        args = kw["arguments"]
        report = dict(
            reportType=args.get("source", "person_search"),
            columns=[dict(key="name", label="姓名")],
            rows=[dict(name="张三")],
            metadata=dict(truncated=False),
        )
        result = service._materialize_addressbook_report(
            session=oa_session, arguments=args, report=report, task_id=None,
        )
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", fake_invoke)

    web, tg = host + "-web", host + "-telegram"
    with service.workspace._connect() as db:
        target = conv.endpoints(db, OWNER)[tg]
    binding = dict(endpoint_key=target["key"], token_id=target["credential"], _binding_hash="paired")
    scope = (host, target["instanceId"])
    monkeypatch.setattr(media_delivery, "endpoint_instances", lambda *a: {web: scope, tg: scope})
    monkeypatch.setattr(media_delivery.query, "pair", lambda *a: (binding, "pair-proof"))
    monkeypatch.setattr(media_delivery.query, "registered", lambda *a: True)
    monkeypatch.setattr(media_delivery, "permits_delivery", lambda *a: True)

    op, view = start(tg, "帮我导出张三的通讯录 CSV")
    view, (exp,) = _group(op, view, ("oa_addressbook_export", dict(source="person_search", query="张三")))
    assert exp["status"] == "confirmation_required"
    answer = "请到工作台确认导出通讯录。"
    assert op("finish", **_checked(op, view), answer=answer)["allowed"]
    proof = dict(answerHash=_hash(answer), presentationVersion=3)
    receipt = op("deliver", **proof)
    assert receipt["allowed"]
    assert op("present", **proof, displayHash=receipt["displayHash"], messageIds=[start.next_message()],
              complete=True, partCount=1)["allowed"]

    # Confirm on Web -> queues workspace_media_v2 delivery to originating Telegram endpoint!
    (_, button), = present(service, OWNER)
    res = post(service, OWNER, button, decision="confirm")
    assert res["state"] == "completed" and not res.get("autoContinue")

    jobs = media_delivery.claim(service, OWNER, host, scope[1], target["key"], target["credential"], 4, 30)
    assert len(jobs) == 1 and jobs[0]["deliveryMode"] == "workspace_media_v2"
    job = jobs[0]
    info = dict(subject=OWNER, host=host, instance=scope[1], endpoint_key=target["key"],
                token_id=target["credential"], pairing_ref=job["pairingRef"],
                delivery_id=job["deliveryId"], attempt_count=job["attemptCount"])
    issued = media_delivery.handle(service, **info, action="issue")
    assert issued["available"] is True
    assert issued["resource"]["mimeType"] == "text/csv"
    assert "张三" in base64.b64decode(issued["resource"]["contentBase64"]).decode("utf-8-sig")
    assert not media_delivery.handle(service, **info, action="ack", outcome="delivery_unknown")["recorded"]
    assert not media_delivery.handle(service, **info, action="ack", outcome="sent", receipt=9001)["recorded"]
    assert media_delivery.handle(service, **info, action="begin")["allowed"] is True
    if not late:
        # A missing linkage must not produce a partial success receipt.
        with store_transaction(service.workspace) as db:
            db.execute("UPDATE conversation_item_receipts SET file_id=NULL WHERE kind='file'")
        assert not media_delivery.handle(service, **info, action="ack", outcome="sent", receipt=9001)["recorded"]
        with store_transaction(service.workspace) as db:
            assert db.execute("SELECT state FROM workspace_media_deliveries").fetchone()[0] == "sending"
            assert db.execute("SELECT receipt FROM conversation_tool_files").fetchone()[0] is None
            db.execute("UPDATE conversation_item_receipts SET file_id=(SELECT id FROM conversation_tool_files) WHERE kind='file'")
    if late:
        from agentbridge.core import conversation_actions
        with store_transaction(service.workspace) as db:
            db.execute("UPDATE conversation_item_receipts SET expires=0 WHERE kind='file'")
            conversation_actions.expire(db, time.time())
            assert db.execute("SELECT state FROM conversation_item_receipts WHERE kind='file'").fetchone()[0] == "expired"
        assert media_delivery.handle(service, **info, action="ack", outcome="delivery_unknown")["recorded"]
    for _ in range(2):
        assert media_delivery.handle(service, **info, action="ack", outcome="sent", receipt=9001)["recorded"]
    assert not media_delivery.handle(service, **info, action="ack", outcome="sent", receipt=9002)["recorded"]
    assert not media_delivery.claim(service, OWNER, host, scope[1], target["key"], target["credential"], 4, 30)
    with service.workspace._connect() as db:
        assert db.execute("SELECT state, receipt FROM conversation_tool_files").fetchone()[:] == ("sent", "9001")
        assert db.execute("SELECT state, message_id FROM conversation_item_receipts WHERE kind='file'").fetchone()[:] == ("received", 9001)


def test_m5_memory_proposed_default_audience_is_both(conversation, monkeypatch):
    service, start, _ = conversation
    rules = [dict(r, autonomy=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    with store_transaction(service.workspace) as db:
        cid = conv.cursor(db, OWNER)["active"]
        rev = conv.cursor(db, OWNER)["revision"]
        memory.manage(db, OWNER, conv.endpoints(db, OWNER), dict(
            action="memory", operation="settings", conversationId=cid, expectedRevision=rev,
            memoryRevision=0, requestId=uuid4().hex, data=dict(reading=True, writing=True),
        ))
    op, view = start("pi-web", "请记住以后回复简短一些")
    view, (proposed,) = _group(op, view, ("propose_memory", dict(field="length", value="short")))
    assert proposed["status"] == "succeeded" and "待确认建议" in proposed["result"]["notice"]
    with service.workspace._connect() as db:
        audience = db.execute("SELECT audience FROM conversation_memory_items WHERE subject=?", (OWNER,)).fetchone()[0]
        assert audience == "both"


def test_m5_cross_host_inspect_material_and_web_auto_continue(conversation, monkeypatch):
    service, start, _ = conversation
    rules = [dict(r, autonomy=True, files=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    orig_call = turns.host_call

    def with_media(store, subject, token, host, action, data, *, service):
        if action == "open":
            data = dict(data, mediaCapability=dict(version=1, model=ROUTE["model"], images=True, protocol=ROUTE["protocol"]))
        return orig_call(store, subject, token, host, action, data, service=service)

    monkeypatch.setattr(turns, "host_call", with_media)
    doc = attachment(pdf("CROSS HOST MARKER 7788"))
    # Upload & propose on nanobot-telegram
    op, opened = start("nanobot-telegram", "请核对第 1 页编码", attachment=doc)
    step, (prop,) = _group(op, opened, ("inspect_material", dict(selections=[dict(slot=1, pages=[1])])))
    assert prop["status"] == "confirmation_required"
    answer = "请在工作台确认查看材料。"
    assert op("finish", **_checked(op, step), answer=answer)["allowed"]
    proof = dict(answerHash=_hash(answer), presentationVersion=3)
    receipt = op("deliver", **proof)
    assert receipt["allowed"]
    assert op("present", **proof, displayHash=receipt["displayHash"], messageIds=[start.next_message()],
              complete=True, partCount=1)["allowed"]
    # Confirm on Web -> response sets autoContinue=True!
    (_, button), = present(service, OWNER)
    decided = post(service, OWNER, button, decision="confirm")
    assert decided["state"] == "completed" and decided.get("autoContinue") is True
    # Consume on DIFFERENT host (pi-web) in the same conversation!
    from tests.support.web_items import summarize
    op, ordinary = start("pi-web", "继续")
    assert "materials" not in ordinary["toolSession"]
    _finish(op, ordinary, "请从原确认项整理。")
    op2, opened2 = summarize(service, OWNER, start, "pi-web")
    pages = opened2["toolSession"].get("materials")
    assert pages and "7788" in pages[0]["text"]
    _finish(op2, opened2, "已跨宿主读取 7788。")
    # Single-use: next turn receives no materials.
    _, opened3 = start("pi-web", "再看一次")
    assert "materials" not in opened3["toolSession"]


@pytest.mark.parametrize("relogin", [False, True])
def test_m5_web_confirm_oa_detail_sets_auto_continue(tmp_path, monkeypatch, relogin):
    from tests.support.native_actions import legacy_oa_offers
    legacy_oa_offers(monkeypatch)
    from tests import test_conversation_proposals as base
    from tests.support.native_tool_scenarios import workspace
    with workspace(tmp_path) as lab:
        client = _client(lab, monkeypatch)
        service = client.service
        monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True, oa=True, links=True)]))
        sid = service.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref=OWNER)["session_id"]
        service.sessions.activate(sid, observed_principal_ref=OWNER)
        client.open("查询已发事项详情" + CONSENT)
        with patch.object(service, "invoke", return_value=_ok(collection="sent", items=[ITEM])):
            listed, = client.call((SENT, {}))
            ref = dict(rowRef=listed["result"]["items"][0]["rowRef"])
            client.call((DETAIL, ref))
        client.finish("待确认查看详情。")
        (_, body), = present(service, OWNER)
        detail_raw = _ok(
            collection="sent",
            source_item=ITEM,
            detail=dict(
                title=ITEM["title"], text="正文内容", textTruncated=False,
                textLength=4, returnedTextLength=4, textOffset=0,
                field_count=0, opinion_count=0, attachment_count=0,
                fields=[], opinions=[], attachments=[],
            ),
        )
        with patch.object(service, "invoke", return_value=detail_raw):
            res = post(service, OWNER, body, decision="confirm")
        assert res["state"] == "completed" and res.get("autoContinue") is True
        (item, shown), = present(service, OWNER)
        if relogin:
            service.sessions.mark_expired(sid)
            service.sessions.activate(sid, observed_principal_ref=OWNER)
            client.open("看看已有结果")
            listed, = client.call(("list_results", {}))
            assert not listed["result"]["items"]
            return
        ctx = dict(shown["context"], reply=shown["ticket"], confirmedItem=[item["actionId"], item["revision"]])
        with patch.object(base, "_signed_web_view", return_value=ctx), patch.object(
                service, "invoke", side_effect=AssertionError("must not query again")):
            opened = client.open("整理刚确认的详情", turn_limits={"noFetch": True, "noSend": True})
            assert {x["name"] for x in opened["toolSession"]["tools"]} == {"list_results", "read_result"}
            system = opened["toolSession"]["system"]
            assert "顶层 originalQuestion" in system and "逐项完成原题" in system
            assert "查询已发事项详情" not in system
            client.check()
            assert not client.op("finish", **client.proof(), answer="未读即答")["allowed"]
            with store_transaction(service.workspace) as db:
                conv.stop_turns(db, "id=? AND state='running'", (opened["turnId"],))
            assert present(service, OWNER)[0][0]["canSummarize"]
            client.open("整理刚确认的详情", turn_limits={"noFetch": True, "noSend": True})
            listed, = client.call(("list_results", {}))
            entry, = listed["result"]["items"]
            assert entry["source"] == DETAIL
            body, = client.call(("read_result", {"resultRef": entry["resultRef"]}))
            assert "正文内容" in str(body) and "查询已发事项详情" in str(body)
            client.finish("已整理正文内容")
            assert not present(service, OWNER)[0][0].get("canSummarize")
            from agentbridge.workspace.stores import WorkspaceConflictError
            with pytest.raises(WorkspaceConflictError):
                client.open("整理刚确认的详情", turn_limits={"noFetch": True, "noSend": True})
        _change(client, OTHER)
        assert "待确认查看详情。" in client.view() and "已整理正文内容" in client.view()
        _change(client, OTHER, "oa.workflow.read")
        assert "已整理正文内容" not in client.view()


def test_m5_telegram_pending_merges_legacy_and_native_actions_deduplicated(conversation, monkeypatch):
    from agentbridge.core import conversation_actions as actions, conversation_commands as commands, conversation_tasks as tasks
    from agentbridge.core import conversation_task_choices as choices
    service, start, _ = conversation
    rules = [dict(r, autonomy=True, oa=True, files=True, links=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    sid = service.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref=OWNER)["session_id"]
    service.sessions.activate(sid, observed_principal_ref=OWNER)
    # Create a native waiting confirm action on a Telegram turn.
    op, view = start("nanobot-telegram", "帮我导出张三通讯录")
    view, (exp,) = _group(op, view, ("oa_addressbook_export", dict(source="person_search", query="张三")))
    assert exp["status"] == "confirmation_required"
    answer = "请确认导出。"
    assert op("finish", **_checked(op, view), answer=answer)["allowed"]
    proof = dict(answerHash=_hash(answer), presentationVersion=3)
    receipt = op("deliver", **proof)
    assert op("present", **proof, displayHash=receipt["displayHash"], messageIds=[start.next_message()],
              complete=True, partCount=1)["allowed"]

    with store_transaction(service.workspace) as db:
        cid = conv.cursor(db, OWNER)["active"]
        routes = conv.endpoints(db, OWNER)
        tg = routes["nanobot-telegram"]
        t_row = db.execute("SELECT * FROM conversation_turns WHERE conversation=? ORDER BY ticket DESC LIMIT 1", (cid,)).fetchone()
        existing_call_id = db.execute("SELECT call_id FROM conversation_tool_calls WHERE turn=? LIMIT 1", (t_row["id"],)).fetchone()[0]
        real_ep = db.execute("SELECT endpoint_id, agent_host FROM client_endpoints WHERE user_subject=? LIMIT 1", (OWNER,)).fetchone()
        dup_task, _ = service.tasks.ensure_task(
            user_subject=OWNER,
            agent_host=real_ep["agent_host"],
            host_task_key=f"test-dup:{uuid4().hex}",
            origin_endpoint_id=real_ep["endpoint_id"],
            active_conversation_ref="chat",
            title="旧待办项",
            connection=db,
        )
        dup_tid = dup_task["task_id"]
        # Insert a synthetic second waiting action with a task_id that collides with legacy task_menu.
        aid_dup = actions._new(db, dict(t_row), existing_call_id, "card", "waiting", "h-dup", item=9, expires=time.time() + 600)
        db.execute("UPDATE conversation_actions SET task_id=? WHERE action_id=?", (dup_tid, aid_dup))

    # Simulate legacy task_menu containing dup_tid, verifying merge keeps legacy menu AND appends unique native action!
    with store_transaction(service.workspace) as db:
        menu_turn_id = uuid4().hex
        db.execute(
            """INSERT INTO conversation_turns(id,subject,conversation,epoch,ticket,channel,host,instance,endpoint,
               request_key,run,state,prompt,answer,created,input_hash,deadline,snapshot,cursor_revision,dispatch)
               VALUES(?,?,?,1,99,'telegram','nanobot',?,?,?,'r99','running','/pending',NULL,?,'h',?,'s',1,NULL)""",
            (menu_turn_id, OWNER, cid, tg["instanceId"], tg["id"], "tg:99", time.time(), time.time() + 60),
        )
        # Seed a legacy turn + task_turn for dup_tid at ticket 50 so deduplication detects it.
        leg_tid = uuid4().hex
        db.execute(
            """INSERT INTO conversation_turns(id,subject,conversation,epoch,ticket,channel,host,instance,endpoint,
               request_key,run,state,prompt,answer,created,input_hash,deadline,snapshot,cursor_revision,dispatch)
               VALUES(?,?,?,1,50,'telegram','nanobot',?,?,?,'r50','answered','p','a',?,'h',?,'s',1,NULL)""",
            (leg_tid, OWNER, cid, tg["instanceId"], tg["id"], "tg:50", time.time(), time.time() + 60),
        )
        db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (leg_tid, dup_tid))
        db.execute(
            """INSERT INTO conversation_turn_contexts(turn,selected,selection,sources,version,options)
               VALUES(?,NULL,'none','[]','v1',?)""",
            (menu_turn_id, json.dumps({"taskMenu": {"entries": {"k1": [50, "v1"]}, "answer": "old"}})),
        )
        row_99 = dict(db.execute("SELECT * FROM conversation_turns WHERE id=?", (menu_turn_id,)).fetchone())
        row_99["context"] = {"selection": "none", "sources": [], "options": {}}
        row_99["context_protocol"] = 4
        row_99["tool_route"] = {"navigation": True, "autonomy": True}
        row_99["tool_request"] = ()

    monkeypatch.setattr(catalog, "select", lambda *a, **k: row_99["tool_route"])
    monkeypatch.setattr(conv, "approved_tool_route", lambda *a, **k: row_99["tool_route"])
    monkeypatch.setattr(catalog, "verify", lambda *a, **k: None)
    def legacy_menu(current_service, current_claim, family):
        assert current_service is service and current_claim.row["id"] == menu_turn_id and family == "task"
        return dict(
            reply="请选择本次要定位的事项（只定位，未办理）\n1. 旧待办项　选 1234",
            outcome="clarify", reason="task_menu", purpose="task",
        )

    monkeypatch.setattr(tasks, "route", lambda *a, **k: pytest.fail("unexpected prose routing"))
    monkeypatch.setattr(choices, "offer", legacy_menu)
    claim = SimpleNamespace(row=row_99, message="/pending", choice=None, preference=None)
    host = dict(agentHost="nanobot", hostInstanceId=tg["instanceId"], hostVersion="0.3.20")
    merged = commands.resolve(service.workspace, service, host, tg["credential"], claim, lambda: True)
    assert "1. 旧待办项　选 1234" in merged["reply"]
    assert "2. 导出" in merged["reply"] or "导出 OA 通讯录" in merged["reply"]
    assert "3." not in merged["reply"]  # dup_tid was deduplicated cleanly!
    with service.workspace._connect() as db:
        saved_answer_hash = db.execute(
            "SELECT json_extract(options,'$.taskMenu.answer') FROM conversation_turn_contexts WHERE turn=?",
            (menu_turn_id,),
        ).fetchone()[0]
        assert saved_answer_hash == conv.digest(merged["reply"])

    with store_transaction(service.workspace) as db:
        for i in range(10, 16):
            actions._new(db, dict(t_row), existing_call_id, "login", "waiting", "additional",
                         item=i, expires=time.time() + 600)
        raw = db.execute("SELECT options FROM conversation_turn_contexts WHERE turn=?", (menu_turn_id,)).fetchone()[0]
        older = commands._pending_page(db, service, row_99, merged, 2)
        assert "2. 旧待办项　选 1234" in older["reply"]
        assert json.loads(db.execute("SELECT options FROM conversation_turn_contexts WHERE turn=?",
                                    (menu_turn_id,)).fetchone()[0])["taskMenu"]["positions"] == [None, "k1", None]
        db.execute("UPDATE conversation_turn_contexts SET options=? WHERE turn=?", (raw, menu_turn_id))
        page = commands._pending_page(db, service, row_99, merged, 1)
        assert "待处理第2页" in page["reply"] and "选 1234" not in page["reply"]
        assert page["reply"].count("仅在原卡或工作台处理") == 5


# ---------------------------------------------------------------------------
# M6: OA opinion prefill, _SNAPSHOTS + bounded yuque doc, skills, Web text upload
# ---------------------------------------------------------------------------

def test_m6_oa_single_workflow_opinion_schema_and_prefill():
    for cap in prepare.SINGLES:
        key = prepare.KEYS[cap]
        spec = proposal._definition(key)
        props = spec["parameters"]["properties"]
        req = spec["parameters"]["required"]
        assert set(req) == {"listRef", "mode", "rowRef"}
        if cap == "oa.meeting.reply.prepare":
            assert "opinion" not in props
        else:
            assert props["opinion"] == {"type": "string", "minLength": 1, "maxLength": 1000}
            base = dict(listRef="a" * 32, rowRef="b" * 32, mode="prepare")
            proposal.validate(key, base)
            proposal.validate(key, {**base, "opinion": "已阅，同意。"})
            with pytest.raises(ValueError):
                proposal.validate(key, {**base, "opinion": "x" * 1001})


def test_m6_snapshots_expanded_and_yuque_document_read_bounded():
    expected_new = {
        "oa_addressbook_department_members", "oa_addressbook_group_list", "oa_addressbook_group_members",
        "oa_addressbook_organization_tree", "oa_addressbook_person_get", "oa_addressbook_person_search",
        "oa_addressbook_private_contact_get", "oa_addressbook_private_contact_search",
        "oa_certificate_search", "oa_template_list", "oa_observation_progress",
        "smartlight_rtu_leakage_alarm_list", "smartlight_rtu_leakage_analysis",
        "smartlight_off_hours_current_list", "smartlight_rtu_survey_records",
        "smartlight_lamp_survey_records", "smartlight_inspection_task_detail",
        "smartlight_alarm_remark_get", "yuque_document_read",
    }
    assert expected_new <= progress._SNAPSHOTS
    assert "database_execute" not in progress._SNAPSHOTS
    assert "oa_workflow_detail_get" not in progress._SNAPSHOTS
    huge = dict(status="succeeded", result=dict(
        document=dict(id="doc1", title="长文档"),
        content="正文" * 15000,
        structure=dict(kind="doc", linkCount=1, outline=[{"level": 1, "text": "第一章"}]),
    ))
    bounded = resources._bounded_projection("yuque_document_read", huge)
    assert bounded["result"].get("snapshotTruncated") is True
    assert len(catalog.encode(bounded)) <= resources._YUQUE_DOC_MAX_BYTES
    huge["result"]["structure"]["outline"] *= 1200
    large = resources._bounded_projection("yuque_document_read", huge)
    assert large["result"]["snapshotTruncated"]
    assert len(catalog.encode(large)) <= resources._YUQUE_DOC_MAX_BYTES
    huge["result"]["document"]["title"] *= 9000
    assert resources._bounded_projection("yuque_document_read", huge) is None
    grant = {"permissions": ["oa.addressbook.read", "oa.addressbook.private.read", "oa.leave.draft"]}
    assert resources._snapshot_permissions("oa_addressbook_group_list", {}, grant) == (
        "oa.addressbook.read", "oa.addressbook.private.read",
    )
    assert resources._snapshot_permissions("oa_addressbook_group_members", {"group_type": "private"}, grant) == (
        "oa.addressbook.private.read",
    )
    assert not resources._snapshot_permissions("oa_template_list", {}, grant)
    from agentbridge.core import conversation_tool_revalidation as auth
    required = resources._snapshot_permissions("oa_template_list", {}, grant, ["any:oa.leave.draft|oa.leave.submit"])
    assert auth._covers(grant["permissions"], required)
    assert auth._covers(["oa.leave.submit"], required)
    assert not auth._covers(["oa.business_trip.draft"], required)


def test_m6_skills_no_history_guard_and_task_mode_method_reference(tmp_path, monkeypatch):
    from tests.support.native_tool_scenarios import workspace
    with workspace(tmp_path) as lab:
        service = lab[0]
        entry = dict(id="oa-pending", name="OA待办", version="1.0.0", assigned=True, status="ready",
                     content_hash="hash-v1",
                     profiles=dict(single=dict(available=True, conversation_mode="task")),
                     settings=dict(source_id=""))
        monkeypatch.setattr(skills, "shared_catalog", lambda *_: dict(items=[entry]))
        claim = SimpleNamespace(
            row=dict(subject=OWNER, context=dict(options=dict(turnLimits=dict(noHistory=True)))),
            choice=dict(skill_id="oa-pending", version="1.0.0", profile="single"),
            preference=None,
        )
        note = skills.preferred_method(service, claim)
        assert "oa-pending@1.0.0" in note and "search_context" not in note and "禁历史" in note
        fake_binding = dict(binding_id="b1", snapshot=dict(manifest=dict(id="oa-pending", version="1.0.0")))
        fake_bundle = dict(content="# OA 待办办理方法\n先查询清单再准备核对卡。", loaded_resources=["SKILL.md"])
        monkeypatch.setattr(service.user_grants, "require_tool", lambda *a, **k: None)
        monkeypatch.setattr(skills, "_load", lambda *a, **k: (fake_binding, fake_bundle))
        monkeypatch.setattr(skills, "_mode", lambda *a, **k: "task")
        proof, guide = skills.method_reference(service, OWNER, "pi", "turn-1", "oa-pending", profile="single", version="1.0.0")
        assert proof["reference_only"] is True and proof["profile"] == "single"
        assert "OA 待办办理方法" in guide["content"]


def test_m6_web_plaintext_upload_parity():
    csv_b64 = base64.b64encode("设备编码,状态\nRT-01,正常\n".encode("utf-8")).decode("ascii")
    txt_b64 = base64.b64encode("巡检说明：一切正常\n".encode("utf-8")).decode("ascii")
    docs = [
        dict(mimeType="text/csv", fileName="devices.csv", content=csv_b64),
        dict(mimeType="text/plain", fileName="notes.txt", content=txt_b64),
    ]
    with pytest.raises(ValueError):
        _validated_chat_attachments(docs, shared=True, webp=False)
    normalized = _validated_chat_attachments(docs, shared=True, webp=True)
    assert [d["type"] for d in normalized] == ["document", "document"]
    assert [d["fileName"] for d in normalized] == ["devices.csv", "notes.txt"]
    spoof = [dict(mimeType="text/plain", fileName="fake.txt", content=base64.b64encode(b"%PDF-1.4\n").decode("ascii"))]
    with pytest.raises(ValueError):
        _validated_chat_attachments(spoof, shared=True, webp=True)
    prepared = media.prepare(normalized)
    assert len(prepared) == 2 and prepared[0]["content_type"] == "text/csv"


def test_live_fix_dispatch_pipeline_checks_webp_allowed_for_text_csv_and_materials_notes_current_upload(
    conversation, monkeypatch
):
    from agentbridge.workspace.dispatch_pipeline import WorkspaceDispatchMixin

    service, start, _ = conversation
    rules = [dict(r, autonomy=True, files=True, links=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    with store_transaction(service.workspace) as db:
        cid = conv.cursor(db, OWNER)["active"]
        routes = conv.endpoints(db, OWNER)
        web = routes["pi-web"]
        assert media.webp_allowed(db, OWNER, web) is True
    csv_b64 = base64.b64encode("日期,数量\n2026-12-29,5\n".encode("utf-8")).decode("ascii")
    # Verify dispatch_pipeline triggers webp_allowed lookup for text/csv (not just xlsx/webp).
    captured = {}
    pipe = WorkspaceDispatchMixin.__new__(WorkspaceDispatchMixin)
    pipe.gateway = object()
    pipe.host_routes = {}
    pipe.service = service
    pipe.store = service.workspace
    monkeypatch.setattr(service.workspace, "accept_chat_request", lambda **kw: (captured.update(kw) or ({"dispatch_id": "d1", "instance_id": web["instanceId"]}, False)))
    monkeypatch.setattr(pipe, "_ensure_dispatch_worker", lambda *a, **k: None)
    monkeypatch.setattr(pipe, "_stream_host_dispatch", lambda **kw: iter(()))
    monkeypatch.setattr("agentbridge.core.conversation_heads.enabled", lambda *a, **k: True)
    account = dict(account_id="acc1", user_subject=OWNER, session_id="s1")
    list(pipe.send_chat_stream(
        account,
        message="",
        idempotency_key="csv-live-fix",
        attachments=[dict(mimeType="text/csv", fileName="metrics.csv", content=csv_b64)],
        instance_id=web["instanceId"],
        conversation=dict(id=cid),
    ))
    assert captured["attachments"][0]["mimeType"] == "text/csv"
    assert captured["attachments"][0]["type"] == "document"

    # Also verify materials.present adds current-turn upload guidance only on the uploading turn.
    raw = "日期,数量\n2026-12-29,5\n".encode("utf-8")
    csv_doc = dict(mimeType="text/csv", fileName="metrics.csv", content=base64.b64encode(raw).decode("ascii"))
    op, view = start("pi-web", "上传共享附件", attachment=csv_doc)
    assert "本轮附件已成功保存到本会话" in view["toolSession"]["system"]
    assert "勿声称无法上传" in view["toolSession"]["system"]
    ans = "已收到 metrics.csv。"
    _finish(op, view, ans)
    # Subsequent turn without a new upload should NOT repeat the current-turn upload hint.
    _, view2 = start("pi-web", "继续")
    assert "本轮附件已成功保存到本会话" not in view2["toolSession"]["system"]


def test_oa_template_history_tracks_the_displayed_template_across_permission_alternatives(tmp_path, monkeypatch):
    from tests.support.native_tool_scenarios import workspace, mark_rendered
    from agentbridge.adapters.seeyon_leave import LEAVE_TEMPLATE_ID, LEAVE_FORM_APP_ID
    with workspace(tmp_path) as lab:
        client = _client(lab, monkeypatch)
        _change(client)
        service = client.service
        monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True, oa=True, links=True)]))
        sid = service.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref=OWNER)["session_id"]
        service.sessions.activate(sid, observed_principal_ref=OWNER)
        client.open("查可用模板")
        item = dict(title="假期", template_id=LEAVE_TEMPLATE_ID, form_app_id=LEAVE_FORM_APP_ID)
        with patch.object(service, "invoke", return_value=_ok(items=[item])):
            result, = client.call(("oa_template_list", {}))
            assert "假期" in str(result)
        client.finish("有假期模板。")
        mark_rendered(client)
        _change(client, "oa.business_trip.draft", "oa.leave.draft")
        assert "有假期模板。" in client.view()
        _change(client, "oa.leave.draft", "oa.leave.submit")
        assert "有假期模板。" not in client.view()
        _change(client)
        assert "有假期模板。" not in client.view()


def test_pending_older_tasks_survive_thirty_newer_ineligible_entries(conversation, monkeypatch):
    from agentbridge.core import conversation_commands as commands, conversation_task_choices as choices

    service, _, _ = conversation
    row = dict(subject=OWNER, conversation="example", epoch=1, id="menu", ticket=50, created=time.time(),
               context={"seen": []})
    with store_transaction(service.workspace) as db:
        for n in range(1, 40):
            tid = str(n)
            db.execute("""INSERT INTO conversation_turns(id,subject,conversation,epoch,ticket,channel,host,instance,
                endpoint,request_key,run,state,prompt,answer,created,input_hash,deadline,snapshot,cursor_revision)
                VALUES(?,?,'example',1,?,'telegram','nanobot','i','tg',?,?,'answered','p','a',?,'h',1,'s',1)""",
                (tid, OWNER, n, tid, tid, n))
            db.execute("INSERT INTO conversation_turn_contexts(turn,sources,options,completed) VALUES(?,'[]','{}',1)", (tid,))
            db.execute("INSERT INTO conversation_decisions(turn,reply_hash) VALUES(?,'reply')", (tid,))
            db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (tid, tid))
            db.execute("""INSERT INTO conversation_business_tasks(task_id,subject,conversation,epoch,code,kind,endpoint,host,instance)
                VALUES(?,?,'example',1,?,'controlled','tg','nanobot','i')""", (tid, OWNER, tid))

        def source(db, service, row, ticket):
            status = "outcome_unknown" if ticket == 1 else "waiting_user" if 3 <= ticket <= 6 else "succeeded"
            return dict(taskId=str(ticket), title=f"事项{ticket}", kind="controlled",
                        status=status, canRestore=ticket == 2), "v"

        monkeypatch.setattr(choices, "_source", source)
        menu = dict(entries={str(n): [n, "v"] for n in range(6, 1, -1)})
        db.execute("INSERT INTO conversation_turn_contexts(turn,sources,options) VALUES('menu','[]',?)",
                   (json.dumps({"taskMenu": menu}),))
        result = dict(reply="请选择" + "".join(f"\n{i}. 事项{7-i}" for i in range(1, 6)))
        page = commands._pending_page(db, service, row, result, 2)
        assert "共 6 项" in page["reply"] and "事项1" in page["reply"] and "选 " in page["reply"]
        saved = json.loads(db.execute("SELECT options FROM conversation_turn_contexts WHERE turn='menu'").fetchone()[0])
        assert list(saved["taskMenu"]["entries"].values()) == [[1, "v"]]
