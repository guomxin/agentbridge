"""Central OA pending operations using the real task/skill/interaction stores and a synthetic OA."""

import json
import time
from datetime import timedelta
from uuid import uuid4

import pytest

from agentbridge.core import actionable_results as actions
from agentbridge.core import conversation_pending as pending
from agentbridge.core import conversation_tasks, conversation_turns as turns, conversations
from agentbridge.core.conversation_decisions import Claim, digest
from agentbridge.core.store_transactions import store_transaction
from tests.authorization_fixtures import grant_permissions
from tests.support.adapter_versions import ROOT
from tests.support.latency_acceptance import (
    OWNER,
    LatencyAcceptanceFixture,
    LatencyContract,
)

QUERY = "查询我的 OA 待办"
ONE = "办理第 1 项待办"
TWO = "办理第 1、2 项待办"
CHOICE = {"skill_id": "oa-pending", "version": "1.5.3", "profile": "single"}


def register_fixture(fixture, monkeypatch):
    service = fixture.service
    version = json.loads((ROOT / "integrations/openclaw-agentbridge/package.json").read_text())["version"]
    host = {"agentHost": "openclaw", "hostInstanceId": "openclaw-gateway", "hostVersion": version}
    profile = json.loads((ROOT / "schemas/agent-host/v1/test-vectors.json").read_text())["profiles"][0][
        "value"
    ]
    profile.update(
        hostInstanceId=host["hostInstanceId"], implementation={"name": "openclaw", "version": version}
    )
    from agentbridge.core.mcp_identities import McpIdentityTokenStore

    identities = McpIdentityTokenStore(service.db_path)
    token = identities.issue(user_subject=OWNER, expected_principal_ref=OWNER, ttl_seconds=3600)["token_id"]
    service.set_task_plan_authority_resolver(
        lambda token, scopes: identities.resolve_client(token, required_scopes=scopes)
    )
    service.host_contract.negotiate(user_subject=OWNER, token_id=token, profile=profile)
    routes = {fixture.account["endpoint_id"]: {"generation": "first", "channel": "web", "credential": token}}
    monkeypatch.setattr(conversations, "endpoints", lambda db, subject: routes if subject == OWNER else {})
    with service.tasks._connect() as db:
        conversations.initialize(db)
        fixture.cid = conversations.create(db, OWNER, "shared", routes, list(routes))
        conversations.point(db, OWNER, "web", fixture.cid)
    fixture.host = host
    return host, token


@pytest.fixture
def lab(tmp_path, monkeypatch):
    fixture = LatencyAcceptanceFixture(
        tmp_path, seed=False, latency=LatencyContract(io_delay_seconds=0, worker_start_seconds=0)
    )
    service = fixture.service
    service.skills.save(
        "user:" + OWNER,
        {"oa-pending": {"profiles": ["single", "batch"]}},
        expected_revision=0,
        actor="test-admin",
        reason="Synthetic OA skill assignment",
    )
    fixture.oa.add_affair("synthetic-attendance-choice", profile="attendance_confirmation")
    host, token = register_fixture(fixture, monkeypatch)

    def attach(db, task, kind):
        assert pending.permitted(service, db, OWNER, task)
        assert db.execute("SELECT 1 FROM agent_task_coordinator_leases WHERE task_id=?", (task,)).fetchone()
        if kind != "query":
            assert service.skills.for_task(OWNER, task, db)["profile"] == kind

    def ask(text, choice=None, *, cid=fixture.cid, epoch=1, on_attach=attach, active=lambda: True):
        turn = str(uuid4())
        run = uuid4().hex
        with service.tasks._connect() as db:
            db.execute(
                """INSERT INTO conversation_turns(id,subject,conversation,epoch,endpoint,channel,instance,host,
                    request_key,input_hash,prompt,state,cursor_revision,created,deadline,run)
                    VALUES(?,?,?,?,?,'web','openclaw-default','openclaw',?,'hash',?,'running',1,1,?,?)""",
                (turn, OWNER, cid, epoch, fixture.account["endpoint_id"], turn, text, time.time() + 300, run),
            )
            row = dict(db.execute("SELECT * FROM conversation_turns WHERE id=?", (turn,)).fetchone())
        claim = Claim(row, run, text, choice, None)
        if "原任务" in text:
            return conversation_tasks.route(
                service,
                OWNER,
                token,
                host,
                claim,
                {"status": "ordinary"},
                {},
                text,
                actions._now().date(),
                active,
            )

        def bind(db, task, kind):
            conversation_tasks._attach(db, service, host, claim, task, kind)
            on_attach(db, task, kind)

        result = pending.start(service, OWNER, host, claim, still_active=active, attach=bind, choice=choice)
        with service.tasks._connect() as db:
            db.execute(
                "INSERT INTO conversation_decisions(turn,reply_hash) VALUES(?,?)",
                (turn, digest(result["reply"] + "\n任务编号 ABCD1234")),
            )
            db.execute(
                "UPDATE conversation_turns SET state='answered',answer=? WHERE id=?",
                (result["reply"] + "\n任务编号 ABCD1234", turn),
            )
            assert pending.permitted(service, db, OWNER, result["taskId"])
            assert not pending.permitted(service, db, "another-person", result["taskId"])
        return result

    def list_code(result):
        with service.tasks._connect() as db:
            code = db.execute("SELECT code FROM conversation_pending WHERE task=?", (result["taskId"],)).fetchone()[0]
        assert code not in result["reply"]
        return code

    fixture.list_code = list_code
    fixture.ask = ask
    try:
        yield fixture
    finally:
        fixture.close()


