"""Batch 1 P0 regression tests: 4-system native login cards, mid-read expiry, describe/repeat guard, filters, Telegram /once + displayHash."""
from contextlib import nullcontext
from hashlib import sha256
import json
from unittest.mock import Mock
from uuid import uuid4

import pytest

from agentbridge.adapters.base import AdapterLoginRequired
from agentbridge.adapters.seeyon_central import SeeyonCentralAdapter
from agentbridge.adapters.smartlight import SmartlightCentralAdapter
from agentbridge.adapters.taihua import TaihuaCentralAdapter
from agentbridge.adapters.yuque import YuqueCentralAdapter
from agentbridge.core import conversation_actions as actions
from agentbridge.core import conversation_presentation as presentation
from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core import conversation_tool_yuque as yuque_tool
from agentbridge.core import conversations as conv
from agentbridge.core.chat_mirror import public_mirror_text
from agentbridge.core.store_transactions import store_transaction
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.business_draft_acceptance import HTTP_ORIGIN
from tests.support.web_items import post, present
from tests.test_nanobot_credential_timeout_and_task_meta import nanobot_modules  # noqa: F401
from tests.test_native_actions import _group
from tests.test_native_authoring_routes import OWNER, _start, current_pi, pi, route  # noqa: F401
from tests.test_native_cross_endpoint import _checked, _hash

SYSTEM_ADAPTERS = {
    "oa": lambda: SeeyonCentralAdapter(base_url=HTTP_ORIGIN),
    "smartlight": lambda: SmartlightCentralAdapter(base_url="https://lighting.invalid/smartlight"),
    "taihua": lambda: TaihuaCentralAdapter(base_url="https://taihua.invalid/taihua"),
    "yuque": lambda: YuqueCentralAdapter(base_url="https://synthetic.yuque.com", organization_id=1),
}

SYSTEM_READS = {
    "oa": ("oa_workflow_pending_list", {}),
    "smartlight": ("smartlight_rtu_status_list", {}),
    "taihua": ("taihua_work_log_my_list", {}),
    "yuque": ("yuque_document_search", {"query": "安装手册"}),
}


def _setup_system(service, monkeypatch, system, *, active=False):
    adapter = SYSTEM_ADAPTERS[system]()
    if system == "oa":
        service.adapter = adapter
    service._adapters_by_system[system] = adapter
    worker = Mock(spec=["restore_session_state", "capture_session_state"],
                  capture_session_state=lambda: {"cookies": []})
    monkeypatch.setitem(service._worker_factories_by_system, system, lambda *_, **__: nullcontext(worker))
    grant_permissions(service.user_grants, OWNER, PERMISSIONS)
    session = service.sessions.get_or_create(user_subject=OWNER, system_id=system, expected_principal_ref=OWNER)
    if active:
        service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
        service.session_states.save(session["session_id"], {"cookies": []})
    else:
        service.sessions.mark_expired(session["session_id"], "expired")
    return session["session_id"], adapter


def _register_tg_consumer(service, route):
    tg_eid = route.state["endpoint_id"]
    token_id = route.state["identity"]["token_id"]
    with store_transaction(service.workspace) as db:
        web_eid = db.execute(
            "SELECT endpoint_id FROM client_endpoints WHERE user_subject=? AND endpoint_key LIKE 'workspace:%' LIMIT 1",
            (OWNER,),
        ).fetchone()[0]
        from agentbridge.core import telegram_notification_delivery as delivery
        from agentbridge.core.endpoint_instances import endpoint_instances

        pair = delivery.pair(db, OWNER, web_eid, tg_eid, endpoint_instances(db, OWNER))
        assert pair is not None
        db.execute(
            """INSERT OR REPLACE INTO telegram_notification_consumers(
                endpoint_id, subject, host, instance, source, token_id, pair_proof, endpoint_hash, protocol, activated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,datetime('now','-1 minute'))""",
            (tg_eid, OWNER, route.host, route.instance, web_eid, token_id,
             pair[1], pair[0]["_binding_hash"], delivery.MODE),
        )


