"""Compare the frozen pre-unification inventory and original questions at each real Central entry.

Opening a turn only establishes availability. Execution and delivery are tested separately.
No network, production profiles, or old git objects are needed on a shallow checkout.
"""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_authoring as authoring
from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core import conversation_tool_plans as plans
from agentbridge.core import conversation_tool_trusted as trusted
from agentbridge.core import conversation_pending, conversations, endpoint_instances
from agentbridge.core.skill_actions import SKILL_ACTIONS
from agentbridge.core.store_transactions import store_transaction
from agentbridge.mcp.central import AGENT_FACING_TOOL_SCOPE_REQUIREMENTS
from tests.support.native_tool_scenarios import (
    CAPABILITIES, IndependentDatabase, OWNER, PERMISSIONS, QUESTIONS, base, grant_permissions,
)
from tests.test_native_cross_endpoint import ENDS, conversation

ADMISSION = Path(__file__).resolve().parents[1] / "docs/测试与验收/统一会话业务工具准入清单.md"
NAMES = {r[1].strip(): r[3].strip(" `") for r in (line.split("|") for line in
         ADMISSION.read_text(encoding="utf-8").splitlines() if line.startswith("| T"))}
# sha256 of LF-joined, sorted public names exported from c1312c06 and a9313552.
LEGACY = "d22f716108eef40f638d8ab3ebea65ddcc07b84769ca598331562f2fa1b8d624"
UNIFIED = "8c03f339e7db43202f20cb091e05c523e582d972f89c11b4d170b81018e891f3"
REQUIRED = {
    "B01": (51, 46, 52), "B02": (7,), "B03": (16, 110), "B04": (29,), "B05": (14,), "B06": (25,),
    "B07": (54, 56), "B08": (91, 90, 89), "B09": (87,), "B10": (84,), "B11": (108, 109),
    "B12": (108, 109), "B13": (109,), "B14": (94,), "B16": (109,), "B18": (112,),
}


def test_inventory_is_exhaustive_and_trusted_calls_are_disjoint():
    def stamp(names):
        return sha256("\n".join(sorted(names)).encode()).hexdigest()

    public = set(AGENT_FACING_TOOL_SCOPE_REQUIREMENTS)
    assert set(NAMES.values()) == public and len(public) == 120
    assert stamp(public - {NAMES["T035"], NAMES["T112"]}) == LEGACY
    assert stamp(public) == UNIFIED
    assert len(trusted.REVIEWED) == 38
    assert len(authoring.KEYS) == 11 and len(plans.KEYS) == 4
    functions = {k.removeprefix("agentbridge_skill_authoring_")
                 for k in set(authoring.KEYS) | authoring.OPENCLAW_KEYS}
    # The two managed settings use distinct read and write schemas. Samples own
    # both ends of the isolated trial, so a model cannot submit a forged result.
    for name in ("scopes", "preferences"):
        functions.remove(name + "_get")
        functions.remove(name + "_set")
        functions.add(name)
    functions.remove("sample")
    assert functions | {"test", "test_result"} == SKILL_ACTIONS.keys()
    assert set(trusted.REVIEWED) <= public
    assert set(plans.KEYS) == {NAMES[f"T{n}"] for n in range(104, 108)}
    text = ADMISSION.read_text(encoding="utf-8").split("## 内部调用隔离清单", 1)[1].split("## 防止漏接或越权", 1)[0]
    private = set(re.findall(r"`([a-z_0-9]+)`", text))
    assert len(private) == 74 and private.isdisjoint(public | set(authoring.KEYS) | authoring.OPENCLAW_KEYS)


def _bind_tasks(svc, monkeypatch):
    # The six-endpoint inventory is synthetic. Give each entry its own active private
    # route, identity, and client endpoint so that task admission can check all three.
    with store_transaction(svc.tasks) as db:
        entries = conversations.endpoints(db, OWNER)
        account = db.execute("SELECT account_id FROM workspace_accounts WHERE user_subject=?", (OWNER,)).fetchone()[0]
        for eid, item in entries.items():
            web = item["channel"] == "web"
            host = item["hostType"]
            sender = account if web else "7"
            bot = account if web else item["key"].split(":")[1]
            ref = "workspace:" + eid if web else ("agent:main:telegram:direct:7" if host == "openclaw"
                                                    else "agentbridge:telegram:" + str(uuid4()))
            endpoint, _ = svc.tasks.ensure_endpoint(
                user_subject=OWNER, agent_host=host, token_id=item["credential"], client_type=item["channel"],
                endpoint_key=item["key"], account_id=bot, external_subject=sender, conversation_ref=ref,
                route={} if web else {"accountId": bot, "channel": "telegram", "to": sender}, connection=db)
            db.execute("UPDATE client_endpoints SET endpoint_id=? WHERE endpoint_id=?", (eid, endpoint["endpoint_id"]))

    def inventory(db, subject):
        return {eid: (item["hostType"], item["instanceId"])
                for eid, item in conversations.endpoints(db, subject).items()}

    monkeypatch.setattr(conversation_pending, "endpoint_instances", inventory)
    monkeypatch.setattr(endpoint_instances, "endpoint_instances", inventory)
    session = svc.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref=OWNER)
    svc.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
    svc.session_states.save(session["session_id"], {"cookies": []})


