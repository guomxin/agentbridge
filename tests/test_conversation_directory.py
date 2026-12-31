from tests.test_conversation_openclaw import gateway
import pytest

from agentbridge.core import conversations as conv, conversation_directory as directory
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.test_conversation_oa_selection import OWNER, lab, shared_oa
from tests.test_native_cross_endpoint import ENDS, conversation
from tests.test_native_multisource import (
    ALARM, OA, OWNER as NATIVE_OWNER, PERMISSIONS, _finish, _group, _result, grant_permissions, shared,
)


def invoke(lab, action="directory", **kwargs):
    return conv.workspace(
        lab.service.workspace, lab.account, dict(desktop=1, action=action, **kwargs), service=lab.service
    )


@pytest.fixture
def named_chat(shared, monkeypatch):
    service, start, _ = shared
    with service.workspace._connect() as db:
        db.execute("UPDATE conversation_directory SET source='placeholder'")
        db.execute("UPDATE conversations SET title='新对话'")
    monkeypatch.setattr(service, "invoke", lambda **kw: dict(status="succeeded", result=_result(kw["capability_name"])))
    return service, start


def _directory(service, action="directory", **args):
    with service.workspace._connect() as db:
        routes = conv.endpoints(db, NATIVE_OWNER)
        return directory.handle(db, NATIVE_OWNER, routes, dict(desktop=1, action=action, **args), service)


def _visible_title(service):
    from agentbridge.core import conversation_memory, conversation_turns
    item = _directory(service)["items"][0]
    with service.workspace._connect() as db:
        routes = conv.endpoints(db, NATIVE_OWNER)
        view = conv.view(db, NATIVE_OWNER, routes, service=service)
        assert item["title"] == view["activeDirectory"]["title"] == view["conversations"][0]["title"]
        memory = conversation_memory.describe(db, NATIVE_OWNER, item["id"], service=service)
        assert memory["conversations"][item["id"]] == item["title"]
        menu = conversation_turns._command(db, NATIVE_OWNER, routes, "pi-telegram", "/threads", 101, service)
        assert item["title"] + "  /use " in menu
    return item


def test_title_clock_uses_shanghai():
    assert directory.topic(None, 0) == "新对话 · 01月01日 08:00"


@pytest.mark.parametrize(("collection", "label"), [("done", "已办"), ("sent", "已发"), ("tracked", "跟踪")])
def test_only_first_substantive_read_after_greeting_or_failure_names_chat(named_chat, monkeypatch, collection, label):
    service, start = named_chat
    op, opened = start("pi-telegram", "你好")
    _finish(op, opened, "你好！")
    first = _visible_title(service)
    assert first["title"].startswith("新对话 · ")
    op, opened = start("nanobot-web", "查询")
    view, (result,) = _group(op, opened, ("oa_workflow_sent_list", dict(
        start_date="2026-12-15", end_date="2026-12-01")))
    assert result["status"] == "invalid_arguments"
    _finish(op, view, "日期错误。")
    assert _visible_title(service)["titleRevision"] == first["titleRevision"]
    with monkeypatch.context() as patch:
        patch.setattr(service, "invoke", lambda **kw: dict(status="succeeded", result=dict(collection=collection, items=[])))
        op, opened = start("nanobot-web", "重新查询")
        view, (result,) = _group(op, opened, ("oa_workflow_" + collection + "_list", {}))
        assert result["status"] == "succeeded"
        _finish(op, view, "已查询。")
    item = _visible_title(service)
    assert item["title"].startswith("OA " + label + " · ")
    assert item["titleRevision"] == first["titleRevision"] + 1
    op, opened = start("pi-telegram", "再查另一个系统")
    view, _ = _group(op, opened, (ALARM, {}))
    _finish(op, view, "已查询。")
    assert _visible_title(service)["title"] == item["title"]