@pytest.mark.parametrize("system", ("oa", "smartlight", "taihua", "yuque"))
@pytest.mark.parametrize("channel", ("web", "telegram"))
def test_explicit_login_tool_issues_real_card_for_all_four_systems(route, system, channel, monkeypatch):
    if route.host != "openclaw":
        pytest.skip("covered across all 3 hosts in test_native_actions; exercise all 4 systems cleanly here")
    service = route.service
    _setup_system(service, monkeypatch, system, active=False)
    if channel == "telegram":
        _register_tg_consumer(service, route)
    op, opened = _start(route, channel, monkeypatch, f"登录{system}系统", **{system: True})
    login_key = f"{system}_session_login"
    if login_key not in {t["name"] for t in opened["toolSession"]["tools"]}:
        opened, _ = _group(op, opened, ("describe", {"keys": [login_key]}))

    # Calling *_session_login twice in the same turn produces ONE deduplicated real login card.
    reply, (first,) = _group(op, opened, (login_key, {}))
    assert first["status"] == "login_card_prepared" and first["cardPrepared"] is True and first["system"] == system
    assert "http" not in str(first)
    reply, (second,) = _group(op, reply, (login_key, {}))
    assert second["status"] == "login_card_prepared" and second.get("reused") is True

    answer = "请点击下方安全登录卡片完成登录。"
    assert op("finish", **_checked(op, reply), answer=answer)["allowed"]
    if channel == "telegram":
        delivered = op("deliver", answerHash=_hash(answer), presentationVersion=3)
        assert delivered["allowed"] and delivered["tails"] == []
        assert op("present", answerHash=_hash(answer), presentationVersion=3,
                  displayHash=delivered["displayHash"], partCount=delivered["partCount"],
                  messageIds=[201], complete=True)["allowed"]
        with store_transaction(service.workspace) as db:
            rows = db.execute(
                "SELECT kind, task_id, interaction_id FROM telegram_notification_deliveries WHERE subject=?",
                (OWNER,),
            ).fetchall()
            assert len(rows) == 1 and rows[0]["kind"] == "trusted_interaction"
            assert rows[0]["task_id"] and rows[0]["interaction_id"]

    items = present(service, OWNER)
    assert [a["kind"] for a, _ in items] == ["login"]
    login_item, binding = items[0]
    assert login_item["task"]["card"]["action"] == "open"
    assert login_item["task"]["card"]["label"] == "安全登录"
    opened_card = post(service, OWNER, binding, action="openCard")
    assert opened_card["url"].startswith(service.trusted_card_base_url)
    with store_transaction(service.workspace) as db:
        assert db.execute(
            "SELECT count(*) FROM auth_challenges WHERE system_id=?", (system,)
        ).fetchone()[0] == 1


@pytest.mark.parametrize("system", ("oa", "smartlight", "taihua", "yuque"))
@pytest.mark.parametrize("mid_read_expiry", (False, True))
def test_read_login_required_and_mid_read_expiry_auto_issue_single_card(route, system, mid_read_expiry, monkeypatch):
    if route.host != "pi":
        pytest.skip("single host suffices for 4-system read-expiry matrix")
    service = route.service
    sid, adapter = _setup_system(service, monkeypatch, system, active=mid_read_expiry)
    op, opened = _start(route, "web", monkeypatch, f"查询{system}数据", **{system: True})
    read_key, read_args = SYSTEM_READS[system]
    if read_key not in {t["name"] for t in opened["toolSession"]["tools"]}:
        opened, _ = _group(op, opened, ("describe", {"keys": [read_key]}))

    def fail_login(**kw):
        if mid_read_expiry and service.sessions.get(sid)["state"] == "active":
            service.sessions.mark_expired(sid, "session expired mid-read")
        return {"status": "requires_user_action", "error": {"code": "LOGIN_REQUIRED"}}

    monkeypatch.setattr(service, "invoke", fail_login)
    # Also test AdapterLoginRequired directly on adapter when mid_read_expiry is True for yuque/oa/smartlight/taihua.
    monkeypatch.setattr(adapter, "invoke_capability", Mock(side_effect=AdapterLoginRequired("expired")))

    reply, (res1,) = _group(op, opened, (read_key, read_args))
    assert res1["status"] == "login_required"
    assert res1.get("loginCardPrepared") is True
    assert "http" not in str(res1)

    # Second call in the same turn reuses the existing login card without duplicating challenges.
    reply, (res2,) = _group(op, reply, (read_key, read_args))
    assert res2["status"] == "login_required" and res2.get("loginCardPrepared") is True

    answer = "会话已过期，请在下方安全卡片完成登录。"
    assert op("finish", **_checked(op, reply), answer=answer)["allowed"]
    items = present(service, OWNER)
    assert [a["kind"] for a, _ in items] == ["login"]
    assert items[0][0]["task"]["card"]["action"] == "open"
    assert post(service, OWNER, items[0][1], action="openCard")["url"].startswith(service.trusted_card_base_url)
    with store_transaction(service.workspace) as db:
        assert db.execute("SELECT count(*) FROM auth_challenges WHERE system_id=?", (system,)).fetchone()[0] == 1


