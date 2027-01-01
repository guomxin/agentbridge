"""Ordered handoffs at the central protocol. All channels and downstream responses are fixtures."""
import json
import os
import secrets
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentbridge.adapters.taihua import TaihuaCentralAdapter
from agentbridge.core import actionable_results, conversation_heads as heads, conversation_notifications
from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_operations as operations
from agentbridge.core import conversation_tool_prepare as forms, conversations as conv, endpoint_instances
from agentbridge.core import telegram_notification_delivery as delivery
from agentbridge.core.conversation_oa_selection import WORKFLOW_NAMES
from agentbridge.core.store_transactions import store_transaction
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.adapter_versions import adapter_version
from tests.support.business_draft_acceptance import NetworkFreeHttpWorker
from tests.support.business_view_acceptance import HTTP_ORIGIN, SeeyonCentralAdapter
from tests.support.card_material_acceptance import ALL_OA_PROFILES, MaterialTransport, MaterialWorker
from tests.support.conversation_matrix_receipts import acknowledge, audit
from tests.support.conversation_matrix_writes import PersonalTaihua
from tests.support.native_display import direct
from tests.support.native_tool_scenarios import OWNER
from tests.test_conversation_lifecycle import current
from tests.test_native_cross_endpoint import ENDS, _finish, _hash, conversation
from tests.test_native_effect_plans import _step
from tests.test_native_form_proposals import SLOT
from tests.test_native_multisource import READ, SEARCH, _group, shared
from tests.test_native_parity import _bind_tasks
from tests.test_native_revalidation import reads
from tests.test_native_workflow_lists import _hint


@pytest.fixture(autouse=True)
def original_receipts(request, conversation, record_property):
    yield
    name = request.node.originalname
    audit(conversation[0], record_property, turns=3 if name in {"test_switch", "test_task"} else 2,
          cards=int(name in {"test_card", "test_task", "test_log"}))


def directions(fn):
    return pytest.mark.parametrize("source", ENDS)(pytest.mark.parametrize("target", ENDS)(fn))


def _send(lab, endpoint, op, reply, answer):
    _finish(op, reply, answer)
    acknowledge(lab.service, endpoint, op, reply, answer, lab.start.next_message)


def _origin(lab, endpoint):
    op, view = lab.start(endpoint, "查询语雀的安装手册。")
    view, (value,) = _group(op, view, (SEARCH, {"query": "安装手册"}))
    assert value["result"]["items"][0]["title"] == "X-174"
    answer = "查到一份安装手册。"
    _send(lab, endpoint, op, view, answer)
    return op, answer, value["resultRef"]


@directions
def test_source(reads, source, target):
    _, answer, old = _origin(reads, source)
    op, view = reads.start(target, "原查询里手册的标题是什么？", turn_limits={"noFetch": True})
    assert view["toolSession"]["history"][-1]["answer"] == answer and old not in str(view)
    view, listed = _step(op, view, "list_results", {})
    item, = listed["items"]
    assert item["source"] == SEARCH and item["resultRef"] != old
    view, (result,) = _group(op, view, ("read_result", {"resultRef": item["resultRef"]}))
    assert "X-174" in result["text"]
    _send(reads, target, op, view, "手册标题为 X-174。")
    assert reads.calls == ["yuque.document.search"]


@directions
def test_revoke(reads, source, target):
    previous, answer, old = _origin(reads, source)
    grant_permissions(reads.service.user_grants, OWNER, set(PERMISSIONS) - {"yuque.content.read"})
    assert answer not in reads.visible() and not previous("deliver", answerHash=_hash(answer)).get("allowed")
    op, view = reads.start(target, "核对原手册。")
    assert answer not in str(view) and old not in str(view)
    assert SEARCH not in {tool["name"] for tool in view["toolSession"]["tools"]}
    view, (stale,) = _group(op, view, ("read_result", dict(resultRef=old)))
    assert stale["status"] == "invalid_arguments" and not stale["executed"]
    _send(reads, target, op, view, "当前没有语雀读取权限，无法核对原手册。")
    assert reads.calls == ["yuque.document.search"]