def test_legacy_auto_title_is_not_reclassified(named_chat):
    service, start = named_chat
    op, opened = start("pi-telegram", "你好")
    _finish(op, opened, "你好！")
    with service.workspace._connect() as db:
        db.execute("UPDATE conversation_turn_contexts SET options=json_remove(options,'$.titleSource')")
        db.execute("UPDATE conversations SET title='旧会话名'")
    op, opened = start("nanobot-web", "新的问题")
    view, _ = _group(op, opened, (OA, {}))
    _finish(op, view, "查完了。")
    assert _visible_title(service)["title"] == "旧会话名"


def test_history_query_names_chat_after_confirmation_only(named_chat, monkeypatch):
    from tests.support.web_items import present, post
    service, start = named_chat
    monkeypatch.setattr(service, "invoke", lambda **kw: dict(status="succeeded", result=dict(collection="sent", items=[])))
    op, opened = start("nanobot-web", "查询历史")
    view, (result,) = _group(op, opened, ("oa_workflow_history_query", dict(
        collection="sent", temporal=dict(kind="previous_calendar_month"))))
    assert result["status"] == "confirmation_required"
    _finish(op, view, "请先确认。")
    assert _visible_title(service)["title"].startswith("新对话 · ")
    _, body = next((item, body) for item, body in present(service, NATIVE_OWNER) if item["kind"] == "confirm")
    assert post(service, NATIVE_OWNER, body, decision="confirm")["state"] == "completed"
    assert _visible_title(service)["title"].startswith("OA 历史 · ")


def test_telegram_select_checks_title_permissions_again_after_menu(named_chat):
    import time
    service, start = named_chat
    op, opened = start("pi-telegram", "查询")
    view, _ = _group(op, opened, (OA, {}))
    _finish(op, view, "已查询。")
    with service.workspace._connect() as db:
        endpoint = conv.endpoints(db, NATIVE_OWNER)["pi-telegram"]["key"]

    def command(text):
        return op("receive", requestKey=f"tg:{endpoint[9:]}:{start.next_message()}", kind="command",
                  command=text, headProtocol=1, receivedAt=int(time.time()) + 2)["reason"]

    menu = command("/threads")
    assert "OA 待办" in menu
    code = menu.split("/use ")[1].splitlines()[0]
    grant_permissions(service.user_grants, NATIVE_OWNER, set(PERMISSIONS) - {"oa.workflow.read"})
    result = command("/use " + code)
    assert "新对话 · " in result and "OA 待办" not in result


@pytest.mark.parametrize("endpoint", ENDS)
def test_automatic_name_uses_verified_read_only_and_rechecks_title_search(named_chat, endpoint):
    service, start = named_chat
    op, opened = start(endpoint, "请查一下，不要修改文稿，不要查询工作日志")
    view, _ = _group(op, opened, (OA, {}))
    assert not _directory(service, query="OA 待办")["items"]
    _finish(op, view, "设备巡检，共一项。")
    item = _visible_title(service)
    assert item["source"] == "auto" and item["title"].startswith("OA 待办 · ")
    assert len(item["title"]) <= 20
    assert _directory(service, query="OA 待办")["items"][0]["ticket"] is None
    with service.workspace._connect() as db:
        assert db.execute("SELECT title FROM conversations").fetchone()[0].startswith("新对话 · ")
    grant_permissions(service.user_grants, NATIVE_OWNER, set(PERMISSIONS) - {"oa.workflow.read"})
    assert _visible_title(service)["title"].startswith("新对话 · ")
    assert not _directory(service, query="OA 待办")["items"]


@pytest.mark.parametrize("order", [(OA, ALARM), (ALARM, OA)])
def test_cross_system_name_requires_both_sources_after_snapshots_expire(named_chat, order):
    service, start = named_chat
    op, opened = start("nanobot-web", "分开列出两组，不修改文稿")
    view, _ = _group(op, opened, *((key, {}) for key in order))
    _finish(op, view, "已核对两组。")
    with service.workspace._connect() as db:
        db.execute("DELETE FROM conversation_result_versions")
        db.execute("DELETE FROM conversation_tool_resume")
    item = _visible_title(service)
    assert item["title"].startswith("跨系统查询 · ")
    grant_permissions(service.user_grants, NATIVE_OWNER, set(PERMISSIONS) - {"smartlight.alarm.read"})
    assert _visible_title(service)["title"].startswith("新对话 · ")
    assert not _directory(service, query="跨系统查询")["items"]