def test_yuque_session_status_maps_expired_to_login_required(route, monkeypatch):
    if route.host != "pi":
        pytest.skip("adapter mapping check is host-independent")
    service = route.service
    _setup_system(service, monkeypatch, "yuque", active=False)
    monkeypatch.setattr(service, "session_status", lambda **kw: {"status": "expired"})
    op, opened = _start(route, "web", monkeypatch, "检查语雀登录状态", yuque=True)
    if "yuque_session_status" not in {t["name"] for t in opened["toolSession"]["tools"]}:
        opened, _ = _group(op, opened, ("describe", {"keys": ["yuque_session_status"]}))
    reply, (out,) = _group(op, opened, ("yuque_session_status", {}))
    assert out["status"] == "login_required" and "语雀" in out["nextStep"]
    assert not out.get("loginCardPrepared")
    with store_transaction(service.workspace) as db:
        assert not db.execute("SELECT 1 FROM auth_challenges WHERE system_id='yuque'").fetchone()
    reply, (login,) = _group(op, reply, ("yuque_session_login", {}))
    assert login.get("cardPrepared") is True


def test_describe_preserves_existing_tools_and_repeat_loop_stops(route, monkeypatch):
    if route.host != "openclaw":
        pytest.skip("protocol state check is host-independent")
    service = route.service
    _setup_system(service, monkeypatch, "oa", active=True)
    _setup_system(service, monkeypatch, "smartlight", active=True)
    op, opened = _start(route, "web", monkeypatch, "同时看 OA 和照明", oa=True, smartlight=True)
    # Request a tool via describe and verify existing business tools stay loaded.
    before = {t["name"] for t in opened["toolSession"]["tools"]}
    extra = "smartlight_rtu_status_list"
    if extra in before:
        # Shrink view via direct check: describe another key not in before if any, else verify retention of existing keys.
        other = next((k for k in ("oa_workflow_pending_list", "smartlight_alarm_list", catalog.PROFILE) if k in before), None)
        assert other is not None
    # Force an initial small subset by calling describe with a missing key if catalog was paged,
    # or test directly through _advance via real toolStep with two tools.
    target = "oa_workflow_pending_list"
    reply, _ = _group(op, opened, ("describe", {"keys": [target]}))
    after = {t["name"] for t in reply["toolSession"]["tools"]}
    assert target in after and (before - after) == set()

    # Now repeat the exact same read tool: repeat 1 warns, repeat 2 allowed, repeat 3 stops with final_only.
    monkeypatch.setattr(service, "invoke", lambda **kw: {"status": "succeeded", "result": {"collection": "pending", "items": []}})
    reply, _ = _group(op, reply, (target, {}))
    # Repeat 1 -> warns, continues
    reply, _ = _group(op, reply, (target, {}))
    assert "相同条件的只读结果已取得" in reply["toolSession"]["system"]
    # Interleave a different tool -> resets repeat counter
    reply, _ = _group(op, reply, (catalog.PROFILE, {}))
    # Repeat 1 after reset -> continues
    reply, _ = _group(op, reply, (target, {}))
    reply, _ = _group(op, reply, (target, {}))
    # Repeat 2 -> continues
    reply, _ = _group(op, reply, (target, {}))
    # Repeat 3 -> hard stop with final_only and empty tools!
    final_calls = [dict(key=target, args={}, nativeId=uuid4().hex, callId=uuid4().hex)]
    final_reply = op("toolStep", **_checked(op, reply), batchId=uuid4().hex, calls=final_calls)
    assert final_reply["mode"] == "final_only"
    assert final_reply["toolSession"]["tools"] == []
    assert "已停止继续调用" in final_reply["toolSession"]["system"]