@directions
def test_progress(reads, monkeypatch, source, target):
    # Use the current autonomous path. No prompt-derived or legacy checkpoint is seeded.
    def page(**request):
        assert request["user_subject"] == OWNER and request["capability_name"] == "smartlight.rtu.status.list"
        index = request["arguments"]["page"]
        reads.calls.append((request["origin_endpoint_id"], index))
        return dict(status="succeeded", result=dict(page=index, size=3, items=[dict(id=170 + index)]))

    monkeypatch.setattr(reads.service, "invoke", page)
    op, view = reads.start(source, "查智慧照明 RTU 第一页，稍后续查第二页。")
    view, (first,) = _group(op, view, (READ, dict(page=1, size=3)))
    _send(reads, source, op, view, "已取第 1 页，尚未汇总。")
    op, view = reads.start(target, "继续第二页，汇总两页实际返回的条数。")
    view, listed = _step(op, view, "list_results", {})
    saved, = listed["items"]
    assert saved["source"] == READ and first["resultRef"] != saved["resultRef"]
    view, (prior,) = _group(op, view, ("read_result", {"resultRef": saved["resultRef"]}))
    assert json.loads(prior["text"])["result"] == first["result"]
    view, (second,) = _group(op, view, (READ, dict(page=2, size=3)))
    assert [result["result"]["items"][0]["id"] for result in (first, second)] == [171, 172]
    count = sum(len(result["result"]["items"]) for result in (first, second))
    assert count == 2
    _send(reads, target, op, view, f"已查两页，累计返回 {count} 条。")
    assert reads.calls == [(source, 1), (target, 2)]


@directions
def test_switch(conversation, source, target):
    service, start, _ = conversation
    lab = SimpleNamespace(service=service, start=start)
    op, view = start(source, "请记下会话内测试编号 A17。")
    _send(lab, source, op, view, "会话内编号 A17。")
    with store_transaction(service.workspace) as db:
        routes = conv.endpoints(db, OWNER)
        old = conv.cursor(db, OWNER)["active"]
        other = conv.create(db, OWNER, "合成会话乙", routes, list(routes), activate_private=False)

    def switch(where, cid):
        surface = "web" if where.endswith("-web") else where
        with store_transaction(service.workspace) as db:
            revision = heads.cursor(db, OWNER, surface)["revision"]
            args = OWNER, surface, uuid4().hex, revision, {"conversationId": cid}
            heads.move(db, heads.prepare(db, *args), cid, "switch")
            assert heads.prepare(db, *args) is None
            assert heads.cursor(db, OWNER, "web")["active"] == cid

    switch(source, other)
    op, view = start(target, "这里是哪个话题？", active=True)
    assert not view["toolSession"]["history"] and "A17" not in str(view)
    _send(lab, target, op, view, "这是会话乙 B23。")
    switch(target, old)
    op, view = start(target, "回到原对话，核对编号。")
    assert "A17" in str(view["toolSession"]["history"]) and "B23" not in str(view)
    _send(lab, target, op, view, "原编号为 A17。")


def _bind_workspace(service):
    # The directions fixture has endpoint IDs independent of the real account
    # aliases. Exercise the gateway and both host-binding checks at preparation.
    hosts = service.workspace.hosts
    hosts.save_instance("nanobot-fixture", host_type="nanobot", display_name="NanoBot",
                        route_ref="nanobot-route", adapter_version=adapter_version("nanobot"),
                        state="enabled", subjects=[OWNER], expected_revision=0, actor="fixture", reason="synthetic")
    with store_transaction(service.tasks) as db:
        legacy = conv.endpoints(db, OWNER)["openclaw-web"]
        db.execute("""UPDATE workspace_accounts SET endpoint_id=?,endpoint_key=?,openclaw_session_key=?
                      WHERE user_subject=?""", (legacy["id"], legacy["key"], "workspace:" + legacy["id"], OWNER))
        account, = db.execute("SELECT account_id FROM workspace_accounts WHERE user_subject=?", (OWNER,)).fetchone()
        for name in ("nanobot", "pi"):
            hosts.bind(account, name + "-fixture", endpoint_id=name + "-web", credential_ref=name + "-identity",
                       connection=db)


def _pair(service, monkeypatch):
    """Bind one synthetic web/private pair per host, then use the real notification ledger."""
    def pair(db, subject, web, target, ownership):
        if subject != OWNER or web != target.replace("-telegram", "-web") or ownership[web] != ownership[target]:
            return None
        destination = actionable_results._telegram_endpoint(db, subject, target)
        return destination, destination["_binding_hash"]

    monkeypatch.setattr(delivery, "pair", pair)
    for module in (delivery, conversation_notifications):
        monkeypatch.setattr(module, "endpoint_instances", endpoint_instances.endpoint_instances)
    with store_transaction(service.tasks) as db:
        db.execute("""UPDATE client_endpoints SET capabilities_json='["timeline_message","trusted_interaction"]'
                      WHERE client_type='telegram'""")
        routes = conv.endpoints(db, OWNER)
    for eid, route in routes.items():
        if route["channel"] == "telegram":
            delivery.activate(service, OWNER, route["hostType"], route["instanceId"], route["key"], route["credential"])
    with service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM telegram_notification_consumers").fetchone()[0] == 3
    return routes