def test_rename_wins_late_answer_and_automatic_suggestion_is_rechecked(named_chat):
    service, start = named_chat
    op, opened = start("pi-telegram", "查一下")
    view, _ = _group(op, opened, (ALARM, {}))
    before = _directory(service)["items"][0]
    _directory(service, "rename", **{**before, "title": "我的核对事项"})
    _finish(op, view, "核对完成。")
    saved = _visible_title(service)
    assert (saved["source"], saved["title"]) == ("manual", "我的核对事项")
    name = _directory(service, "suggest", **saved)["title"]
    assert name.startswith("智慧照明 · ")
    with pytest.raises(WorkspaceConflictError):
        _directory(service, "rename", **{**before, "auto": True, "title": name})
    grant_permissions(service.user_grants, NATIVE_OWNER, set(PERMISSIONS) - {"smartlight.alarm.read"})
    with pytest.raises(WorkspaceConflictError):
        _directory(service, "rename", **{**saved, "auto": True, "title": name})
    assert _visible_title(service)["title"] == "我的核对事项"


def test_first_stopped_read_does_not_name_later_chat_and_manual_restore_is_safe(named_chat):
    service, start = named_chat
    op, opened = start("pi-telegram", "先查这个")
    view, _ = _group(op, opened, (OA, {}))
    assert op("stop", turnId=view["turnId"], snapshotId=view["snapshotId"])["allowed"]
    op, opened = start("pi-web", "改查这个")
    view, _ = _group(op, opened, (ALARM, {}))
    _finish(op, view, "查完了。")
    item = _visible_title(service)
    assert item["title"].startswith("智慧照明 · ")
    _directory(service, "rename", **{**item, "title": "手动"})
    manual = _visible_title(service)
    proposed = _directory(service, "suggest", **manual)["title"]
    assert proposed == item["title"]
    _directory(service, "rename", **{**manual, "title": proposed, "auto": True})
    assert _visible_title(service)["title"] == proposed
    with service.workspace._connect() as db:
        assert db.execute("SELECT title FROM conversations").fetchone()[0].startswith("新对话 · ")


def test_history_free_turn_has_no_business_title(named_chat):
    service, start = named_chat
    op, opened = start("pi-telegram", "查一下", turn_limits={"noHistory": True})
    view, _ = _group(op, opened, (ALARM, {}))
    _finish(op, view, "核对完成。")
    assert _visible_title(service)["title"].startswith("新对话 · ")


def test_mirror_rechecks_visible_title_and_never_freezes_business_label(named_chat, monkeypatch):
    from agentbridge.core import conversation_mirrors as mirrors
    service, start = named_chat
    with service.workspace._connect() as db:
        db.execute("UPDATE conversation_directory SET sync='results'")
    monkeypatch.setattr(mirrors.query, "_pin_destination", lambda *a: True)
    op, opened = start("pi-web", "核对")
    view, _ = _group(op, opened, (ALARM, {}))
    _finish(op, view, "核对完成。")
    with service.workspace._connect() as db:
        tid = view["turnId"]
        source = mirrors._source(db, tid)
        assert source["label"].startswith("新对话 · ")
        row = dict(db.execute("SELECT * FROM workspace_text_deliveries WHERE question_id=? AND kind='assistant'",
                              (tid,)).fetchone())
        row.update(subject=NATIVE_OWNER, endpoint_id=source["destination"], instance=source["instance"],
                   host=source["host"], source=source["endpoint"])
        assert mirrors.current(service, db, row).startswith("「智慧照明 · ")
        monkeypatch.setenv("AGENTBRIDGE_CONTEXT_DISABLED", "auto-title")
        assert mirrors.current(service, db, row).startswith("「新对话 · ")


