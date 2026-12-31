"""Rendered answers keep the exact owner, page and continuous source authority."""
import json
from types import SimpleNamespace

import pytest

from agentbridge.core import conversation_history_catalog as history, conversations as conv
from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_operations as operations
from agentbridge.core import conversation_tool_plans as plans, conversation_tool_authoring as drafts
from agentbridge.core import conversation_tool_revalidation as validation, conversation_tool_store as store
from agentbridge.core.store_transactions import store_transaction
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.native_tool_scenarios import OWNER, mark_rendered
from tests.test_batch_m1_m2_m3_recovery import _enable_all_routes
from tests.test_native_cross_endpoint import _finish, conversation
from tests.test_native_multisource import _group
from tests.test_native_parity import _bind_tasks
from tests import test_native_authoring_routes as authoring
from tests.test_native_authoring_routes import pi, route
from tests.test_native_authoring import client, _completed_source
from tests import test_task_plan_store as plan_fixture


ANSWER = "已核对本人的记录。"
OTHER = "smartlight.energy.read"
WORKFLOW = "oa.workflow.read"


@pytest.fixture
def lab(conversation, monkeypatch):
    service, start, visible = conversation
    _enable_all_routes(monkeypatch)
    _bind_tasks(service, monkeypatch)
    grant_permissions(service.user_grants, OWNER, set(PERMISSIONS) - {OTHER})
    return SimpleNamespace(service=service, start=start, visible=visible)


def _read(op, view, key, args):
    if key not in {t["name"] for t in view["toolSession"]["tools"]}:
        view, _ = _group(op, view, ("describe", dict(keys=[key])))
    view, (item,) = _group(op, view, (key, args))
    if "text" in item:
        item = json.loads(item["text"])
    assert item.get("status", "succeeded") == "succeeded"
    return view, item.get("result", item)


def _done(service, op, view, *, proven=True):
    _finish(op, view, ANSWER)
    mark_rendered(SimpleNamespace(store=service.workspace, reply=view))
    turn = view["turnId"]
    with service.workspace._connect() as db:
        options, = db.execute("SELECT options FROM conversation_turn_contexts WHERE turn=?", (turn,)).fetchone()
        options = json.loads(options)
        assert ("historyReadProof" in options) == proven
        if proven:
            row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (turn,)).fetchone()
            proof = validation._open_proof(db, service, row, store.run(db, turn), options)
            assert proof["version"] == 3
            return proof["facts"]


def _operation(service, name, **summary):
    item, _ = service.operations.create(user_subject=OWNER, capability_name=name,
        capability_version=service.registry.get(name).version, input_summary=summary)
    return item["operation_id"]


@pytest.mark.parametrize("key", [operations.LIST, operations.GET])
def test_operation_page_tracks_returned_rows_and_parameterized_access(lab, key):
    service = lab.service
    _operation(service, "oa.workflow.done.list")
    oid = _operation(service, "oa.addressbook.group.members", group_type="private", query="omitted-input")
    op, view = lab.start("openclaw-web", "核对操作记录")
    args = dict(limit=1) if key == operations.LIST else dict(operation_id=oid)
    view, result = _read(op, view, key, args)
    if key == operations.LIST:
        assert result["next_cursor"] and result["items"][0]["operation_id"] == oid
    else:
        assert result["operation"]["operation_id"] == oid
    view, _ = _read(op, view, operations.INTERACTION, {})
    fact, cards = _done(service, op, view)
    assert fact["required"] == ["oa.addressbook.private.read"] and cards["source"] == []
    assert "omitted-input" not in str(fact)
    grant_permissions(service.user_grants, OWNER, set(PERMISSIONS) - {WORKFLOW, "oa.addressbook.read"})
    assert ANSWER in lab.visible()
    grant_permissions(service.user_grants, OWNER, set(PERMISSIONS) - {"oa.addressbook.private.read"})
    grant_permissions(service.user_grants, OWNER, PERMISSIONS)
    assert ANSWER not in lab.visible()


