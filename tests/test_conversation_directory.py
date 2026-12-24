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
    assert name == "OA 待办"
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
    assert directory.topic("帮我解释一下量子力学", 0) == "量子力学"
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
    assert current["conversations"][0]["title"] == "量子力学"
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