def test_clear_discards_automatic_source_and_stale_suggestions(named_chat):
    from uuid import uuid4
    service, start = named_chat
    op, opened = start("openclaw-web", "核对")
    view, _ = _group(op, opened, (ALARM, {}))
    _finish(op, view, "核对完成。")
    item = _visible_title(service)
    assert item["title"].startswith("智慧照明 · ")
    with service.workspace._connect() as db:
        routes = conv.endpoints(db, NATIVE_OWNER)
        conv.handle_web(db, NATIVE_OWNER, None, None, routes, dict(
            action="clear", conversationId=item["id"], epoch=item["epoch"], requestKey=uuid4().hex,
            expectedRevision=conv.cursor(db, NATIVE_OWNER)["revision"]), service=service)
        assert not db.execute("SELECT 1 FROM conversation_turn_contexts WHERE turn=?", (view["turnId"],)).fetchone()
        directory.name_first(db, item["id"], NATIVE_OWNER, item["epoch"], answered=view["turnId"])
    assert _visible_title(service)["title"] == "新对话"
    with pytest.raises(WorkspaceConflictError):
        _directory(service, "rename", **item, auto=True)


def test_migrate_idempotent_and_directory(lab, shared_oa, monkeypatch):
    with lab.service.tasks._connect() as db:
        routes = conv.endpoints(db, OWNER)
        db.execute("DELETE FROM conversation_directory")
        for _ in range(49):
            conv.create(db, OWNER, "shared", routes, list(routes))
        for _ in range(2):
            conv.initialize(db)
        assert db.execute("SELECT count(*) FROM conversation_directory").fetchone()[0] == 50
        assert not db.execute("SELECT 1 FROM conversation_turns").fetchone()
    revision = conv.workspace(lab.service.workspace, lab.account)["revision"]
    rows = [item for i in (0, 20, 40) for item in invoke(lab, offset=i)["items"]]
    assert len(set(r["id"] for r in rows)) == 50
    assert all(r["source"] == "manual" and r["sync"] == "off" for r in rows)
    invoke(lab, "pin", items=[rows[-1]], value=True)
    assert invoke(lab)["items"][0]["id"] == lab.cid
    with pytest.raises(WorkspaceConflictError):
        invoke(lab, "archive", items=[rows[0], rows[-1]], value=True, requestKey="stale", expectedRevision=revision)
    assert not invoke(lab, archived=True)["items"]
    invoke(lab, "archive", items=rows[:3], value=True, requestKey="archive", expectedRevision=revision)
    invoke(lab, "archive", items=invoke(lab, archived=True)["items"], value=False,
           requestKey="restore", expectedRevision=revision)
    assert not invoke(lab, archived=True)["items"]
    monkeypatch.setenv("AGENTBRIDGE_CONTEXT_DISABLED", "directory")
    with pytest.raises(WorkspaceConflictError):
        invoke(lab)
    assert len(conv.workspace(lab.service.workspace, lab.account)["conversations"]) == 50


def test_names_and_scope(lab, shared_oa):
    row = invoke(lab)["items"][0]
    invoke(lab, "rename", **{**row, "title": "  会议笔记  "})
    with pytest.raises(WorkspaceConflictError):
        invoke(lab, "rename", **{**row, "title": "旧页面"})
    shared_oa("查询我的 OA 待办")
    with lab.service.tasks._connect() as db:
        directory.name_first(db, lab.cid, OWNER, 1)
    assert not invoke(lab, query="待办")["items"]
    row = invoke(lab, query="会议")["items"][0]
    assert row["title"] == "会议笔记"
    name = invoke(lab, "suggest", **row)["title"]
    assert name.startswith("新对话 · ")
    invoke(lab, "rename", **{**row, "title": name}, auto=True)
    assert invoke(lab)["items"][0]["source"] == "auto"
    with lab.service.tasks._connect() as db:
        assert not directory.directory(db, "other", conv.endpoints(db, OWNER), {}, None)["items"]
        conv.endpoints(db, OWNER)[lab.account["endpoint_id"]]["generation"] = "new"
    assert not invoke(lab)["items"]