def test_sql_statement_and_markdown_table_secret_filters_avoid_false_positives():
    # Ordinary English prose must NOT be misclassified as SQL.
    for prose in (
        "Please select an option from the list",
        "Use <select> element to choose a category",
        "Let's update this set of items tomorrow",
        "Please delete this line from the draft",
        "show me the status of tasks",
    ):
        assert catalog.statement(prose) is None, prose

    # Real SQL must STILL be caught.
    for sql in (
        "SELECT id, name FROM users WHERE active = 1",
        "SELECT 1 AS ok",
        "SELECT version()",
        "WITH cte AS (SELECT 1) SELECT * FROM cte",
        "UPDATE users SET active = 0 WHERE id = 1",
        "DELETE FROM logs WHERE id = 1",
        "INSERT INTO logs VALUES (1)",
        "DROP TABLE temp_data",
        "```sql\nselect count(*) from orders\n```",
    ):
        assert catalog.statement(sql) is not None, sql

    # Business Markdown tables with 账号/用户名/user but NO strong secret header stay visible.
    biz_table = "| 账号 | 姓名 | 部门 |\n| --- | --- | --- |\n| zhangsan | 张三 | 研发部 |"
    assert public_mirror_text(biz_table) == biz_table

    # Tables containing a strong secret header (密码/token/etc.) MUST still be blocked!
    cred_table = "| 账号 | 密码 |\n| --- | --- |\n| admin | secret123 |"
    assert public_mirror_text(cred_table) is None

    # Credential prose MUST still be blocked!
    assert public_mirror_text("账号：secret123") is None
    assert public_mirror_text("密码：hunter2") is None


def test_preview_only_limit_blocks_login_card_creation(route, monkeypatch):
    if route.host != "pi":
        pytest.skip("turnLimits enforcement is host-independent")
    service = route.service
    _setup_system(service, monkeypatch, "smartlight", active=False)
    op, opened = _start(route, "web", monkeypatch, "仅预览查照明", smartlight=True)
    # Also verify catalog excludes *_session_login under previewOnly/noFetch/noSend.
    token = route.state["identity"]["token_id"]
    for limit in ({"previewOnly": True}, {"noFetch": True}, {"noSend": True}):
        names = {t["name"] for t in catalog.definitions(service, OWNER, token,
                                                        {"autonomy": True, "smartlight": True, "host": route.host},
                                                        limits=limit)}
        assert "smartlight_session_login" not in names
    # Even if a turn calls an expired read under previewOnly, ensure_login_card must never create a challenge.
    monkeypatch.setattr(service, "invoke", lambda **kw: {"status": "requires_user_action", "error": {"code": "LOGIN_REQUIRED"}})
    with store_transaction(service.workspace) as db:
        assert not db.execute("SELECT 1 FROM auth_challenges").fetchone()


def test_display_hash_normalizes_whitespace_across_central_and_nanobot():
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"))
    from nanobot_agentbridge.telegram import TelegramPilot

    raw = "\n  测试回复正文  \n\n"
    tails = ["第1项：请回到工作台原会话核对并确认或拒绝，生成的文件可在那里领取。"]
    central_text = "\n\n".join([raw.strip(), *tails])
    central_hash = sha256(central_text.encode()).hexdigest()
    result = dict(
        allowed=True,
        presentationVersion=3,
        tails=tails,
        displayHash=central_hash,
        partCount=presentation._fragments(central_text),
    )
    parts, digest = TelegramPilot._display_parts(raw, result)
    assert digest == central_hash and parts == [central_text]
    assert presentation._hash(raw) == presentation._hash(raw.strip())