@pytest.mark.parametrize(
    ("message", "mode"),
    [
        (ONE, "single"),
        ("处理第一条 OA 待办", "single"),
        (TWO, "batch"),
        ("办理第 1 项和第 2 项待办", "batch"),
        ("不要办理第1项待办", None),
        ("办理第1项待办，并直接同意", None),
        ("办理第1至3项待办", None),
        ("办理第0项待办", None),
        ("办理第1项待办\n第2项", None),
        ("办理第1项待办?", None),
        ("办理第101项待办", None),
        ("列出我的 OA 待办", "query"),
        ("查询其他人的 OA 待办", None),
        ("办理第 1 2 项待办", None),
    ],
)
def test_closed_intent(message, mode):
    assert pending.intent(message) == mode


@pytest.mark.parametrize("invalidate", ["source", "permission", "conversation"])
def test_gateway_poll_during_query_completion_waits_for_the_signed_list(lab, monkeypatch, invalidate):
    service = lab.service
    dispatch = {"dispatch_id": uuid4().hex, "user_subject": OWNER}
    observed = []
    invoke = service.invoke

    def attach(db, task, kind):
        assert kind == "query"
        turn = db.execute("SELECT turn FROM conversation_pending WHERE task=?", (task,)).fetchone()[0]
        db.execute("UPDATE conversation_turns SET dispatch=? WHERE id=?", (dispatch["dispatch_id"], turn))
        dispatch["run"] = db.execute("SELECT run FROM conversation_turns WHERE id=?", (turn,)).fetchone()[0]

    def poll(run=None, *, ended=False):
        return turns.gateway_result(
            service.workspace, dispatch, run or dispatch["run"], service=service, ended=ended
        )

    def observe_completion(**kwargs):
        result = invoke(**kwargs)
        # A separate reader polls between completion of the OA call and
        # publication of the list. It must not return text or fail the run.
        observed.append((poll(), poll("another-run"), poll(ended=True)))
        return result

    monkeypatch.setattr(service, "invoke", observe_completion)
    result = lab.ask(QUERY, on_attach=attach)
    assert len(observed) == 1
    waiting, wrong, ended = observed[0]
    assert waiting is None
    assert wrong["state"] == ended["state"] == "error"
    final = poll()
    assert final["state"] == "final" and final["text"].startswith(result["reply"])
    if invalidate == "permission":
        grant_permissions(service.user_grants, OWNER, [])
    else:
        with store_transaction(service.tasks) as db:
            if invalidate == "source":
                db.execute("UPDATE conversation_pending SET source_hash='invalid' WHERE task=?", (result["taskId"],))
            else:
                conversations.point(db, OWNER, "web", None)
    assert poll() == {"type": "chat", "runId": dispatch["run"], "state": "error"}
    assert turns.web_text(service.workspace, dispatch, run=dispatch["run"], service=service) is None
    assert not lab.oa.writes