@pytest.mark.parametrize(
    ("bad", "expected"),
    [
        (" ", "不能为空"),
        ("a" * 49, "最多 48 个字符"),
        ("ab\n", "换行或不可见控制字符"),
        ("\u202ex", "换行或不可见控制字符"),
        ("www.example.org", "网址链接或 @ 符号"),
        ("https://example.org", "网址链接或 @ 符号"),
        ("alice@example", "网址链接或 @ 符号"),
        ("我的密码", "敏感词"),
        ("测试 token", "敏感词"),
        ("20261223", "纯 8 位数字"),
        ("OA待办20260230", "7 位及以上连续数字"),
        ("OA待办20260229", "7 位及以上连续数字"),
        ("OA待办19991231", "7 位及以上连续数字"),
        ("单号1234567", "7 位及以上连续数字"),
        ("联系13800138000", "7 位及以上连续数字"),
        ("OA待办202612230", "7 位及以上连续数字"),
        ("账号:admin", "疑似账号凭据"),
        ("确认码 123456", "疑似账号凭据"),
    ],
)
def test_title(bad, expected):
    with pytest.raises(ValueError, match=expected):
        directory.title(bad)
    assert directory.topic("帮我解释一下量子力学", 0) == directory.topic("待办和工作日志", 0)
    assert directory.topic("我的密码", 0).startswith("新对话")


@pytest.mark.parametrize(
    "good",
    [
        "OA待办20261223",
        "20261223 OA 待办",
        "20240229 闰日汇报",
        "20261223-20261224 周报",
        "2026-12-23",
    ],
)
def test_title_allows_calendar_dates_with_text(good):
    assert directory.title(f"  {good}  ") == good


def test_first_message_is_atomic_and_does_not_switch_private(gateway):
    service, account, _, view = gateway
    store = service.workspace
    args = dict(
        account_id=account["account_id"],
        user_subject=account["user_subject"],
        message="请帮我解释一下量子力学",
        idempotency_key="first",
        attachments=[],
        tasks=service.tasks,
        attachment_store=service.timeline_attachments,
        media_base_url=service.trusted_card_base_url,
        conversation=dict(
            create=dict(endpointIds=[e["id"] for e in view["endpoints"]]), revision=view["revision"]
        ),
    )
    with pytest.raises(ValueError):
        store.accept_chat_request(**{**args, "message": " "})
    assert len(conv.workspace(store, account)["conversations"]) == 1
    dispatch, reused = store.accept_chat_request(**args)
    assert not reused
    assert store.accept_chat_request(**args)[1]
    current = conv.workspace(store, account)
    assert current["activeId"] != view["activeId"]
    assert current["conversations"][0]["title"].startswith("新对话 · ")
    assert next(e for e in current["endpoints"] if e["channel"] == "telegram")["activeId"] == view["activeId"]
    with store._connect() as db:
        assert db.execute("SELECT count(*) FROM conversation_turns").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM conversation_births").fetchone()[0] == 1


def test_personal_defaults_and_active_controls_are_independent(gateway, monkeypatch):
    service, account, _, initial = gateway

    def request(action=None, **kwargs):
        body = dict(desktop=1, action=action, **kwargs) if action else None
        return conv.workspace(service.workspace, account, body, service=service)

    ids = [e["id"] for e in initial["endpoints"]]
    item = initial["activeDirectory"]
    assert item["id"] == initial["activeId"]
    assert not request("directory", query="unrelated")["items"]
    assert request()["activeDirectory"] == item
    request("template", endpointIds=ids, mode="results")
    assert request()["defaultScope"]["mode"] == "results"
    assert request()["activeDirectory"]["sync"] == "off"
    host = initial["endpoints"][0]["instanceId"]
    change = dict(id=item["id"], epoch=item["epoch"], syncRevision=item["syncRevision"],
                  mode="off", modes={host: "all"})
    request("sync", **change)
    with pytest.raises(WorkspaceConflictError):
        request("sync", **change)
    request("resetTemplate")
    reread = request()
    assert reread["defaultScope"] is None
    assert reread["activeDirectory"]["modes"] == {host: "all"}
    assert reread["activeId"] == item["id"]
    with pytest.raises(WorkspaceConflictError):
        request("template", endpointIds=[account["endpoint_id"]], mode="all")
    monkeypatch.setenv("AGENTBRIDGE_CONTEXT_DISABLED", "directory")
    assert request()["activeDirectory"] is None
    with pytest.raises(WorkspaceConflictError):
        request("resetTemplate")