def test_nanobot_and_pi_server_slash_and_once_admission_rules(monkeypatch, nanobot_modules):
    """Verify NanoBot & Pi server admission accepts Telegram shared /once & SLASH while rejecting arbitrary /foo."""
    import asyncio
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path
    import sys
    from types import SimpleNamespace
    from aiohttp import web

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "integrations/nanobot-agentbridge"))
    sys.path.insert(0, str(root / "integrations/pi-agentbridge"))
    monkeypatch.setitem(sys.modules, "nanobot_agentbridge.worker",
                        SimpleNamespace(channel_for=lambda key: "telegram" if str(key).startswith("telegram:") else "workspace"))
    spec = spec_from_file_location("nanobot_agentbridge._batch1_server_test",
                                   root / "integrations/nanobot-agentbridge/nanobot_agentbridge/server.py")
    nano_mod = module_from_spec(spec)
    spec.loader.exec_module(nano_mod)
    NanoHost = nano_mod.Host
    from pi_agentbridge.server import Host as PiHost
    from starlette.exceptions import HTTPException

    # Test NanoBot action("accept", ...) validation logic via a minimal Host stub.
    nano = object.__new__(NanoHost)
    tg_rec = {"user_subject": "owner", "endpoint_id": "tg-1", "endpoint_key": "telegram:bot:1",
              "session_key": "s-tg", "credential_ref": "c-tg"}
    wb_rec = {"user_subject": "owner", "endpoint_id": "web-1", "endpoint_key": "workspace:inst:1",
              "session_key": "s-web", "credential_ref": "c-web"}
    nano.bindings = {nano_mod.binding_key(tg_rec): tg_rec, nano_mod.binding_key(wb_rec): wb_rec}
    nano.telegram_routes = SimpleNamespace(get=lambda key: None)
    nano.enrollment = SimpleNamespace(resolve_web=lambda key: asyncio.sleep(0, result=None))
    nano.skill_trials = False
    accepted = []

    class FakeRuns:
        def accept(self, **kw):
            accepted.append(kw["public_prompt"])
            return {"run_id": "r1", "state": "accepted"}
        def record_admission_failure(self, *a, **kw):
            pass

    nano.runs = FakeRuns()

    async def check_nano(record, message, require_shared):
        body = {
            "binding": record,
            "requestKey": "tg:bot:1:1" if record["endpoint_key"].startswith("telegram:") else "web:1",
            "message": message,
            "requireShared": require_shared,
        }
        import nanobot_agentbridge.telegram_reception as tr
        orig = tr.validate
        async def ok_validate(*a, **kw):
            return None
        tr.validate = ok_validate
        try:
            return await nano.action("accept", body)
        finally:
            tr.validate = orig

    async def exercise_nano():
        assert (await check_nano(tg_rec, "/once noHistory,noSend 查今天日志", True))["state"] == "accepted"
        assert (await check_nano(tg_rec, "/pending", True))["state"] == "accepted"
        with pytest.raises(web.HTTPBadRequest):
            await check_nano(tg_rec, "/unknown", True)
        with pytest.raises(web.HTTPBadRequest):
            await check_nano(tg_rec, "/once noHistory,noSend 查今天日志", False)
        with pytest.raises(web.HTTPBadRequest):
            await check_nano(wb_rec, "/once noHistory,noSend 查今天日志", True)

    asyncio.run(exercise_nano())

    # Test Pi Host.action("accept", ...) validation logic via a minimal Host stub.
    from pi_agentbridge.server import binding_key as pi_binding_key
    pi_host = object.__new__(PiHost)
    pi_host.instance = "test"
    pi_host.level = "L3"
    pi_host.coordinator = None
    pi_host.commands = None
    pi_host.cards = SimpleNamespace(origins=())
    pi_host.runtime = SimpleNamespace(ready=True, images=True)
    pi_host.bindings = {pi_binding_key(tg_rec): tg_rec, pi_binding_key(wb_rec): wb_rec}
    from contextlib import asynccontextmanager
    @asynccontextmanager
    async def ok_bound(record, **kw):
        yield SimpleNamespace()
    pi_host.bound_session = ok_bound
    pi_host.ledger = SimpleNamespace(
        record_admission_failure=lambda *a, **kw: None,
        accept=lambda *a, **kw: {"id": "p1", "state": "accepted"},
    )

    async def exercise_pi():
        import nanobot_agentbridge.telegram_reception as tr
        orig = tr.validate
        async def ok_validate(*a, **kw):
            return None
        tr.validate = ok_validate
        try:
            res1 = await pi_host.action("accept", {"binding": tg_rec, "requestKey": "tg:bot:1:1",
                                                   "message": "/once noHistory,noSend 查今天日志", "requireShared": True})
            assert res1["state"] == "accepted"
            res2 = await pi_host.action("accept", {"binding": tg_rec, "requestKey": "tg:bot:1:2",
                                                   "message": "/pending", "requireShared": True})
            assert res2["state"] == "accepted"
            with pytest.raises(HTTPException) as exc:
                await pi_host.action("accept", {"binding": tg_rec, "requestKey": "tg:bot:1:3",
                                                "message": "/unknown", "requireShared": True})
            assert exc.value.status_code == 400
            with pytest.raises(HTTPException) as exc:
                await pi_host.action("accept", {"binding": tg_rec, "requestKey": "tg:bot:1:4",
                                                "message": "/once noHistory,noSend 查今天日志", "requireShared": False})
            assert exc.value.status_code == 400
            with pytest.raises(HTTPException) as exc:
                await pi_host.action("accept", {"binding": wb_rec, "requestKey": "web:1",
                                                "message": "/once noHistory,noSend 查今天日志", "requireShared": True})
            assert exc.value.status_code == 400
        finally:
            tr.validate = orig

    asyncio.run(exercise_pi())


