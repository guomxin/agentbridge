from tests.test_conversation_openclaw import gateway
import pytest

from agentbridge.core import conversations as conv, conversation_directory as directory
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.test_conversation_oa_selection import OWNER, lab, shared_oa


def invoke(lab, action="directory", **kwargs):
    return conv.workspace(
        lab.service.workspace, lab.account, dict(desktop=1, action=action, **kwargs), service=lab.service
    )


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
