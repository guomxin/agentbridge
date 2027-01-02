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
    assert set(NAMES.values()) == public and len(public) == 122
    assert NAMES["T121"] == "oa_research_project_approval_prepare"
    assert NAMES["T122"] == "oa_config_library_approval_prepare"
    baseline = public - {NAMES["T121"], NAMES["T122"]}
    assert stamp(baseline - {NAMES["T035"], NAMES["T112"]}) == LEGACY
    assert stamp(baseline) == UNIFIED
    assert {NAMES["T121"], NAMES["T122"]} <= set(trusted.REVIEWED)
    assert len(trusted.REVIEWED) == 40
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
    assert len(private) == 76 and private.isdisjoint(public | set(authoring.KEYS) | authoring.OPENCLAW_KEYS)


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


@pytest.mark.parametrize("end", ENDS)
def test_autonomy_private_calls_cannot_be_discovered_submitted_or_planned(conversation, monkeypatch, end):
    from agentbridge.core.central_service import _TRUSTED_WRITE_COMMITS
    from agentbridge.core.task_plan_validation import PlanValidationError
    from tests.test_native_cross_endpoint import _checked

    text = ADMISSION.read_text(encoding="utf-8").split("## 内部调用隔离清单", 1)[1].split("## 防止漏接或越权", 1)[0]
    private = set(re.findall(r"`([a-z_0-9]+)`", text))
    commits = set(re.findall(r"`([a-z_0-9]+)`", text.split("### 直接提交接口")[1].split("### 私有恢复")[0]))
    aliases = {"oa.attendance_confirmation.confirm": "oa_attendance_confirm",
               "smartlight.alarm.dispose": "smartlight_rtu_alarm_dispose"}
    registered = set(_TRUSTED_WRITE_COMMITS)
    assert len(registered) == 36 and len(commits) == 35 and len(private) == 76
    assert {aliases.get(k, k.replace(".", "_")) for k in registered - {"oa.meeting.reply"}} == commits
    svc, start, _ = conversation
    routes = [dict(route, autonomy=True, **dict.fromkeys(catalog.SWITCHES, True))
              for route in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    with base.scenario(svc, OWNER, expanded=True) as lab:
        lab.select({})
        grant_permissions(svc.user_grants, OWNER, PERMISSIONS)
        IndependentDatabase(svc.home).grants.set(OWNER, list(CAPABILITIES), source_id=base.SOURCE)
        _bind_tasks(svc, monkeypatch)
        op, opened = start(end, "列出我可以使用的业务工具")
        proof = _checked(op, opened)
        index = {tool["name"]: tool for tool in opened["toolSession"]["tools"]}
        forbidden = private | registered | {name.replace(".", "_") for name in registered}
        assert forbidden.isdisjoint(index)
        for key in sorted(forbidden):
            with pytest.raises(ValueError):
                catalog.validate(index, key, {})
            with pytest.raises(PlanValidationError) as error:
                svc.task_plan_required_scopes(dict(schemaVersion="agentbridge.task-plan.proposal.v2",
                    constraints=dict(temporal=dict(kind="all")),
                    goal="合成隔离测试", steps=[dict(stepKey="sample", kind="capability", capabilityName=key,
                                                 arguments={})]))
            assert error.value.code == "PLAN_CAPABILITY_NOT_ALLOWED"
            denied = op("toolStep", **proof, batchId=uuid4().hex,
                        calls=[dict(key=key, args={}, callId=uuid4().hex, nativeId=uuid4().hex)])
            assert denied.get("allowed") is False, key
        with svc.workspace._connect() as db:
            assert not db.execute("SELECT 1 FROM conversation_tool_calls WHERE turn=?", (opened["turnId"],)).fetchone()
        assert op("finish", **proof, answer="本轮未调用业务工具。")["allowed"]


def _register_synthetic_read(svc, monkeypatch):
    """R17. Only register a read, its permission, schema and public projection."""
    from dataclasses import replace
    from agentbridge.core import conversation_tool_field as field
    from agentbridge.core import conversation_tool_field_projection as projection, user_grants

    tag = uuid4().hex[:8]
    capability = f"smartlight.panel.t{tag}"
    key, name, value = capability.replace(".", "_"), f"station_{tag}", f"height_{tag}"
    schema = dict(type="object", properties={name: dict(type="string")}, required=[name], additionalProperties=False)
    spec = replace(svc.registry.get("smartlight.runtime.overview"), name=capability,
                   input_schema=schema, description="读取编号对应的合成灯架高度（厘米）。",
                   output_schema=dict(type="object", properties={value: dict(type="integer")}))
    svc.registry.register(spec)
    monkeypatch.setitem(field._REGISTERED["smartlight"]._specs, capability, spec)
    monkeypatch.setitem(field._DESCRIPTIONS, key, spec.description)
    monkeypatch.setitem(field._READS, key, capability)
    monkeypatch.setattr(field, "KEYS", field.KEYS | {key})
    monkeypatch.setitem(projection._SHAPES, capability, projection._fields(value))
    for mapping, item in ((user_grants.CAPABILITY_PERMISSIONS, capability), (user_grants.TOOL_PERMISSIONS, key)):
        monkeypatch.setitem(mapping, item, "smartlight.alarm.read")
    return capability, key, name, value


@pytest.mark.parametrize("source,target", list(zip(ENDS, ENDS[3:] + ENDS[:3])))
def test_new_registered_read_preserves_result_across_hosts(conversation, monkeypatch, source, target):
    from tests.test_native_cross_endpoint import _checked, _step, _finish
    svc, start, visible = conversation
    cap, key, name, value = _register_synthetic_read(svc, monkeypatch)
    calls = []

    def invoke(**kwargs):
        calls.append((kwargs["capability_name"], kwargs["arguments"]))
        return dict(status="succeeded", result={value: 173, "private": "private-marker"})

    monkeypatch.setattr(svc, "invoke", invoke)
    routes = [dict(route, autonomy=True, smartlight=True) for route in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    query = "查编号 K7 的灯架高度。"
    op, reply = start(source, query)
    reply, result = _step(op, reply, key, {name: "K7"})
    assert result == {value: 173}
    _finish(op, reply, "K7 高 173 厘米。")
    op, follow = start(target, "把刚才的高度换算成米，不用再查。")
    assert follow["toolSession"]["history"][-1]["answer"] == "K7 高 173 厘米。"
    _finish(op, follow, "1.73 米。")
    assert visible()[-1] == "1.73 米。"
    grant_permissions(svc.user_grants, OWNER, set(PERMISSIONS) - {"smartlight.alarm.read"})
    op, blocked = start(source, query)
    assert key not in {t["name"] for t in blocked["toolSession"]["tools"]}
    denied = op("toolStep", **_checked(op, blocked), batchId=uuid4().hex,
                calls=[dict(key=key, args={name: "K7"}, nativeId=uuid4().hex, callId=uuid4().hex)])
    assert denied["allowed"] is False
    assert calls == [(cap, {name: "K7"})]


@pytest.mark.parametrize("end", ENDS)
def test_first_page_retains_status_and_watch_with_filtered_database_grants(conversation, monkeypatch, end):
    svc, start, _ = conversation
    routes = [dict(route, autonomy=True, **dict.fromkeys(catalog.SWITCHES, True))
              for route in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    with base.scenario(svc, OWNER, expanded=True) as lab:
        lab.select({})
        grant_permissions(svc.user_grants, OWNER, PERMISSIONS)
        allowed = [cap for cap in CAPABILITIES if cap != "database.comments.analyze"]
        IndependentDatabase(svc.home).grants.set(OWNER, allowed, source_id=base.SOURCE)
        _bind_tasks(svc, monkeypatch)
        _, reply = start(end, "列出我可以查询的业务", capture_open=True)
        index = {t["name"]: t for t in reply["toolSession"]["tools"]}
        assert {NAMES[t] for t in ("T053", "T094", "T108", "T109", "T112")} <= index.keys()
        assert "database.comments.analyze" not in str(index)


@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("case,prompt", QUESTIONS, ids=[x[0] for x in QUESTIONS])
def test_autonomous_original_question_does_not_dispatch_before_model(conversation, monkeypatch, end, case, prompt):
    from agentbridge.core import conversation_decisions as decisions

    def unexpected(*args, **kwargs):
        pytest.fail("business dispatch before host decision")

    svc, start, _ = conversation
    routes = [dict(route, autonomy=True, **dict.fromkeys(catalog.SWITCHES, True))
              for route in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    with base.scenario(svc, OWNER, expanded=True) as lab:
        lab.select({})
        grant_permissions(svc.user_grants, OWNER, PERMISSIONS)
        IndependentDatabase(svc.home).grants.set(OWNER, list(CAPABILITIES), source_id=base.SOURCE)
        _bind_tasks(svc, monkeypatch)
        monkeypatch.setattr(svc, "invoke", unexpected)
        monkeypatch.setattr(decisions, "claim", unexpected)
        monkeypatch.setattr(decisions, "resolve_claim", unexpected)
        from tests.test_native_cross_endpoint import _checked

        op, reply = start(end, prompt)
        assert not {"proposals", "skillSystem", "directReply"}.intersection(reply)

        def navigate(key, args):
            nonlocal reply
            batch = dict(batchId=uuid4().hex, **_checked(op, reply),
                         calls=[dict(key=key, args=args, callId=uuid4().hex, nativeId=uuid4().hex)])
            reply = op("toolStep", **batch)
            assert reply == op("toolStep", **batch)
            return json.loads(reply["toolSession"]["groups"][-1]["results"][0]["content"])

        names = {t["name"] for t in reply["toolSession"]["tools"]}
        # The full-access first page must expose these distinct reads on every
        # host and channel, independent of the wording or the requested domain.
        assert {NAMES[t] for t in ("T053", "T094", "T108", "T109", "T112")} <= names
        expected = REQUIRED | {"B15": (101,), "B17": (108, 109)}
        required = {NAMES[f"T{n:03d}"] for n in expected[case]}
        if required - names:
            navigate("describe", {"keys": sorted(required)})
            names = {t["name"] for t in reply["toolSession"]["tools"]}
        assert required <= names
        if case == "B01":
            names = set()
            while True:
                page = navigate("discover", {"offset": len(names)})
                for item in page["items"]:
                    assert item["name"] not in names
                    names.add(item["name"])
                if "nextOffset" not in page:
                    break
                assert page["nextOffset"] == len(names)
            # Leakage names are compatibility spellings, never separate choices.
            # Authoring uses distinct action schemas rather than a raw MCP union.
            assert set(NAMES.values()) - names == {NAMES[t] for t in ("T073", "T074", "T100")}
            assert set(authoring.KEYS) | set(authoring.OPENCLAW_KEYS) <= names