def test_workspace_gateway_progress_cannot_finish_an_oa_query_early(lab, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    service = lab.service
    store = service.workspace
    account = lab.account
    ready, resume = Event(), Event()
    with store._connect() as db:
        eid = account["endpoint_id"]
        route = conversations.endpoints(db, OWNER)[eid]
        route.update(
            id=eid, instanceId="openclaw-default", hostType="openclaw", label="Test", key=account["endpoint_key"]
        )
        view = conversations.view(db, OWNER, {eid: route}, service=service)
    invoke = service.invoke

    def read_once(**kwargs):
        result = invoke(**kwargs)
        if kwargs["capability_name"] == pending.CAPABILITY:
            assert not ready.is_set()
            ready.set()
            assert resume.wait(10)
        return result

    class Gateway:
        def call(self, method, params, **kwargs):
            assert method == "system.info"
            return {}

        def send_stream(self, **kwargs):
            key = kwargs["idempotency_key"]
            proof = dict(endpointKey=kwargs["endpoint_key"], requestKey=key, runId=key)
            yield dict(type="accepted", runId=key)

            def call(action, **data):
                return turns.host_call(
                    store, OWNER, route["credential"], lab.host, action, {**proof, **data}, service=service
                )

            with ThreadPoolExecutor(max_workers=1) as pool:
                try:
                    result = pool.submit(call, "open", message=QUERY, hasExtras=False, skillProtocol=1)
                    assert ready.wait(10)
                    yield dict(type="progress", kind="conversation", runId=key)
                finally:
                    resume.set()
                opened = result.result(timeout=10)
            proof.update(turnId=opened["turnId"], snapshotId=opened["snapshotId"])
            assert call("finish", answer=opened["directReply"])["allowed"]
            yield dict(type="chat", state="final", runId=key)

    monkeypatch.setattr(service, "invoke", read_once)
    monkeypatch.setattr(lab.app, "gateway", Gateway())
    events = list(lab.app.send_chat_stream(
        account, message=QUERY,
        conversation={"id": lab.cid, "revision": view["revision"], "context": view["context"]},
    ))
    assert ready.is_set() and resume.is_set()
    assert events[-1]["state"] == "final"
    with store._connect() as db:
        row = db.execute(
            """SELECT d.state AS delivery,d.attempt_count,d.retry_count,t.state,t.answer
               FROM conversation_turns t JOIN agent_host_dispatches d ON t.dispatch=d.dispatch_id
               WHERE t.conversation=?""", (lab.cid,)
        ).fetchall()
        assert len(row) == 1
        assert tuple(row[0])[:4] == ("completed", 1, 0, "answered")
        assert row[0]["answer"].startswith("OA 待办清单")
    assert not lab.oa.writes


@pytest.mark.parametrize(("text", "kind"), [(ONE, "single"), (TWO, "batch")])
def test_real_preparation_does_not_authorize_or_commit(lab, text, kind):
    original = lab.ask(QUERY)
    assert "第 1 项" in original["reply"] and "第 2 项" in original["reply"]
    assert original["skill"] is None
    result = lab.ask(text, {**CHOICE, "profile": kind})
    assert result["skill"]["profile"] == kind and result["skill"]["id"] == "oa-pending"
    assert result["skill"]["resources"][0]["path"] == "SKILL.md"
    assert result["taskId"] not in result["reply"] and "http" not in result["reply"]
    task = lab.service.tasks.get_task(result["taskId"], user_subject=OWNER)
    command = task["summary"]["command"]
    assert command["sourceTaskId"] == original["taskId"]
    assert command["skillHash"] == actions.REVIEWED_SKILL_HASH
    assert task["status"] == "waiting_user"
    with lab.service.tasks._connect() as db:
        rows = actions._source(db, OWNER, original["taskId"], command["operationIdSource"])[1]["items"]
        assert command["affairIds"] == [r["affair_id"] for r in rows[: 1 if kind == "single" else 2]]
        assert db.execute("SELECT count(*) FROM write_authorizations").fetchone()[0] == 0
    with pytest.raises(pending.PendingError, match="已有"):
        lab.ask(text)
    assert not lab.oa.writes


def test_no_inference_from_other_conversations_or_conflicting_lists(lab):
    with pytest.raises(pending.PendingError, match="没有匹配"):
        lab.ask(ONE)
    first = lab.ask(QUERY)
    for options in ({"cid": "other"}, {"epoch": 2}):
        with pytest.raises(pending.PendingError, match="没有匹配"):
            lab.ask(ONE, **options)
    second = lab.ask(QUERY)
    with pytest.raises(pending.PendingError, match="多份"):
        lab.ask(ONE)
    code = lab.list_code(first)
    with pytest.raises(pending.PendingError, match="没有匹配"):
        lab.ask(f"办理清单 {code} 第 1 项待办", cid="other")
    result = lab.ask(f"办理清单 {code.upper()} 第 1 项待办")
    task = lab.service.tasks.get_task(result["taskId"], user_subject=OWNER)
    assert task["summary"]["command"]["sourceTaskId"] == first["taskId"] != second["taskId"]


def test_original_order_and_exact_visible_selection(lab):
    lab.ask(QUERY)
    with pytest.raises(pending.PendingError, match="编号重复"):
        lab.ask("办理第 2、二 项待办")
    with pytest.raises(pending.PendingError, match="已显示"):
        lab.ask("办理第 99 项待办")
    with pytest.raises(pending.PendingError, match="不一致"):
        lab.ask(TWO, CHOICE)
    with pytest.raises(pending.PendingError, match="已变化"):
        lab.ask(ONE, {**CHOICE, "version": "1.0.0"})
    with pytest.raises(pending.PendingError):
        lab.ask(ONE, {"disabled": True})
    result = lab.ask("办理第 2、1 项待办")
    command = lab.service.tasks.get_task(result["taskId"], user_subject=OWNER)["summary"]["command"]
    rows = lab.service.operations.get(command["operationIdSource"])["result"]["items"]
    assert command["affairIds"] == [rows[1]["affair_id"], rows[0]["affair_id"]]


def test_unsafe_titles_do_not_renumber_other_rows_or_expose_secrets():
    unsafe = ["错误\n第 2 项", "标题\u202e1", "https://example.invalid/secret", "清单 abcdef12 第 2 项"]
    titles = [*unsafe, "合成审批"] + ["甲" * 100] * 95
    shown, visible = pending._list("1234abcd", [{"title": t} for t in titles])
    assert visible and min(visible) == 5 and max(visible) < 100
    assert "第 5 项" in shown and "其余事项未显示" in shown
    assert all(title not in shown for title in unsafe)


@pytest.mark.parametrize("legacy", [True, False])
def test_labeled_pending_list_keeps_signed_ordinal_evidence_across_guidance_changes(legacy):
    items = [{"title": "标题 https://hidden.invalid"}, {"title": "补签申请单"}]
    answer, visible = pending._list(None, items, labeled=True, legacy=legacy)
    assert visible == {2}
    assert ("办理第 2 项" if legacy else "办理第 X 项") in answer
    source = {"answer": answer, "reply_hash": digest(answer)}
    assert pending._visible(source, items) == {2}
    with pytest.raises(pending.PendingError):
        pending._visible({**source, "answer": answer + "伪造"}, items)


@pytest.mark.parametrize("fault", ["expired", "reordered", "answer", "incomplete", "cancelled", "erased"])
def test_unreliable_origins_are_not_replaced_by_a_fresh_read(lab, fault, monkeypatch):
    task = lab.ask(QUERY)["taskId"]
    with lab.service.tasks._connect() as db:
        source = db.execute("SELECT * FROM conversation_pending WHERE task=?", (task,)).fetchone()
        if fault == "expired":
            when = (actions._now() - timedelta(minutes=11)).isoformat()
            db.execute(
                "UPDATE operations SET finished_at=? WHERE operation_id=?", (when, source["operation"])
            )
            assert pending.permitted(lab.service, db, OWNER, task)
        elif fault in {"answer", "cancelled"}:
            db.execute(
                "UPDATE conversation_turns SET state=?,answer=? WHERE id=?",
                ("answered" if fault == "answer" else "stopped", "伪造清单", source["turn"]),
            )
        elif fault == "erased":
            pending.erase(db, lab.cid)
            assert not pending.permitted(lab.service, db, OWNER, task)
        else:
            result = lab.service.operations.get(source["operation"])["result"]
            if fault == "reordered":
                result["items"].reverse()
            else:
                result["coverage"]["status"] = "partial"
            db.execute(
                "UPDATE operations SET result_json=? WHERE operation_id=?",
                (json.dumps(result), source["operation"]),
            )
            assert not pending.permitted(lab.service, db, OWNER, task)
    monkeypatch.setattr(lab.service, "invoke", lambda **kw: pytest.fail("no fallback query or preparation"))
    with pytest.raises(pending.PendingError):
        lab.ask(ONE)


@pytest.mark.parametrize("fault", ["identity", "generation", "grants"])
def test_original_authority_is_checked_again_on_read_and_selection(lab, fault):
    task = lab.ask(QUERY)["taskId"]
    with lab.service.tasks._connect() as db:
        if fault == "grants":
            grants = lab.service.user_grants
            original = grants.get(OWNER)["permissions"]
            grant_permissions(grants, OWNER, [])
            grant_permissions(grants, OWNER, original)
        elif fault == "generation":
            db.execute("UPDATE sessions SET authority_generation=authority_generation+1 WHERE system_id='oa'")
        else:
            db.execute("UPDATE sessions SET downstream_principal_ref='other' WHERE system_id='oa'")
        assert not pending.permitted(lab.service, db, OWNER, task)
    with pytest.raises(pending.PendingError):
        lab.ask(ONE)


def test_rejected_attach_rolls_back_task_lease_command_and_skill(lab):
    lab.ask(QUERY)

    def fail(*args):
        raise PermissionError()

    def counts():
        with lab.service.tasks._connect() as db:
            return [
                db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in (
                    "agent_tasks",
                    "agent_task_coordinator_leases",
                    "conversation_pending",
                    "skill_bindings",
                    "task_events",
                    "operations",
                )
            ]

    before = counts()
    with pytest.raises(pending.PendingError):
        lab.ask(ONE, on_attach=fail)
    with pytest.raises(pending.PendingError):
        lab.ask(TWO, active=lambda: False)
    assert counts() == before
    assert not lab.oa.writes


def _private_command(lab, index):
    case = lab.add_query_case(case_key=uuid4().hex)
    source = lab.app.actionable_results(lab.account, case["task_id"])[0]
    return actions.queue_preparation(
        lab.service,
        lab.account,
        case["task_id"],
        {
            "operationId": source["operationId"],
            "targetKeys": [source["targets"][index]["targetKey"]],
            "requestKey": uuid4().hex,
        },
    )


def test_shared_queue_is_never_adopted_by_private_runtime_snapshots(lab, monkeypatch):
    service = lab.service
    received = _interrupted(lab, monkeypatch)
    private = _private_command(lab, 1)
    for clear in (False, True):
        if clear:
            with service.tasks._connect() as db:
                conversation_tasks.erase(db, lab.cid)
        for registration in (lab.host, None):
            queue = actions.pending_preparations(service, OWNER, limit=1, registration=registration)
            assert [c["taskId"] for c in queue] == [private["taskId"]]
        with pytest.raises(PermissionError):
            service.tasks.require_private_coordinator(OWNER, received["task_id"])
        service.tasks.require_private_coordinator(OWNER, private["taskId"])
    assert not lab.oa.writes


def test_private_recovery_and_implicit_continuation_ignore_shared_cards_after_clear(lab):
    service, account = lab.service, lab.account
    private = _private_command(lab, 1)
    result = actions.execute_preparation(
        service,
        OWNER,
        private["taskId"],
        private["commandKey"],
        runtime_context={"endpointId": account["endpoint_id"]},
    )
    assert result["status"] == "requires_user_action"
    lab.ask(QUERY)
    task_id = lab.ask(ONE)["taskId"]
    origin = {"user_subject": OWNER, "agent_host": "openclaw", "endpoint_key": account["endpoint_key"]}
    lease = {"user_subject": OWNER, "task_id": task_id, "registration": lab.host}
    for clear in (False, True):
        if clear:
            with service.tasks._connect() as db:
                conversation_tasks.erase(db, lab.cid)
        for all_endpoints in (False, True):
            recovered = service.recover_host_tasks(**origin, include_user_endpoints=all_endpoints, limit=1)
            assert [r["task"]["taskId"] for r in recovered["recoveries"]] == [private["taskId"]]
        listed = service.list_host_tasks(**origin, active_only=True, limit=1)
        assert [t["taskId"] for t in listed["tasks"]] == [private["taskId"]]
        selected = service.resolve_host_task_continuation(**origin, prefer_latest=True, limit=1)
        assert selected["task"]["taskId"] == private["taskId"]
        with pytest.raises(PermissionError):
            service.resolve_host_task_continuation(**origin, task_id=task_id)
        with pytest.raises(PermissionError):
            service.acquire_host_coordinator_lease(**lease, takeover=True)
        with pytest.raises(PermissionError):
            service.release_host_coordinator_lease(**lease)
        # The owner's exact original card and centrally held lease remain valid.
        assert service.assert_host_coordinator_lease(**lease)["version"] == 1
        snapshot = service.get_host_task_snapshot(**origin, task_id=task_id)
        assert snapshot["task"]["taskId"] == task_id
        assert snapshot["interaction"]["state"] == "pending"
    assert not lab.oa.writes


def test_private_mcp_cannot_consume_a_cached_shared_interaction_or_command(lab):
    from tests.test_central_mcp import CentralMcpFixture, CentralMcpTests

    lab.ask(QUERY)
    task_id = lab.ask(ONE)["taskId"]
    task = lab.service.tasks.get_task(task_id, user_subject=OWNER)
    with CentralMcpFixture() as (service, _store, token, client):
        service.tasks.task_id_for_interaction.return_value = task_id
        service.interaction_required_scopes.return_value = []
        service.tasks.require_private_coordinator.side_effect = lambda _, tid: (
            lab.service.tasks.require_private_coordinator(OWNER, tid)
        )
        meta = {
            "io.agentbridge/host-context": {"version": "1", **lab.host},
            "io.agentbridge/task": {"taskId": task_id, "coordinatorLeaseVersion": "1"},
        }
        for i, (name, args) in enumerate(
            (
                (
                    "agentbridge_host_task_prepare",
                    {
                        "task_id": task_id,
                        "command_key": task["summary"]["command"]["commandKey"],
                        "session_key": lab.account["openclaw_session_key"],
                        "endpoint_key": lab.account["endpoint_key"],
                    },
                ),
                ("agentbridge_interaction_resume", {"interaction_id": task["current_interaction_id"]}),
            )
        ):
            response = CentralMcpTests._request(
                client,
                "tools/call",
                request_id=8600 + i,
                token=token,
                params={"name": name, "arguments": args, "_meta": meta},
            )
            assert response.json()["result"]["isError"]
        assert service.tasks.require_private_coordinator.call_count == 2
        service.prepare_host_task.assert_not_called()
        service.resume_interaction.assert_not_called()


def _interrupted(lab, monkeypatch, message=ONE):
    lab.ask(QUERY)
    received = {}

    def interrupted(**request):
        received.update(request)
        raise TimeoutError("crash before coordinator invocation")

    with monkeypatch.context() as isolated:
        isolated.setattr(lab.service, "prepare_host_task", interrupted)
        with pytest.raises(TimeoutError):
            lab.ask(message)
    with lab.service.tasks._connect() as db:
        db.execute(
            "UPDATE conversation_turns SET state='stopped',prompt='' WHERE id=?",
            (received["runtime_context"]["requestId"],),
        )
    return {
        "task_id": received["task_id"],
        "registration": received["registration"],
        "lease_version": received["runtime_context"]["coordinatorLeaseVersion"],
        "still_active": lambda: True,
    }


@pytest.mark.parametrize("message", [ONE, TWO])
def test_recover_only_untouched_frozen_prepare(lab, monkeypatch, message):
    args = _interrupted(lab, monkeypatch, message)
    service, tid = lab.service, args["task_id"]
    before = service.tasks.get_task(tid, user_subject=OWNER)
    response = pending.recover(service, OWNER, **args)
    assert response and "尚未提交" in response
    after = service.tasks.get_task(tid, user_subject=OWNER)
    assert after["status"] == "waiting_user"
    assert before["summary"]["command"]["intentHash"] == after["summary"]["command"]["intentHash"]
    assert after["current_interaction_id"]
    assert pending.recover(service, OWNER, **args) is None
    assert not lab.oa.writes
    with service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM write_authorizations").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM conversation_business_tasks").fetchone()[0] == 2