@pytest.fixture
def cards(conversation, tmp_path, monkeypatch):
    service, start, _ = conversation
    _bind_tasks(service, monkeypatch)
    _bind_workspace(service)
    service.skills.save("user:" + OWNER, {"oa-pending": {"profiles": ["single", "batch"]}},
                        expected_revision=0, actor="fixture", reason="synthetic")
    routes = _pair(service, monkeypatch)
    oa = MaterialTransport(tmp_path / "synthetic-oa.json")
    oa.data["principal"] = OWNER
    oa.data["affairs"].clear()
    oa.data["meetings"].clear()
    service.adapter = service._adapters_by_system["oa"] = SeeyonCentralAdapter(base_url=f"{HTTP_ORIGIN}/seeyon/")
    service._worker_factories_by_system["oa"] = lambda *_: MaterialWorker(oa)
    transport = PersonalTaihua(tmp_path / "synthetic-taihua.json")
    transport.owner = OWNER
    service._adapters_by_system["taihua"] = TaihuaCentralAdapter(base_url=HTTP_ORIGIN)
    service._worker_factories_by_system["taihua"] = lambda *_: NetworkFreeHttpWorker(transport)
    sid = service.sessions.get_or_create(user_subject=OWNER, system_id="taihua",
                                         expected_principal_ref=OWNER)["session_id"]
    service.sessions.activate(sid, observed_principal_ref=OWNER)
    service.session_states.save(sid, {"cookies": [], "http": {"authorization": "Bearer " + secrets.token_urlsafe(),
                                                             "refresh_token": secrets.token_urlsafe()}})
    rules = [dict(r, oa=True, taihua=True, trustedPrepare=True, trustedCards=True, operations=True,
                  autonomy=True, links=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    yield SimpleNamespace(service=service, start=start, oa=oa, routes=routes)
    assert not oa.writes and not transport.write_calls
    with service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM write_authorizations WHERE consumed_at IS NOT NULL").fetchone()
        assert not db.execute("SELECT 1 FROM operations WHERE capability_name LIKE '%.commit'").fetchone()


def _receipt(lab, origin, reply):
    with lab.service.tasks._connect() as db:
        task, = db.execute("""SELECT task_id FROM conversation_actions
                              WHERE turn=? AND kind='card' AND state='waiting'""", (reply["turnId"],)).fetchone()
    surface, message = "web", None
    if origin.endswith("-telegram"):
        surface, message = origin, lab.start.next_message()
        route = lab.routes[origin]
        args = lab.service, OWNER, route["hostType"], route["instanceId"], route["key"], route["credential"]
        item, = delivery.claim(*args, 10, 30)
        assert item["sourceTaskId"] == task

        def handle(action, **kwargs):
            return delivery.handle(lab.service, subject=OWNER, host=route["hostType"], instance=route["instanceId"],
                                   endpoint_key=route["key"], token_id=route["credential"],
                                   pairing_ref=item["pairingRef"], delivery_id=item["deliveryId"],
                                   attempt_count=item["attemptCount"], action=action, **kwargs)

        assert handle("issue")["available"]
        assert handle("begin")["allowed"]
        assert handle("ack", outcome="sent", receipt=message)["recorded"]
        assert not delivery.claim(*args, 10, 30)
    with lab.service.tasks._connect() as db:
        rows = db.execute("""SELECT r.state,r.message_id FROM conversation_item_receipts r
            JOIN conversation_actions a ON a.action_id=r.action_id AND a.revision=r.revision
            WHERE r.turn=? AND r.kind='card' AND r.endpoint=? AND a.task_id=?""",
            (reply["turnId"], surface, task)).fetchall()
        assert [tuple(r) for r in rows] == [("presented", message)]
    assert lab.service.tasks.get_task(task, user_subject=OWNER)["origin_endpoint_id"] == origin
    return task


def _prepare(lab, source, *, log=False):
    if log:
        prompt = "准备 2026-10-21 的 3 小时工作日志，先核对，不提交。"
        key = forms.KEYS[forms.LOG]
        args = dict(log_date="2026-10-21", hours=3, content="合成业务核对", project="合成验收项目")
    else:
        prompt = "新建 OA 会议，2026-10-21 10:00 至 11:00，主题是合成周会。"
        key = forms.KEYS[forms.MEETING]
        args = dict(subject="合成周会", **SLOT)
    op, view = lab.start(source, prompt)
    view, prepared = _step(op, view, key, dict(mode="prepare", **args))
    assert prepared == dict(cardPrepared=True, submitted=False)
    _send(lab, source, op, view, "请核对卡片，尚未提交。")
    return _receipt(lab, source, view)


def _inspect(lab, source, target, task, *, log=False):
    old, status, form = current(lab.service, task)
    assert old["endpoint"] == source and status["canCancel"]
    op, view = lab.start(target, "查看刚才的原卡，核对当前状态。")
    view, listed = _step(op, view, operations.INTERACTION, {})
    item, = listed["items"]
    assert item["canCancel"] and item["displayPosition"] == 1
    assert item["originTicket"] == (2 if old["kind"] == "single" else 1)
    if log:
        assert item["kind"] == "controlled" and "日志" in item["title"]
    view, selected = _step(op, view, operations.INTERACTION, dict(taskRef=item["taskRef"]))
    assert selected["items"] == [item] and form not in str(view) and task not in str(view)
    _send(lab, target, op, view, "仍是原核对卡，尚未提交。")
    after, status, latest = current(lab.service, task)
    assert (after["endpoint"], latest, status["status"]) == (source, form, "waiting_user")
    with lab.service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM conversation_actions WHERE kind='card'").fetchone()[0] == 1


@directions
def test_card(cards, source, target, monkeypatch):
    task = _prepare(cards, source)
    rules = [dict(rule, trustedPrepare=False) for rule in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    _inspect(cards, source, target, task)


@directions
def test_log(cards, source, target):
    task = _prepare(cards, source, log=True)
    _inspect(cards, source, target, task, log=True)
    with cards.service.tasks._connect() as db:
        fields = json.loads(db.execute("SELECT schema_json FROM field_submissions").fetchone()[0])["fields"]
        values = {field["name"]: field.get("value") for field in fields}
        assert values["log_date"] == "2026-10-21" and float(values["hours"]) == 3
        assert values["content"] == "合成业务核对"


def _list(lab, source, profile, *, distractor=False):
    if distractor:
        other = "travel_expense" if profile == "business_settlement" else "business_settlement"
        lab.oa.add_affair("790122", profile=other)
    lab.oa.add_affair("790123", profile=profile)
    op, view = lab.start(source, "查询 OA 待办")
    answer = direct(lab, op, view, "oa_workflow_pending_list", {"limit": 10}, shown=False)
    acknowledge(lab.service, source, op, view, answer, lab.start.next_message)


def _pending(lab, target, profile, *, preview):
    name = WORKFLOW_NAMES[profile]
    op, view = lab.start(target, f"只预览{name}。" if preview else "办理第 1 项。")
    hint = _hint(view)
    item, = [row for row in hint["items"] if row["workflow"] == profile]
    assert len(hint["items"]) == item["displayPosition"] == (2 if preview else 1)
    capability, = [c for c in forms.SINGLES if c.startswith("oa." + profile.replace("meeting_reply", "meeting.reply") + ".")]
    args = dict(rowRef=item["rowRef"], listRef=hint["listRef"], mode="preview" if preview else "prepare")
    view, result = _step(op, view, forms.KEYS[capability], args)
    if preview:
        assert result["preview"] and not result["submitted"]
        selected, = result["items"]
        assert selected["profile"] == profile
    else:
        assert result == dict(cardPrepared=True, submitted=False)
    answer = name + ("已预览，尚未办理。" if preview else "请核对，尚未提交。")
    _send(lab, target, op, view, answer)
    with lab.service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM operations WHERE capability_name='oa.workflow.pending.list'").fetchone()[0] == 1
        if preview:
            assert not db.execute("SELECT 1 FROM conversation_actions WHERE kind='card'").fetchone()
    if not preview:
        return _receipt(lab, target, view)


@directions
def test_task(cards, source, target):
    _list(cards, source, "business_settlement")
    task = _pending(cards, target, "business_settlement", preview=False)
    original = cards.service.tasks.get_task(task, user_subject=OWNER)
    assert original["summary"]["command"]["affairIds"] == ["790123"]
    _inspect(cards, target, source, task)


@pytest.mark.parametrize("source,target", [(end, ENDS[(i+3) % len(ENDS)]) for i, end in enumerate(ENDS)])
@pytest.mark.parametrize("profile", ALL_OA_PROFILES)
def test_pending(cards, source, target, profile, record_property):
    assert set(ALL_OA_PROFILES) == WORKFLOW_NAMES.keys() and len(ALL_OA_PROFILES) == 20
    record_property("business", WORKFLOW_NAMES[profile])
    _list(cards, source, profile, distractor=True)
    _pending(cards, target, profile, preview=True)