def test_identical_calls_require_two_matching_receipts(lab, monkeypatch):
    op, view = lab.start("nanobot-web", "核对两次")
    view, _ = _read(op, view, operations.LIST, {})
    monkeypatch.setattr(history, "remember", lambda *args, **kwargs: None)
    view, _ = _read(op, view, operations.LIST, {})
    _done(lab.service, op, view, proven=False)
    grant_permissions(lab.service.user_grants, OWNER, PERMISSIONS)
    assert ANSWER not in lab.visible()


@pytest.mark.parametrize("key", [plans.GET, plans.CATALOG])
def test_plan_requires_the_read_steps_after_unrelated_changes(lab, key):
    service = lab.service
    args = {}
    if key == plans.GET:
        plan, _ = service.task_plans.create(user_subject=OWNER, parent_task_id="synthetic",
            compiled_plan=plan_fixture.TaskPlanStoreTests().compiled(), proposal_source="agent_host",
            coordinator_lease_version=1, idempotency_key="plan")
        args["plan_id"] = plan["plan_id"]
    op, view = lab.start("pi-web", "查看我的计划")
    view, _ = _read(op, view, key, args)
    fact, = _done(service, op, view)
    assert WORKFLOW in fact["required"]
    grant_permissions(service.user_grants, OWNER, PERMISSIONS)
    assert ANSWER in lab.visible()
    grant_permissions(service.user_grants, OWNER, set(PERMISSIONS) - {WORKFLOW})
    grant_permissions(service.user_grants, OWNER, PERMISSIONS)
    assert ANSWER not in lab.visible()


def test_plan_report_counts_follow_verified_oa_principal(lab, monkeypatch):
    service = lab.service
    plan, _ = service.task_plans.create(user_subject=OWNER, parent_task_id="synthetic",
        compiled_plan=plan_fixture.TaskPlanStoreTests().compiled(), proposal_source="agent_host",
        coordinator_lease_version=1, idempotency_key="plan")
    original = service.get_task_plan

    def get(**kwargs):
        response = original(**kwargs)
        response["plan"]["resultProjection"] = dict(kind="oa_history_report", result=dict(total=7))
        return response

    monkeypatch.setattr(service, "get_task_plan", get)
    op, view = lab.start("pi-web", "查看我的计划报告")
    view, result = _read(op, view, plans.GET, dict(plan_id=plan["plan_id"]))
    assert result["plan"]["report"]["total"] == 7
    _done(service, op, view)
    grant_permissions(service.user_grants, OWNER, PERMISSIONS)
    sid = service.sessions.find(user_subject=OWNER, system_id="oa")["session_id"]
    service.sessions.mark_expired(sid)
    service.sessions.activate(sid, observed_principal_ref=OWNER)
    assert ANSWER in lab.visible()
    for principal in ("another", OWNER):
        service.sessions.rebind_expected_principal(sid, expected_principal_ref=principal, reason="历史权限检查")
        service.sessions.activate(sid, observed_principal_ref=principal)
        assert ANSWER not in lab.visible()


@pytest.mark.parametrize("key, revoke", [
    (catalog.CATALOG, "global"), (catalog.DETAIL, "user"), (catalog.DETAIL, "permission"),
])
def test_assigned_skill_audit_tracks_only_displayed_profiles(lab, key, revoke):
    service = lab.service
    assigned = {"oa-pending": {"profiles": ["single", "batch"]}}

    def update(value, owner="user:" + OWNER):
        cfg = service.skills.config(owner)
        service.skills.save(owner, value, expected_revision=cfg["revision"], actor=OWNER, reason="历史验证")

    update(assigned)
    op, view = lab.start("openclaw-web", "核对可用助手")
    args = {} if key == catalog.CATALOG else dict(skill_id="oa-pending")
    view, _ = _read(op, view, key, args)
    fact, = _done(service, op, view)
    assert WORKFLOW in fact["required"] and "oa-pending" in str(fact["source"])
    update({**assigned, "oa-work-log": {"profiles": ["preview"]}})
    grant_permissions(service.user_grants, OWNER, PERMISSIONS)
    assert ANSWER in lab.visible()
    if revoke == "global":
        update({"oa-pending": "disabled"}, "global")
        update({}, "global")
    elif revoke == "user":
        update({"oa-pending": {"profiles": ["single"]}})
        update(assigned)
    else:
        grant_permissions(service.user_grants, OWNER, set(PERMISSIONS) - {WORKFLOW})
        grant_permissions(service.user_grants, OWNER, PERMISSIONS)
    assert ANSWER not in lab.visible()