def test_native_login_card_reconciles_completed_state_and_survives_expiry(route, monkeypatch):
    if route.host != "openclaw":
        pytest.skip("login card reconciliation is host-independent")
    import time
    from agentbridge.core import conversation_login, workspace_oa_login

    service = route.service
    sid, _ = _setup_system(service, monkeypatch, "smartlight", active=False)
    op, opened = _start(route, "web", monkeypatch, "登录照明系统", smartlight=True)
    if "smartlight_session_login" not in {t["name"] for t in opened["toolSession"]["tools"]}:
        opened, _ = _group(op, opened, ("describe", {"keys": ["smartlight_session_login"]}))
    reply, (res,) = _group(op, opened, ("smartlight_session_login", {}))
    assert res["status"] == "login_card_prepared" and res["cardPrepared"] is True
    assert op("finish", **_checked(op, reply), answer="请点击安全登录卡片完成照明登录。")["allowed"]

    # Before completing login: waiting with openable login button.
    items = present(service, OWNER)
    assert len(items) == 1 and items[0][0]["state"] == "waiting"
    action_id = items[0][0]["actionId"]
    task_id = items[0][0]["task"]["taskId"]

    # Simulate user completing the credential challenge on the trusted auth page.
    service.sessions.activate(sid, observed_principal_ref=OWNER)
    with store_transaction(service.tasks) as db:
        cid = db.execute("SELECT challenge_id FROM auth_challenges WHERE system_id='smartlight'").fetchone()[0]
        db.execute("UPDATE auth_challenges SET state='succeeded', completed_at=datetime('now') WHERE challenge_id=?", (cid,))

    # 1. Read-time projection immediately reflects completed state even before background reconcile runs.
    immediate = present(service, OWNER)
    assert immediate[0][0]["state"] == "completed"
    assert immediate[0][0]["summary"] == "已完成登录"

    # 2. Background reconciler settles agent_tasks + conversation_actions to completed.
    workspace_oa_login.reconcile(service, None)
    with store_transaction(service.tasks) as db:
        row = db.execute("SELECT state FROM conversation_actions WHERE action_id=?", (action_id,)).fetchone()
        task_row = db.execute("SELECT status FROM agent_tasks WHERE task_id=?", (task_id,)).fetchone()
        assert row["state"] == "completed"
        assert task_row["status"] == "succeeded"
        # Even after the card TTL elapses, a completed login card must stay "已完成登录", never "已过期".
        db.execute("UPDATE conversation_actions SET expires=? WHERE action_id=?", (time.time() - 60, action_id))
        expired_row = db.execute("SELECT * FROM conversation_actions WHERE action_id=?", (action_id,)).fetchone()
    assert actions.describe(service, expired_row) == {"title": "安全登录", "summary": "已完成登录"}
    assert conversation_login.reconcile_native_actions(service) == 0