def _insert_ordinary_turn(db, *, subject, cid, endpoint_id, instance_id, host_type, epoch, prompt, answer):
    from uuid import uuid4
    import time as _time

    tid = str(uuid4())
    ticket = db.execute("SELECT COALESCE(MAX(ticket), 0) + 1 FROM conversation_turns").fetchone()[0]
    now = _time.time() + ticket
    db.execute(
        """INSERT INTO conversation_turns(
               id,subject,conversation,epoch,endpoint,channel,instance,host,
               request_key,input_hash,prompt,answer,state,ticket,attempt,created,deadline,cursor_revision)
           VALUES(?,?,?,?,?,'web',?,?,?,?,?,?,'answered',?,1,?,?,1)""",
        (tid, subject, cid, epoch, endpoint_id, instance_id, host_type, f"shared:req-{tid}", "0" * 64, prompt, answer, ticket, now, now + 300),
    )
    db.execute(
        "INSERT INTO conversation_turn_contexts(turn,sources,options,usage,completed) VALUES(?,'[]','{}','{}',?)",
        (tid, now + 0.5),
    )
    return tid, ticket


def test_bounded_search_returns_snippets_match_count_role_and_respects_privacy(lab, shared_oa):
    with lab.service.tasks._connect() as db:
        routes = conv.endpoints(db, OWNER)
        web_eid = lab.account["endpoint_id"]
        web_route = routes[web_eid]
        # Seed two ordinary turns in active epoch 1 plus one stale epoch 0 turn and one unsafe turn.
        long_answer = "这是一段很长的背景说明文字用于测试摘要窗口居中截取效果，" * 2 + "核心结论包含星辰计划里程碑评审记录，" + "后续补充内容继续延伸。" * 3
        _, t1 = _insert_ordinary_turn(
            db, subject=OWNER, cid=lab.cid, endpoint_id=web_eid,
            instance_id=web_route["instanceId"], host_type=web_route["hostType"],
            epoch=1, prompt="请整理星辰计划第一版要点", answer="好的，已整理。",
        )
        _, t2 = _insert_ordinary_turn(
            db, subject=OWNER, cid=lab.cid, endpoint_id=web_eid,
            instance_id=web_route["instanceId"], host_type=web_route["hostType"],
            epoch=1, prompt="补充一下最新进展", answer=long_answer,
        )
        # Stale cleared epoch (epoch=0) must never match.
        _insert_ordinary_turn(
            db, subject=OWNER, cid=lab.cid, endpoint_id=web_eid,
            instance_id=web_route["instanceId"], host_type=web_route["hostType"],
            epoch=0, prompt="已清空代次绝密词条", answer="不应被检索到",
        )
        # Sensitive secret pattern rejected by public_mirror_text must never match.
        _insert_ordinary_turn(
            db, subject=OWNER, cid=lab.cid, endpoint_id=web_eid,
            instance_id=web_route["instanceId"], host_type=web_route["hostType"],
            epoch=1, prompt="普通提问", answer="泄露测试 Bearer eyJsecret123 专属令牌词",
        )
        # OA task turn must remain excluded from full-text search.
        task_tid, _ = _insert_ordinary_turn(
            db, subject=OWNER, cid=lab.cid, endpoint_id=web_eid,
            instance_id=web_route["instanceId"], host_type=web_route["hostType"],
            epoch=1, prompt="OA专属密语查询", answer="OA待办返回",
        )
        db.execute("INSERT INTO conversation_task_turns(turn,task_id) VALUES(?,?)", (task_tid, "task-secret-1"))

    hits = invoke(lab, query="星辰计划")["items"]
    assert len(hits) == 1
    hit = hits[0]
    assert hit["ticket"] == t2
    assert hit["matchCount"] == 2
    assert hit["matchRole"] == "assistant"
    assert "星辰计划" in hit["matchSnippet"]
    assert len(hit["matchSnippet"]) <= 82

    # User prompt hit sets matchRole == "user".
    user_hits = invoke(lab, query="第一版要点")["items"]
    assert len(user_hits) == 1
    assert user_hits[0]["ticket"] == t1
    assert user_hits[0]["matchRole"] == "user"
    assert "第一版要点" in user_hits[0]["matchSnippet"]

    # Privacy boundaries: cleared epoch, unsafe mirror text, and OA task turns stay invisible.
    assert not invoke(lab, query="已清空代次绝密词条")["items"]
    assert not invoke(lab, query="专属令牌词")["items"]
    assert not invoke(lab, query="OA专属密语查询")["items"]