@pytest.fixture
def compatible_pi(pi, monkeypatch):
    authoring.current_pi.__wrapped__(pi, monkeypatch)


def test_private_draft_reads_keep_original_owner_and_revision(compatible_pi, route, monkeypatch):
    service, owner = route.service, authoring.OWNER
    grant_permissions(service.user_grants, owner, set(PERMISSIONS) - {OTHER})
    op, view = authoring._start(route, "web", monkeypatch, "核对我的助手草稿",
                                authoring=True, authoringManage=True, links=True)
    view, _ = _read(op, view, drafts.LIST, {})
    draft = route.data["draft_id"]
    view, result = _read(op, view, drafts.GET, dict(draft_id=draft))
    facts = _done(service, op, view)
    assert result["instructions"] not in str(facts)
    assert facts[1]["source"] == [[draft, result["revision"]]]

    def visible():
        with service.workspace._connect() as db:
            return [m["text"] for m in conv.view(db, owner, conv.endpoints(db, owner), service=service)["messages"]]

    grant_permissions(service.user_grants, owner, PERMISSIONS)
    assert ANSWER in visible()
    with store_transaction(service.workspace) as db:
        db.execute("UPDATE skill_drafts SET owner_subject='another' WHERE draft_id=?", (draft,))
    assert ANSWER not in visible()


def test_assigned_methods_discovery_needs_continuous_assignment(compatible_pi, route, monkeypatch):
    service, owner = route.service, authoring.OWNER
    grant_permissions(service.user_grants, owner, PERMISSIONS)
    assignment = {"oa-pending": {"profiles": ["single"]}}

    def assign(value):
        subject = "user:" + owner
        service.skills.save(subject, value, expected_revision=service.skills.config(subject)["revision"],
                            actor=owner, reason="历史验证")

    assign(assignment)
    op, view = authoring._start(route, "web", monkeypatch, "查找助手",
                                authoring=True, authoringManage=True, links=True)
    view, result = _read(op, view, drafts.resources.DISCOVER, dict(skill_id="oa-pending"))
    assert result["items"]
    _done(service, op, view)
    assign({})
    assign(assignment)
    with service.workspace._connect() as db:
        assert not conv.view(db, owner, conv.endpoints(db, owner), service=service)["messages"]


@pytest.mark.parametrize("single", [False, True])
def test_draft_source_must_still_be_the_visible_completed_task(client, monkeypatch, single):
    from tests.support.native_tool_scenarios import OWNER as owner
    service = client.service
    grant_permissions(service.user_grants, owner, set(PERMISSIONS) - {OTHER})
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True, links=True)]))
    tid = _completed_source(client, 1)
    client.open("结合上一条已完成任务查看草稿")
    args = {"taskCode": "ABCD0001"} if single else {"includeSources": True}
    page, = client.call((drafts.LIST, args))
    assert page["result"]["source" if single else "sources"]
    client.finish(ANSWER)
    mark_rendered(client)
    assert client.rows("SELECT json_extract(options, '$.historyGrantRevision') AS rev "
                       "FROM conversation_turn_contexts ORDER BY rowid DESC LIMIT 1")[0]["rev"]
    grant_permissions(service.user_grants, owner, PERMISSIONS)
    assert ANSWER in client.view()
    with store_transaction(client.store) as db:
        db.execute("DELETE FROM conversation_task_turns WHERE task_id=?", (tid,))
    assert ANSWER not in client.view()