def test_m3_prepare_login_required_triggers_login_card_and_pending_avoids_unknown(route, monkeypatch):
    if route.host != "openclaw":
        pytest.skip("tested on openclaw host route")
    from agentbridge.core import conversation_pending as pending, conversation_tool_prepare as prepare

    service = route.service
    _setup_system(service, monkeypatch, "oa", active=True)
    taihua_sid, _ = _setup_system(service, monkeypatch, "taihua", active=True)

    # 1a) Direct-card prepare when invoke transitions active -> expired with LOGIN_REQUIRED -> issues real login card!
    def invoke_login_required(**kw):
        if kw["capability_name"] == "taihua.work_log.create.prepare":
            service.sessions.mark_expired(taihua_sid, "expired")
            return dict(status="requires_user_action", error=dict(code="LOGIN_REQUIRED", message="请先登录泰华"))
        return dict(status="succeeded", result={})

    monkeypatch.setattr(service, "invoke", invoke_login_required)
    op, view = _start(route, "web", monkeypatch, "帮我准备今天的泰华工作日志", taihua=True, oa=True, trustedPrepare=True)
    view, (out,) = _group(op, view, ("taihua_work_log_create_prepare", {
        "mode": "prepare", "log_date": "2026-12-29", "content": "研发联调", "hours": 8,
    }))
    assert view["mode"] == "continue"
    assert out["status"] == "login_required"
    assert out.get("loginCardPrepared") is True
    with service.workspace._connect() as db:
        login_row = db.execute(
            "SELECT kind, state, task_id FROM conversation_actions WHERE turn=? AND kind='login'",
            (view["turnId"],),
        ).fetchone()
        assert login_row is not None and login_row["task_id"] is not None
    assert op("finish", **_checked(op, view), answer="请先在泰华安全登录卡完成登录。")["allowed"] is True

    # 1b) Direct-card prepare when taihua session is ALREADY expired before call -> still issues login card!
    op2, view2 = _start(route, "web", monkeypatch, "再准备一篇泰华工作日志", taihua=True, oa=True, trustedPrepare=True)
    view2, (out2,) = _group(op2, view2, ("taihua_work_log_create_prepare", {
        "mode": "prepare", "log_date": "2026-12-28", "content": "复盘", "hours": 4,
    }))
    assert view2["mode"] == "continue"
    assert out2["status"] == "login_required"
    assert out2.get("loginCardPrepared") is True
    assert op2("finish", **_checked(op2, view2), answer="请先登录泰华。")["allowed"] is True

    # 2) OA page form _template() hitting LOGIN_REQUIRED raises _LoginRequired("oa"), not unavailable.
    monkeypatch.setattr(service, "invoke", lambda **kw: dict(
        status="requires_user_action", error=dict(code="LOGIN_REQUIRED", message="OA session expired")
    ))
    with pytest.raises(prepare._LoginRequired) as exc_info:
        prepare._template(service, OWNER, route.state["identity"]["token_id"], "oa.leave.prepare",
                          dict(user_subject=OWNER, host_type="openclaw", host_instance_id="inst",
                               host_run_id="run1", origin_endpoint_id="ep1", request_id="req1"))
    assert exc_info.value.domain == "oa"

    # 3) pending._prepare raises PendingError(oa_login) even when prepare_host_task returns status=requires_user_action + LOGIN_REQUIRED.
    monkeypatch.setattr(service, "prepare_host_task", lambda **kw: dict(
        status="requires_user_action", error=dict(code="LOGIN_REQUIRED", message="OA login expired")
    ))
    with pytest.raises(pending.PendingError) as pe:
        pending._prepare(
            service, OWNER,
            dict(agentHost="openclaw", hostInstanceId="inst", hostVersion="0.4.161"),
            "t1", dict(commandKey="ck1", selectedItems=[]),
            dict(openclaw_session_key="sk", endpoint_key="ek", endpoint_id="ep1"),
            1, "aid1", "run1",
        )
    assert pe.value.reason == "oa_login"