def test_search_include_archived_opt_in_and_default_isolation(lab, shared_oa):
    with lab.service.tasks._connect() as db:
        routes = conv.endpoints(db, OWNER)
        web_eid = lab.account["endpoint_id"]
        web_route = routes[web_eid]
        cid_archived = conv.create(db, OWNER, "旧季度复盘", routes, list(routes))
        _insert_ordinary_turn(
            db, subject=OWNER, cid=lab.cid, endpoint_id=web_eid,
            instance_id=web_route["instanceId"], host_type=web_route["hostType"],
            epoch=1, prompt="活跃会话里的银河关键字", answer="收到。",
        )
        _insert_ordinary_turn(
            db, subject=OWNER, cid=cid_archived, endpoint_id=web_eid,
            instance_id=web_route["instanceId"], host_type=web_route["hostType"],
            epoch=1, prompt="归档会话里的银河关键字和归档独有词", answer="归档已记录。",
        )
    revision = conv.workspace(lab.service.workspace, lab.account)["revision"]
    arch_row = next(r for r in invoke(lab)["items"] if r["id"] == cid_archived)
    invoke(lab, "archive", items=[arch_row], value=True, requestKey="arch-search-1", expectedRevision=revision)

    # Default search excludes archived bucket.
    assert not invoke(lab, query="归档独有词")["items"]
    active_only = invoke(lab, query="银河关键字")["items"]
    assert [item["id"] for item in active_only] == [lab.cid]

    # Opt-in includeArchived merges active first, then archived with archived=True flag.
    merged = invoke(lab, query="银河关键字", includeArchived=True)["items"]
    assert [item["id"] for item in merged] == [lab.cid, cid_archived]
    assert merged[0]["archived"] is False
    assert merged[1]["archived"] is True
    assert "银河关键字" in merged[1]["matchSnippet"]

    arch_only = invoke(lab, query="归档独有词", includeArchived=True)["items"]
    assert len(arch_only) == 1 and arch_only[0]["archived"] is True

    with pytest.raises(WorkspaceConflictError):
        invoke(lab, query="银河关键字", includeArchived="yes")


def test_automatic_title_clock_belongs_to_business_turn_after_chat(named_chat):
    service, start = named_chat
    op, view = start("pi-telegram", "你好")
    _finish(op, view, "你好。")
    with service.workspace._connect() as db:
        db.execute("UPDATE conversation_turns SET created=created-86400")
    op, view = start("nanobot-web", "今天查看 OA 待办")
    view, _ = _group(op, view, (OA, {}))
    _finish(op, view, "查完了。")
    with service.workspace._connect() as db:
        created, = db.execute("SELECT created FROM conversation_turns ORDER BY ticket DESC LIMIT 1").fetchone()
    assert _visible_title(service)["title"] == directory.topic("oa_pending", created)