def test_recovery_only_expires_a_proven_unstarted_task(lab, monkeypatch):
    args = _interrupted(lab, monkeypatch)
    service, tid = lab.service, args["task_id"]
    command = service.tasks.get_task(tid, user_subject=OWNER)["summary"]["command"]
    with service.tasks._connect() as db:
        db.execute(
            "UPDATE operations SET finished_at=? WHERE operation_id=?",
            ((actions._now() - timedelta(minutes=11)).isoformat(), command["operationIdSource"]),
        )
    response = pending.recover(service, OWNER, **args)
    assert response and "过期" in response
    task = service.tasks.get_task(tid, user_subject=OWNER)
    assert task["status"] == task["summary"]["command"]["state"] == "failed"
    assert not task["current_operation_id"] and not task["current_interaction_id"]
    assert pending.recover(service, OWNER, **args) is None
    code = lab.list_code(lab.ask(QUERY))
    replacement = lab.ask(f"办理清单 {code} 第 1 项待办")
    assert replacement["taskId"] != tid
    assert service.tasks.get_task(replacement["taskId"], user_subject=OWNER)["status"] == "waiting_user"
    assert not lab.oa.writes


def test_explicit_resume_renews_the_original_lease_and_view_does_not_prepare(lab, monkeypatch):
    tid = _interrupted(lab, monkeypatch)["task_id"]
    service = lab.service
    with service.tasks._connect() as db:
        code = db.execute("SELECT code FROM conversation_business_tasks WHERE task_id=?", (tid,)).fetchone()[
            0
        ]
        db.execute(
            "UPDATE agent_task_coordinator_leases SET expires_at=? WHERE task_id=?",
            ((actions._now() - timedelta(seconds=10)).isoformat(), tid),
        )
    assert code not in lab.ask(f"查看原任务 {code}")["reply"]
    assert service.tasks.get_task(tid, user_subject=OWNER)["current_interaction_id"] is None
    reply = lab.ask(f"继续原任务 {code}")["reply"]
    assert "尚未提交" in reply and code not in reply
    assert service.tasks.get_task(tid, user_subject=OWNER)["status"] == "waiting_user"
    assert not lab.oa.writes