@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("case,prompt", QUESTIONS, ids=[x[0] for x in QUESTIONS])
def test_original_question_reaches_its_entry(conversation, monkeypatch, end, case, prompt):
    svc, start, _ = conversation
    routes = [{**route, **dict.fromkeys(catalog.SWITCHES, True)}
              for route in json.loads(os.environ[catalog.ROUTES])]
    if case in ("B05", "B06"):
        routes = [dict(route, autonomy=True) for route in routes]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    with base.scenario(svc, OWNER, expanded=True) as lab:
        lab.select({})
        grant_permissions(svc.user_grants, OWNER, PERMISSIONS)
        IndependentDatabase(svc.home).grants.set(OWNER, list(CAPABILITIES), source_id=base.SOURCE)
        if case in ("B05", "B06"):
            _bind_tasks(svc, monkeypatch)
        _, reply = start(end, prompt, capture_open=True)
        assert not reply.get("proposals")
        if case in ("B15", "B17"):
            assert reply.get("directReply" if case == "B15" else "skillSystem")
            return
        keys = {t["name"] for t in reply["toolSession"]["tools"]}
        needed = {NAMES[f"T{n:03d}"] for n in REQUIRED[case]}
        if case in ("B05", "B06"):
            assert needed < keys and "oa_workflow_pending_list" in keys
            assert "selectionRef" not in str(reply["toolSession"]["tools"])
        else:
            assert needed <= keys and keys.isdisjoint(trusted.REVIEWED)
        if case == "B01":
            # Two legacy aliases resolve to the approved lamp tools. T100 has action-specific schemas.
            covered = keys | set(trusted.REVIEWED)
            if end.startswith("openclaw-"):
                assert authoring.OPENCLAW_KEYS <= keys
            else:
                assert authoring.OPENCLAW_KEYS.isdisjoint(keys)
            assert {NAMES["T068"], NAMES["T069"], *authoring.KEYS, *plans.KEYS} <= keys
            assert set(NAMES.values()) - covered == {NAMES[t] for t in ("T073", "T074", "T100")}


@pytest.mark.parametrize("key,parent", [("authoringManage", "authoring"), ("planManage", "plans")])
def test_management_switch_cannot_expand_another_identity(conversation, monkeypatch, key, parent):
    route = json.loads(os.environ[catalog.ROUTES])[0]
    host = {v: route[k] for k, v in catalog.MAPPING.items()}
    for flags in ({key: True}, {key: 1, parent: True}, {key: True, parent: False}):
        monkeypatch.setenv(catalog.ROUTES, json.dumps([{**route, **flags}]))
        assert not catalog.approved(OWNER, host)
    route.update({key: True, parent: True})
    monkeypatch.setenv(catalog.ROUTES, json.dumps([route]))
    assert catalog.approved(OWNER, host) == [route]
    assert not catalog.approved("unrelated", host)
    assert not catalog.approved(OWNER, {**host, "hostVersion": "obsolete"})


@pytest.mark.parametrize("source", ENDS)
@pytest.mark.parametrize("target", ENDS)
def test_original_task_reopens_at_the_same_unsubmitted_card(tmp_path, conversation, monkeypatch, source, target):
    from types import SimpleNamespace

    from tests.support.business_view_acceptance import HTTP_ORIGIN, SeeyonCentralAdapter
    from tests.support.card_material_acceptance import MaterialTransport, MaterialWorker
    from agentbridge.core import conversation_context
    from tests.test_conversation_lifecycle import current
    from tests.test_native_six_endpoints import _hash
    from tests.test_native_trusted_routes import finish, propose

    svc, start, _ = conversation
    _bind_tasks(svc, monkeypatch)
    transport = MaterialTransport(tmp_path / "synthetic-oa-views.json")
    transport.data["principal"] = OWNER
    svc.adapter = svc._adapters_by_system["oa"] = SeeyonCentralAdapter(base_url=f"{HTTP_ORIGIN}/seeyon/")
    svc._worker_factories_by_system["oa"] = lambda *_: MaterialWorker(transport)
    routes = [{**route, **dict.fromkeys(catalog.SWITCHES, True)}
              for route in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))

    def request(where, question, key):
        def begin(text):
            return start(where, text, capture_open=True)

        op, data = propose(begin, question, key)
        text, tid = finish(SimpleNamespace(service=svc), op, data)
        assert op("deliver", answerHash=_hash(text))["allowed"]
        if where.endswith("-telegram"):
            assert op("present", answerHash=_hash(text), messageIds=[start.next_message()],
                      complete=True, presentationVersion=2, partCount=1)["allowed"]
        if where.endswith("-web") or target.endswith("-web"):
            with store_transaction(svc.tasks) as db:
                cursor = conversations.cursor(db, OWNER)
                view = base._signed_web_view(db, svc, OWNER, cursor["active"])
                conversation_context.presented(db, OWNER, conversations.endpoints(db, OWNER),
                                               dict(context=view, expectedRevision=cursor["revision"]))
        return text, tid

    text, tid = request(source, "新建 OA 会议，2026-10-21 10:00 至 11:00", NAMES["T025"])
    assert tid and "尚未提交" in text
    before, status, sid = current(svc, tid)
    assert status["canCancel"]
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(r, trustedPrepare=False) for r in routes]))
    message, same = request(target, "查看原任务 " + before["code"], trusted.GET)
    assert same == tid and sid not in message and tid not in message
    after, status, original = current(svc, tid)
    assert (before["endpoint"], sid) == (after["endpoint"], original) == (source, sid)
    assert status["status"] == "waiting_user" and not transport.writes
    with svc.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM write_authorizations WHERE consumed_at IS NOT NULL").fetchone()
        assert not db.execute("SELECT 1 FROM operations WHERE capability_name LIKE '%.commit'").fetchone()