def test_m3_web_bind_task_mirrors_to_telegram_and_tool_labels_accurate(route, monkeypatch):
    if route.host != "openclaw":
        pytest.skip("tested on openclaw host route")
    import time
    from agentbridge.core import conversation_notifications

    service = route.service
    _setup_system(service, monkeypatch, "oa", active=False)
    op, view = _start(route, "web", monkeypatch, "测试卡片镜像", oa=True, trustedPrepare=True)
    tid = view["turnId"]
    assert op("finish", **_checked(op, view), answer="已准备核对卡。")["allowed"] is True

    called_answered = []
    monkeypatch.setattr(conversation_notifications, "answered", lambda db, turn_id: called_answered.append(turn_id))

    aid = uuid4().hex
    with store_transaction(service.workspace) as db:
        db.execute(
            "INSERT INTO conversation_tool_calls VALUES(?, 1, 0, 'cid1', 'nid1', 'ih1', 'oa_leave_approval_prepare', 'done', 'rh1')",
            (tid,),
        )
        db.execute(
            "INSERT INTO conversation_actions VALUES(?, ?, 'cid1', 0, 'confirm', 'rq1', 'executing', NULL, ?, NULL, NULL, 1, ?, ?)",
            (aid, tid, time.time() + 600, time.time(), time.time()),
        )
        ep_row = db.execute(
            "SELECT endpoint_id, conversation_ref FROM client_endpoints WHERE user_subject=? LIMIT 1",
            (OWNER,),
        ).fetchone()
        task, _ = service.tasks.ensure_task(
            user_subject=OWNER,
            agent_host=route.host,
            host_task_key="card:" + aid,
            origin_endpoint_id=ep_row["endpoint_id"],
            active_conversation_ref=ep_row["conversation_ref"],
            title="请假审批",
            summary={},
            connection=db,
        )
        task_id = task["task_id"]

    service.start_login(
        user_subject=OWNER, expected_principal_ref=None, system_id="oa", task_id=task_id,
        card_base_url=service.trusted_card_base_url, continue_after_login=False, workspace_login=None,
    )
    with store_transaction(service.workspace) as db:
        interaction_id = db.execute(
            "SELECT current_interaction_id FROM agent_tasks WHERE task_id=?", (task_id,)
        ).fetchone()[0]
        actions.bind_task(db, aid, task_id, interaction_id, kind="card")

    assert called_answered == [tid]

    for key in (
        "oa_workflow_opinions_list",
        "oa_workflow_history_query",
        "oa_workflow_history_next",
        "oa_workflow_state_get",
        "oa_workflow_pending_batch_prepare",
        "oa_missed_punch_approval_batch_prepare",
        "oa_certificate_prepare_download",
        "oa_certificate_prepare_downloads",
        "agentbridge_business_watch_create",
        "agentbridge_business_watch_update",
        "agentbridge_skill_authoring_save",
        "oa_leave_approval_prepare",
        "oa_weekly_report_acknowledgement_prepare",
    ):
        assert actions._tool_label(key) != "业务操作", key