@pytest.mark.parametrize(
    "fault",
    [
        "wrong_registration",
        "lease",
        "revoked",
        "different_oa",
        "mutated_source",
        "changed_mode",
        "cleared",
        "no_longer_live",
        "unlinked_operation",
        "past_interaction",
        "other_event",
        "unknown_after_expiry",
    ],
)
def test_no_recovery_without_original_authority_and_pristine_task(lab, monkeypatch, fault):
    args = _interrupted(lab, monkeypatch)
    service, tid = lab.service, args["task_id"]
    task = service.tasks.get_task(tid, user_subject=OWNER)
    command = task["summary"]["command"]
    with service.tasks._connect() as db:
        if fault == "wrong_registration":
            args["registration"]["registrationId"] = uuid4().hex
        elif fault == "lease":
            args["lease_version"] += 1
        elif fault == "revoked":
            grant_permissions(service.user_grants, OWNER, [])
        elif fault == "different_oa":
            db.execute("UPDATE sessions SET authority_generation=authority_generation+1 WHERE system_id='oa'")
        elif fault == "mutated_source":
            db.execute("UPDATE conversation_turns SET answer='已变更' WHERE state='answered'")
        elif fault == "changed_mode":
            service.skills.save(
                "user:" + OWNER,
                {"oa-pending": {"profiles": ["batch"]}},
                expected_revision=1,
                actor="test-admin",
                reason="Synthetic mode change",
            )
        elif fault == "cleared":
            conversation_tasks.erase(db, lab.cid)
        elif fault == "no_longer_live":
            live = iter([True, False])
            args["still_active"] = lambda: next(live)
        elif fault == "other_event":
            service.tasks._append_event(
                db,
                task_id=tid,
                user_subject=OWNER,
                event_type="task.operation.linked",
                payload={},
                causation_ref="other",
                created_at=actions._now().isoformat(),
            )
        elif fault == "past_interaction":
            db.execute(
                "INSERT INTO task_interactions(task_id,interaction_id,user_subject,linked_at) VALUES(?,?,?,?)",
                (tid, uuid4().hex, OWNER, actions._now().isoformat()),
            )
        else:
            operation, _ = service.operations.create(
                user_subject=OWNER,
                capability_name=command["capabilityName"],
                capability_version=command["capabilityVersion"],
                input_summary=command["arguments"],
                idempotency_key=f"workspace-prepare:{tid}:{command['commandKey']}",
            )
            if fault == "unknown_after_expiry":
                service.operations.mark_unknown(
                    operation["operation_id"], code="RESULT_UNKNOWN", message="synthetic lost receipt"
                )
                db.execute(
                    "UPDATE operations SET finished_at=? WHERE operation_id=?",
                    ((actions._now() - timedelta(minutes=11)).isoformat(), command["operationIdSource"]),
                )
    monkeypatch.setattr(service, "prepare_host_task", lambda **kw: pytest.fail("must not start a prepare"))
    assert pending.recover(service, OWNER, **args) is None
    assert service.tasks.get_task(tid, user_subject=OWNER)["status"] == "active"
    assert not lab.oa.writes
