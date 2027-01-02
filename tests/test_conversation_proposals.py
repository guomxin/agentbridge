"""Comprehensive B1-1 regression suite: single-step host semantic proposals & central zero-trust adjudication.

Uses real central SQLite stores, real conversation_turns.host_call, real OA pending/worklog
planners, and real independent Taihua log sources (zero writes, zero card commits).
"""

from __future__ import annotations

from datetime import date, datetime
from hashlib import sha256
import json
import time
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from agentbridge.core import conversation_context as ctx_store
from agentbridge.core import conversation_controls as controls
from agentbridge.core import conversation_decisions as decisions
from agentbridge.core import conversation_heads as heads
from agentbridge.core import conversation_pending as pending
from agentbridge.core import conversation_proposals as proposals
from agentbridge.core import conversation_turns as turns
from agentbridge.core import conversations as conv
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.core.store_transactions import store_transaction
from agentbridge.core.workspace_sync_diagnostics import unified_conversation_summary
from tests import test_plan_write_boundaries as boundaries
from tests.support.adapter_versions import ROOT
from tests.support.latency_acceptance import OWNER as OA_OWNER
from tests.support.latency_acceptance import LatencyAcceptanceFixture, LatencyContract
from tests.support.skill_three_host_scenarios import SOURCE, scenario
from tests.test_workspace import _create_account, _service

_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _openclaw_host():
    version = json.loads((ROOT / "integrations/openclaw-agentbridge/package.json").read_text())["version"]
    return {"agentHost": "openclaw", "hostInstanceId": "openclaw-gateway", "hostVersion": version}


def _negotiate_openclaw(service, subject: str, token: str, host: dict):
    profile = json.loads((ROOT / "schemas/agent-host/v1/test-vectors.json").read_text())["profiles"][0]["value"]
    profile.update(
        hostInstanceId=host["hostInstanceId"],
        implementation={"name": "openclaw", "version": host["hostVersion"]},
    )
    service.host_contract.negotiate(user_subject=subject, token_id=token, profile=profile)


def _signed_web_view(db, service, subject: str, cid: str):
    status = conv.cursor(db, subject)
    row_c = db.execute("SELECT epoch FROM conversations WHERE id=? AND subject=?", (cid, subject)).fetchone()
    epoch = row_c["epoch"]
    answered = db.execute(
        """SELECT * FROM conversation_turns
           WHERE subject=? AND conversation=? AND epoch=? AND state='answered'
           ORDER BY ticket""",
        (subject, cid, epoch),
    ).fetchall()
    visible = []
    from agentbridge.core import conversation_tasks as tasks

    for t in answered:
        try:
            task = tasks.describe(db, service, t)
        except PermissionError:
            continue
        visible.append((t, task))
    return ctx_store.web_view(db, status, subject, cid, epoch, visible)


def _enqueue_and_open(
    service,
    subject: str,
    cid: str,
    endpoint_id: str,
    endpoint_key: str,
    host: dict,
    token: str,
    message: str,
    *,
    account_id: str | None = None,
    proposal_protocol: int | None = 1,
    tool_route: dict | None = None,
    input_budget: int | None = None,
    choice: dict | None = None,
    turn_limits: dict | None = None,
    with_view: bool = True,
    created_ts: float | None = None,
):
    req_key = turns.web_key(f"req-{uuid4().hex[:12]}")
    with store_transaction(service.workspace) as db:
        if account_id is None:
            row_ep = db.execute(
                "SELECT account_id FROM client_endpoints WHERE endpoint_id=? AND user_subject=?",
                (endpoint_id, subject),
            ).fetchone()
            assert row_ep and row_ep["account_id"]
            account_id = row_ep["account_id"]
        dispatch_rec, _ = service.workspace._create_host_dispatch_in_connection(
            db,
            account_id=account_id,
            user_subject=subject,
            agent_host=host["agentHost"],
            instance_id="openclaw-default",
            host_binding_ref=endpoint_key,
            origin_endpoint_id=endpoint_id,
            conversation_ref=f"conv:{req_key}",
            message_key=f"conversation:{req_key}",
            payload_hash=sha256(message.encode("utf-8")).hexdigest(),
            idempotency_key=req_key,
            attachment_refs=[],
            deadline_seconds=60,
        )
        dispatch_id = dispatch_rec["dispatch_id"]
        db.execute(
            """UPDATE agent_host_dispatches
               SET claim_token=?, state='dispatching', accepted_run_id=?, request_sent_at=datetime('now')
               WHERE dispatch_id=?""",
            (f"tok-{dispatch_id}", req_key, dispatch_id),
        )
        dispatch = {
            "dispatch_id": dispatch_id,
            "origin_endpoint_id": endpoint_id,
            "instance_id": "openclaw-default",
            "idempotency_key": req_key,
        }
        view = _signed_web_view(db, service, subject, cid) if with_view else None
        turns.enqueue_web(db, subject, cid, dispatch, message, choice=choice, context=view, turn_limits=turn_limits)
        if created_ts is not None:
            db.execute(
                "UPDATE conversation_turns SET created=? WHERE dispatch=?",
                (created_ts, dispatch_id),
            )
    open_data = {
        "requestKey": req_key,
        "endpointKey": endpoint_key,
        "runId": req_key,
        "message": message,
        "hasExtras": False,
        "skillProtocol": 1,
        "contextProtocol": 1,
    }
    if input_budget is not None:
        open_data["inputBudget"] = input_budget
    if tool_route is not None:
        open_data.update(toolProtocol=1, toolRoute=tool_route)
    if proposal_protocol is not None:
        open_data["proposalProtocol"] = proposal_protocol
    opened = turns.host_call(service.workspace, subject, token, host, "open", open_data, service=service)
    return req_key, opened


def _open_predecessor(service, subject, *args, **kwargs):
    request, reply = _enqueue_and_open(service, subject, *args, **kwargs)
    assert "proposals" not in reply
    if kwargs.get("proposal_protocol", 1) == 1 and not kwargs.get("choice"):
        _seed_issued(service, subject, reply, kwargs.get("input_budget"))
    return request, reply


def _seed_issued(service, subject, reply, budget=None):
    """Resume fixed previous-generation fixtures through the real claim and authority checks."""
    if "turnId" not in reply or {"directReply", "skillSystem", "toolSession", "media"} & reply.keys():
        return
    from agentbridge.core import conversation_compaction as compact
    with store_transaction(service.workspace) as db:
        row = dict(db.execute("SELECT * FROM conversation_turns WHERE id=?", (reply["turnId"],)).fetchone())
        if not proposals.skills.allows_proposals(row["prompt"], None, None):
            return
        if subject == OA_OWNER:
            offered = ["oa_pending_lookup"]
            if pending.latest_query(db, row):
                offered.append("oa_pending_detail")
            if proposals.enabled("task-actions"):
                offered.append("oa_pending_prepare")
        elif subject in ("log-proposal-owner", "log-fixture"):
            offered = ["taihua_log_query"]
        else:
            offered = ["oa_work_log_preview", "oa_work_log_prepare"]
        db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,
            '$.proposalProtocol',1,'$.proposalsOffered',json(?),'$.inputBudget',?,'$.contextProtocol',1)
            WHERE turn=?""", (json.dumps(offered), budget or compact.INPUT_BYTES, reply["turnId"]))
    tool = proposals.VIRTUAL_TOOL_NAME
    reply["proposals"] = dict(version=1, toolName=tool, actions=[dict(action=a) for a in offered],
        tool=dict(name=tool, description="存量提案", parameters=dict(type="object")),
        promptHint="[[AGENTBRIDGE_PROPOSE: title_keyword item_numbers " + " ".join(offered))


def _host_op(service, subject, token, host, endpoint_key, req_key, action, **extra):
    payload = {"requestKey": req_key, "endpointKey": endpoint_key, "runId": req_key, **extra}
    reply = turns.host_call(service.workspace, subject, token, host, action, payload, service=service)
    if action in ("finish", "stop") and reply.get("allowed") is True:
        with store_transaction(service.workspace) as db:
            db.execute(
                "UPDATE agent_host_dispatches SET state=? WHERE user_subject=? AND idempotency_key=?",
                ("completed" if action == "finish" else "stopped", subject, req_key),
            )
    return reply


@pytest.fixture
def oa_lab(tmp_path, monkeypatch):
    fixture = LatencyAcceptanceFixture(
        tmp_path, seed=False, latency=LatencyContract(io_delay_seconds=0, worker_start_seconds=0)
    )
    service = fixture.service
    service.skills.save(
        "user:" + OA_OWNER,
        {"oa-pending": {"profiles": ["single", "batch"]}},
        expected_revision=0,
        actor="test-admin",
        reason="B1-1 OA proposal test",
    )
    # Replace any default seeded affairs with two deterministic supported pending items.
    fixture.oa.data["affairs"].clear()
    fixture.oa.add_affair("b1-attendance-2026", profile="attendance_confirmation")
    fixture.oa.add_affair("b1-attendance-2026-b", profile="attendance_confirmation")
    for aid, suffix in (("b1-attendance-2026", "-样本一"), ("b1-attendance-2026-b", "-样本二")):
        base_title = fixture.oa.data["affairs"][aid]["source"]["title"]
        fixture.oa.data["affairs"][aid]["source"]["title"] = base_title + suffix
        fixture.oa.data["affairs"][aid]["detail"]["title"] = base_title + suffix
    fixture.oa.persist()

    host = _openclaw_host()
    identities = McpIdentityTokenStore(service.db_path)
    token = identities.issue(user_subject=OA_OWNER, expected_principal_ref=OA_OWNER, ttl_seconds=3600)["token_id"]
    service.set_task_plan_authority_resolver(
        lambda tok, scopes: identities.resolve_client(tok, required_scopes=scopes)
    )
    _negotiate_openclaw(service, OA_OWNER, token, host)

    eid = fixture.account["endpoint_id"]
    endpoint_key = fixture.account["endpoint_key"]
    routes = {
        eid: {
            "id": eid,
            "instanceId": "openclaw-default",
            "channel": "web",
            "hostType": "openclaw",
            "key": endpoint_key,
            "credential": token,
            "generation": "gen-oa-1",
            "label": "openclaw·web",
        }
    }
    monkeypatch.setattr(conv, "endpoints", lambda db, subject: routes if subject == OA_OWNER else {})
    with store_transaction(service.workspace) as db:
        conv.initialize(db)
        heads.initialize(db)
        cid = conv.create(db, OA_OWNER, "B1-1测试会话", routes, [eid])
        conv.point(db, OA_OWNER, "web", cid)
        heads.activate(db, OA_OWNER, routes)

    fixture.host = host
    fixture.token = token
    fixture.cid = cid
    fixture.eid = eid
    fixture.account_id = fixture.account["account_id"]
    fixture.endpoint_key = endpoint_key
    fixture.routes = routes
    fixture.open_turn = lambda message, **kw: _open_predecessor(
        service, OA_OWNER, cid, eid, endpoint_key, host, token, message, account_id=fixture.account_id, **kw
    )
    fixture.op = lambda req_key, action, **extra: _host_op(
        service, OA_OWNER, token, host, endpoint_key, req_key, action, **extra
    )
    try:
        yield fixture
    finally:
        fixture.close()


def test_backward_compat_and_permission_filtering(oa_lab, monkeypatch):
    service = oa_lab.service

    # 1. Legacy host omitting proposalProtocol gets no proposals and stays streamable on Web.
    _, opened_legacy = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "今天天气怎么样", proposal_protocol=None,
    )
    assert opened_legacy["mode"] == "shared"
    assert opened_legacy.get("streamable") is True
    assert "proposals" not in opened_legacy
    _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, _, "stop",
             turnId=opened_legacy["turnId"], snapshotId=opened_legacy["snapshotId"])

    # 2. Invalid proposalProtocol stops the turn safely.
    _, bad_proto = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "你好", proposal_protocol=2,
    )
    assert bad_proto["mode"] == "stop"

    # 3. proposalProtocol=1 on ordinary turn returns permission-filtered proposals AND preserves streamable=True.
    req1, opened1 = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "我想查一下 OA 里有没有验收样本甲", proposal_protocol=1,
    )
    assert opened1["mode"] == "shared"
    assert opened1.get("streamable") is True
    prop = opened1["proposals"]
    assert prop["version"] == 1
    assert prop["toolName"] == proposals.VIRTUAL_TOOL_NAME
    offered = {entry["action"] for entry in prop["actions"]}
    assert "oa_pending_lookup" in offered
    assert "oa_pending_prepare" in offered
    # No active OA list yet -> oa_pending_detail not offered yet.
    assert "oa_pending_detail" not in offered
    # Never contains write execution actions.
    assert not (offered & {"authorize", "commit", "approve", "reject", "submit"})
    assert "[[AGENTBRIDGE_PROPOSE:" in prop["promptHint"]
    assert "title_keyword" in prop["promptHint"]
    assert "item_numbers" in prop["promptHint"]
    assert "oa_pending_detail" not in prop["promptHint"]
    assert "taihua_log_query" not in prop["promptHint"]
    assert "project_hint" not in prop["promptHint"]
    _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req1, "stop",
             turnId=opened1["turnId"], snapshotId=opened1["snapshotId"])

    # 4. Fast-path deterministic command omits proposals (zero overhead).
    req_fast, opened_fast = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "查询我的 OA 待办", proposal_protocol=1,
    )
    assert opened_fast["mode"] == "shared"
    assert "directReply" in opened_fast
    assert "proposals" not in opened_fast
    _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_fast, "finish",
             turnId=opened_fast["turnId"], snapshotId=opened_fast["snapshotId"], answer=opened_fast["directReply"])

    # 5. Now that an active OA list exists, oa_pending_detail IS offered; disabling task-actions hides prepare!
    monkeypatch.setattr(proposals, "enabled", lambda name: False if name == "task-actions" else controls.enabled(name))
    req_no_write, opened_no_write = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "看看我的审批状态", proposal_protocol=1,
    )
    offered_ro = {entry["action"] for entry in opened_no_write["proposals"]["actions"]}
    assert "oa_pending_lookup" in offered_ro
    assert "oa_pending_detail" in offered_ro
    assert "oa_pending_prepare" not in offered_ro
    _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_no_write, "stop",
             turnId=opened_no_write["turnId"], snapshotId=opened_no_write["snapshotId"])

    # 6. Disabled skill choice suppresses proposals completely.
    req_dis, opened_dis = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "帮我看看 OA 待办", proposal_protocol=1, choice={"disabled": True},
    )
    assert "proposals" not in opened_dis
    _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_dis, "stop",
             turnId=opened_dis["turnId"], snapshotId=opened_dis["snapshotId"])


@pytest.mark.parametrize("profile,query,label", [
    ("product_initiation", "产品审批单", "产品立项审批"),
    ("research_project", "研发项目立项书", "研发项目立项书"),
    ("config_library", "配置库申请单", "配置库申请单"),
])
def test_workflow_lookup_filters_and_retains_source_numbers(oa_lab, profile, query, label):
    oa_lab.oa.add_affair("synthetic-product", profile=profile)
    req, opened = oa_lab.open_turn(f"帮我查一下 OA 待办里有没有{query}，先只查，不建卡")
    response = oa_lab.op(
        req, "propose", turnId=opened["turnId"], snapshotId=opened["snapshotId"],
        proposal={"action": "oa_pending_lookup", "arguments": {"workflow_type": query}},
    )
    assert response["mode"] == "direct"
    answer = response["directReply"]
    assert f"类别「{label}」" in answer and "第 3 项" in answer and "月度考勤" not in answer
    assert oa_lab.op(req, "finish", turnId=opened["turnId"], snapshotId=response["snapshotId"],
                     answer=answer) == {"allowed": True}
    assert not oa_lab.oa.writes


def test_oa_pending_lookup_filtered_zero_match_and_followup_prepare(oa_lab):
    service = oa_lab.service

    # Verify keyword/query aliases also filter safely via _keyword_arg (e.g. text-sentinel models).
    req_q, opened_q = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "帮我找一下有没有和验收样本甲相关的待办", proposal_protocol=1,
    )
    res_q = _host_op(
        service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_q, "propose",
        turnId=opened_q["turnId"], snapshotId=opened_q["snapshotId"],
        proposal={"action": "oa_pending_lookup", "arguments": {"query": "验收样本甲"}},
    )
    assert res_q["mode"] == "direct"
    assert "未找到符合条件（标题包含「验收样本甲」）的待办" in res_q["directReply"]
    assert _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_q, "finish",
                    turnId=opened_q["turnId"], snapshotId=res_q["snapshotId"], answer=res_q["directReply"]) == {"allowed": True}

    # Case A: Natural-language 0-match query ("验收样本甲") -> executes real OA read, 0 cards, 0 writes.
    prompt = "我想办理 OA 待办里一份标题为‘验收样本甲’的请假单，先只查有没有这条，不生成审批卡，不提交"
    req1, opened1 = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        prompt, proposal_protocol=1,
    )
    s1 = opened1["snapshotId"]
    tid1 = opened1["turnId"]
    assert _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req1, "check",
                    turnId=tid1, snapshotId=s1, attempt=1, loadedHash=None) == {"allowed": True}

    res1 = _host_op(
        service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req1, "propose",
        turnId=tid1, snapshotId=s1,
        proposal={"action": "oa_pending_lookup", "arguments": {"title_keyword": "验收样本甲", "workflow_type": "leave"}},
    )
    assert res1["mode"] == "direct"
    s2 = res1["snapshotId"]
    assert s2 != s1
    assert "共 2 项" in res1["directReply"]
    assert "未找到符合条件" in res1["directReply"]
    assert "未生成审批卡" in res1["directReply"]

    # Stale snapshot S1 is rejected by finish and propose; second propose on S2 is rejected!
    assert _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req1, "finish",
                    turnId=tid1, snapshotId=s1, answer=res1["directReply"]) == {"allowed": False}
    assert _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req1, "propose",
                    turnId=tid1, snapshotId=s2,
                    proposal={"action": "oa_pending_lookup", "arguments": {}}) == {"allowed": False}

    # Finishing with rotated snapshot S2 succeeds.
    assert _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req1, "finish",
                    turnId=tid1, snapshotId=s2, answer=res1["directReply"]) == {"allowed": True}

    # Verify 0 interactions / cards were created.
    with service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM interactions WHERE user_subject=?", (OA_OWNER,)).fetchone()[0] == 0

    # Case B: Filtered lookup matching item #2 ("加班申请-样本二") -> shows only #2!
    req2, opened2 = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "帮我查一下 OA 待办里标题含样本二的那条", proposal_protocol=1,
    )
    res2 = _host_op(
        service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req2, "propose",
        turnId=opened2["turnId"], snapshotId=opened2["snapshotId"],
        proposal={"action": "oa_pending_lookup", "arguments": {"title_keyword": "样本二"}},
    )
    assert res2["mode"] == "direct"
    assert "第 2 项" in res2["directReply"]
    assert "样本二" in res2["directReply"]
    assert "第 1 项" not in res2["directReply"]
    assert _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req2, "finish",
                    turnId=opened2["turnId"], snapshotId=res2["snapshotId"], answer=res2["directReply"]) == {"allowed": True}

    # Attempting to prepare unseen item #1 from that filtered list MUST be refused!
    req_unseen, opened_unseen = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "办理最近清单第 1 项待办", proposal_protocol=1,
    )
    assert "directReply" in opened_unseen
    assert "只能选择" in opened_unseen["directReply"]
    _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_unseen, "finish",
             turnId=opened_unseen["turnId"], snapshotId=opened_unseen["snapshotId"], answer=opened_unseen["directReply"])

    # Preparing visible item #2 from that filtered list SUCCEEDS and opens trusted verification card (0 commits)!
    req_seen, opened_seen = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "办理最近清单第 2 项待办", proposal_protocol=1,
    )
    assert "directReply" in opened_seen
    assert "已为所选 1 项 OA 待办发起核对" in opened_seen["directReply"]
    assert _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_seen, "finish",
                    turnId=opened_seen["turnId"], snapshotId=opened_seen["snapshotId"], answer=opened_seen["directReply"]) == {"allowed": True}
    assert all(not a["processed"] for a in oa_lab.oa.data["affairs"].values())


def _filtered_query(lab, keyword, *, action="oa_pending_lookup"):
    req, opened = lab.open_turn(f"帮我查一下 OA 待办里标题含{keyword}的月度考勤，先只查，不建卡")
    response = lab.op(
        req, "propose", turnId=opened["turnId"], snapshotId=opened["snapshotId"],
        proposal={"action": action, "arguments": {"query": keyword, "workflow_type": "月度考勤"}},
    )
    assert response["mode"] == "direct"
    assert lab.op(req, "finish", turnId=opened["turnId"], snapshotId=response["snapshotId"],
                  answer=response["directReply"]) == {"allowed": True}
    return response["directReply"]


def _web_messages(lab):
    with lab.service.tasks._connect() as db:
        return conv.view(db, OA_OWNER, lab.routes, service=lab.service)["messages"]


@pytest.mark.parametrize("action", ["oa_pending_detail", "oa_pending_prepare"])
def test_proposal_uses_only_visible_rows_of_the_latest_query(oa_lab, action):
    _filtered_query(oa_lab, "样本一")
    _filtered_query(oa_lab, "样本二")
    key, opened = oa_lab.open_turn("帮我找一下样本一那条单子核对下")
    response = oa_lab.op(
        key, "propose", turnId=opened["turnId"], snapshotId=opened["snapshotId"],
        proposal={"action": action, "arguments": {"title_keyword": "样本一"}},
    )
    assert "未找到" in response["directReply"] and "第 1 项" not in response["directReply"]
    assert oa_lab.op(key, "finish", turnId=opened["turnId"], snapshotId=response["snapshotId"],
                     answer=response["directReply"]) == {"allowed": True}
    with oa_lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM interactions").fetchone()
    assert not oa_lab.oa.writes


def test_filtered_history_preserves_criteria_numbers_and_empty_results_after_signin(oa_lab):
    svc = oa_lab.service
    assert "未找到符合条件" in _filtered_query(oa_lab, "没有匹配")
    assert "第 2 项" in _filtered_query(oa_lab, "样本二", action="oa_pending_prepare")
    session = svc.sessions.find(user_subject=OA_OWNER, system_id="oa")
    sid = session["session_id"]
    svc.sessions.mark_expired(sid)
    assert not _web_messages(oa_lab)
    svc.sessions.mark_awaiting_login(sid)
    svc.sessions.activate(sid, observed_principal_ref=session["expected_principal_ref"])
    empty, filtered = _web_messages(oa_lab)
    assert "未找到符合条件" in empty["text"] and "没有匹配" in empty["text"]
    assert "第 2 项" not in empty["text"] and "样本二" not in empty["text"]
    assert "类别「月度考勤」且标题包含「样本二」" in filtered["text"]
    assert "第 2 项" in filtered["text"] and "月度考勤确认单" in filtered["text"]
    for message in (empty, filtered):
        assert message["readOnlyHistory"] and "oaRows" not in message and "task" not in message
        assert not any(t in message["text"] for t in ("第 1 项", "样本一", "勾选", "请发送", "查看最近清单"))
    assert not oa_lab.oa.writes


@pytest.mark.parametrize("mode,keyword", [
    ("expired", "样本二"), ("during", "样本二"), ("expired", "没有匹配"), ("partial", "样本二"),
])
def test_login_resumes_only_filtered_read_and_never_exposes_omitted_rows(oa_lab, monkeypatch, mode, keyword):
    from agentbridge.core.workspace_oa_login import reconcile

    svc = oa_lab.service
    session = svc.sessions.find(user_subject=OA_OWNER, system_id="oa")
    sid = session["session_id"]
    if mode == "during":
        invoke = svc.invoke

        def expire_on_read(**kw):
            monkeypatch.setattr(svc, "invoke", invoke)
            svc.sessions.mark_expired(sid)
            return invoke(**kw)

        monkeypatch.setattr(svc, "invoke", expire_on_read)
    else:
        svc.sessions.mark_expired(sid)
    assert "登录" in _filtered_query(oa_lab, keyword, action="oa_pending_prepare")
    task_id = _web_messages(oa_lab)[-1]["task"]["taskId"]
    task = svc.tasks.get_task(task_id, user_subject=OA_OWNER)
    rec = svc.interactions.get(task["current_interaction_id"], user_subject=OA_OWNER)
    ident = rec["resume_spec"]["challengeId"]
    csrf = svc.challenges.issue_csrf(ident)
    svc.challenges.claim(ident, csrf_token=csrf, csrf_cookie=csrf)
    principal = session["expected_principal_ref"]
    svc.sessions.activate(sid, observed_principal_ref=principal)
    svc.challenges.complete(ident, result={"principal": principal})
    if mode == "partial":
        oa_lab.oa.arm("pending_partial")
    reconcile(svc, None)
    reconcile(svc, None)
    resumed = _web_messages(oa_lab)[-1]
    if mode != "partial":
        assert f"类别「月度考勤」且标题包含「{keyword}」" in resumed["text"]
    assert "样本一" not in resumed["text"] and "第 1 项" not in resumed["text"]
    if mode == "partial":
        assert pending.INCOMPLETE in resumed["text"] and "样本二" not in resumed["text"]
        assert not resumed.get("oaRows") and not resumed.get("task")
    elif keyword == "样本二":
        assert "第 2 项" in resumed["text"]
        assert [entry["number"] for entry in resumed["oaRows"]["rows"]] == [2]
    else:
        assert "未找到符合条件" in resumed["text"]
        assert not (resumed.get("oaRows") or {}).get("rows")
    with svc.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM conversation_pending WHERE profile='query'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM interactions WHERE interaction_type!='credential'").fetchone()[0] == 0
    assert not oa_lab.oa.writes


def test_oa_pending_prepare_hard_downgrade_no_list_ambiguity_and_forbidden(oa_lab):
    service = oa_lab.service

    # 1. No active OA list in conversation yet: proposing oa_pending_prepare MUST NOT open a card;
    #    it automatically performs a read-only lookup first (0 cards, 0 writes).
    req0, opened0 = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "帮我把 OA 里样本一那条办一下", proposal_protocol=1,
    )
    res0 = _host_op(
        service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req0, "propose",
        turnId=opened0["turnId"], snapshotId=opened0["snapshotId"],
        proposal={"action": "oa_pending_prepare", "arguments": {"title_keyword": "样本一"}},
    )
    assert res0["mode"] == "direct"
    assert "原无待办清单" in res0["directReply"] or "未生成审批卡" in res0["directReply"]
    assert _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req0, "finish",
                    turnId=opened0["turnId"], snapshotId=res0["snapshotId"], answer=res0["directReply"]) == {"allowed": True}
    with service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM interactions WHERE user_subject=?", (OA_OWNER,)).fetchone()[0] == 0

    # Refresh a full visible list so both item #1 and item #2 are visible.
    req_list, opened_list = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "查询我的 OA 待办", proposal_protocol=1,
    )
    _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_list, "finish",
             turnId=opened_list["turnId"], snapshotId=opened_list["snapshotId"], answer=opened_list["directReply"])

    # 2. Hard read-only downgrade: user forbids cards, host mistakenly proposes oa_pending_prepare -> downgraded!
    req_ro, opened_ro = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "我想办 OA 待办里的考勤确认单，先只查有没有这条，不生成审批卡，不提交", proposal_protocol=1,
    )
    res_ro = _host_op(
        service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_ro, "propose",
        turnId=opened_ro["turnId"], snapshotId=opened_ro["snapshotId"],
        proposal={"action": "oa_pending_prepare", "arguments": {"item_numbers": [1], "title_keyword": "考勤确认"}},
    )
    assert res_ro["mode"] == "direct"
    assert "按本轮只读要求" in res_ro["directReply"]
    assert "未生成审批卡" in res_ro["directReply"]
    _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_ro, "finish",
             turnId=opened_ro["turnId"], snapshotId=res_ro["snapshotId"], answer=res_ro["directReply"])
    with service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM interactions WHERE user_subject=?", (OA_OWNER,)).fetchone()[0] == 0
        audit = json.loads(db.execute(
            "SELECT json_extract(options,'$.proposal') FROM conversation_turn_contexts WHERE turn=?",
            (opened_ro["turnId"],),
        ).fetchone()[0])
        assert audit["action"] == "oa_pending_prepare"
        assert audit["effectiveAction"] == "oa_pending_lookup"
        assert audit["downgradedReadOnly"] is True

    # Refresh full list again so subsequent ambiguity/detail/prepare tests have full visibility.
    req_list2, opened_list2 = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "查询我的 OA 待办", proposal_protocol=1,
    )
    _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_list2, "finish",
             turnId=opened_list2["turnId"], snapshotId=opened_list2["snapshotId"], answer=opened_list2["directReply"])

    # 3. Ambiguous title_keyword matching 2 items -> clarifies, creates 0 cards.
    req_amb, opened_amb = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "把 样本 那条单子打开核对", proposal_protocol=1,
    )
    res_amb = _host_op(
        service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_amb, "propose",
        turnId=opened_amb["turnId"], snapshotId=opened_amb["snapshotId"],
        proposal={"action": "oa_pending_prepare", "arguments": {"title_keyword": "样本"}},
    )
    assert res_amb["mode"] == "direct"
    assert "有 2 项匹配" in res_amb["directReply"]
    assert "未建卡" in res_amb["directReply"]
    _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_amb, "finish",
             turnId=opened_amb["turnId"], snapshotId=res_amb["snapshotId"], answer=res_amb["directReply"])

    # 4. oa_pending_detail by unique title_keyword works cleanly (0 cards, 0 writes).
    req_det, opened_det = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "给我看看样本一的具体信息", proposal_protocol=1,
    )
    res_det = _host_op(
        service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_det, "propose",
        turnId=opened_det["turnId"], snapshotId=opened_det["snapshotId"],
        proposal={"action": "oa_pending_detail", "arguments": {"title_keyword": "样本一"}},
    )
    assert res_det["mode"] == "direct"
    assert "第 1 项详情" in res_det["directReply"]
    assert "样本一" in res_det["directReply"]
    _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_det, "finish",
             turnId=opened_det["turnId"], snapshotId=res_det["snapshotId"], answer=res_det["directReply"])

    # 5. Forbidden write execution actions are strictly rejected.
    for forbidden in ("authorize", "commit", "approve", "submit", "oa_pending_approve"):
        req_bad, opened_bad = _open_predecessor(
            service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
            f"测试越权提案 {forbidden}", proposal_protocol=1,
        )
        res_bad = _host_op(
            service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_bad, "propose",
            turnId=opened_bad["turnId"], snapshotId=opened_bad["snapshotId"],
            proposal={"action": forbidden, "arguments": {}},
        )
        assert res_bad == {"allowed": False, "reason": "proposal_invalid"}
        _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_bad, "stop",
                 turnId=opened_bad["turnId"], snapshotId=opened_bad["snapshotId"])

    # 6. Authorized unique oa_pending_prepare opens a trusted verification card (0 OA submissions!).
    req_prep, opened_prep = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "帮我把样本一那条待办打开核对一下", proposal_protocol=1,
    )
    res_prep = _host_op(
        service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_prep, "propose",
        turnId=opened_prep["turnId"], snapshotId=opened_prep["snapshotId"],
        proposal={"action": "oa_pending_prepare", "arguments": {"title_keyword": "样本一"}},
    )
    assert res_prep["mode"] == "direct"
    assert "已为所选 1 项 OA 待办发起核对" in res_prep["directReply"]
    assert _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_prep, "finish",
                    turnId=opened_prep["turnId"], snapshotId=res_prep["snapshotId"], answer=res_prep["directReply"]) == {"allowed": True}
    with service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM interactions WHERE user_subject=?", (OA_OWNER,)).fetchone()[0] == 1
        from agentbridge.core import conversation_tasks as ctasks

        prep_turn = db.execute("SELECT * FROM conversation_turns WHERE id=?", (opened_prep["turnId"],)).fetchone()
        desc = ctasks.describe(db, service, prep_turn)
        assert desc["kind"] == "single"
        assert desc["status"] == "waiting_user"
        assert desc["card"]["action"] == "open"
        summary = unified_conversation_summary(db)
        assert summary["proposals"]["downgraded_readonly"] == 1
        assert summary["proposals"]["rejected"] == 5
        assert summary["proposals"]["by_action"]["oa_pending_prepare"] >= 2
        assert summary["proposals"]["by_action"]["oa_pending_detail"] == 1
    assert all(not a["processed"] for a in oa_lab.oa.data["affairs"].values())


def test_oa_pending_expired_session_never_leaks_and_head_switch_stops(oa_lab):
    service = oa_lab.service
    # Seed an active list first.
    req_l, opened_l = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "查询我的 OA 待办", proposal_protocol=1,
    )
    _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_l, "finish",
             turnId=opened_l["turnId"], snapshotId=opened_l["snapshotId"], answer=opened_l["directReply"])

    # Expire the OA session and try oa_pending_detail -> MUST ask for login without leaking cached titles!
    with store_transaction(service.tasks) as db:
        db.execute("UPDATE sessions SET state='expired' WHERE user_subject=? AND system_id='oa'", (OA_OWNER,))
    req_exp, opened_exp = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "看看样本一的内容", proposal_protocol=1,
    )
    res_exp = _host_op(
        service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_exp, "propose",
        turnId=opened_exp["turnId"], snapshotId=opened_exp["snapshotId"],
        proposal={"action": "oa_pending_detail", "arguments": {"title_keyword": "样本一"}},
    )
    assert res_exp["mode"] == "direct"
    assert "登录OA" in res_exp["directReply"] or "OA登录" in res_exp["directReply"] or "OA 登录" in res_exp["directReply"]
    assert "样本一" not in res_exp["directReply"]
    _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_exp, "finish",
             turnId=opened_exp["turnId"], snapshotId=res_exp["snapshotId"], answer=res_exp["directReply"])

    # Restore session and test mid-flight conversation head switch before propose -> STOP!
    with store_transaction(service.tasks) as db:
        db.execute("UPDATE sessions SET state='active' WHERE user_subject=? AND system_id='oa'", (OA_OWNER,))
    req_sw, opened_sw = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "顺便帮我查一下 OA 待办", proposal_protocol=1,
    )
    with store_transaction(service.workspace) as db:
        status = conv.cursor(db, OA_OWNER, "web")
        before = heads.prepare(db, OA_OWNER, "web", f"switch-{uuid4().hex}", status["revision"], ["switch"])
        new_cid = heads.create(db, OA_OWNER, oa_lab.routes, "切换后的会话")
        heads.move(db, before, new_cid, "select")
    res_sw = _host_op(
        service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_sw, "propose",
        turnId=opened_sw["turnId"], snapshotId=opened_sw["snapshotId"],
        proposal={"action": "oa_pending_lookup", "arguments": {}},
    )
    assert res_sw["mode"] == "stop"


def test_oa_work_log_preview_prepare_and_readonly_downgrade(monkeypatch):
    runner = boundaries.PlanWriteBoundaryTests()
    runner.setUp()
    try:
        service = runner.service
        owner = "user-a"
        account = _create_account(service, user_subject=owner, username="alice", endpoint_key="web:openclaw:alice")
        host = _openclaw_host()
        token = runner.origin["token_id"]
        _negotiate_openclaw(service, owner, token, host)
        service.skills.save(
            "user:" + owner,
            {"oa-work-log": {"profiles": ["fill", "preview"]}},
            expected_revision=0,
            actor="fixture",
            reason="B1-1 worklog proposals",
        )
        eid = account["endpoint_id"]
        endpoint_key = account["endpoint_key"]
        routes = {
            eid: {
                "id": eid,
                "instanceId": "openclaw-default",
                "channel": "web",
                "hostType": "openclaw",
                "key": endpoint_key,
                "credential": token,
                "generation": "gen-wl-1",
                "label": "openclaw·web",
            }
        }
        monkeypatch.setattr(conv, "endpoints", lambda db, subject: routes if subject == owner else {})
        with store_transaction(service.workspace) as db:
            conv.initialize(db)
            heads.initialize(db)
            cid = conv.create(db, owner, "工作日志提案测试", routes, [eid])
            conv.point(db, owner, "web", cid)
            heads.activate(db, owner, routes)

        today_ts = datetime(2026, 8, 31, 10, 0, tzinfo=_SHANGHAI).timestamp()
        with patch.object(service.adapter, "invoke_capability", side_effect=runner.read):
            # 1. Missing collections -> clarifies safely without creating any plan.
            req_miss, opened_miss = _open_predecessor(
                service, owner, cid, eid, endpoint_key, host, token,
                "把昨天的记录整成日志看看", proposal_protocol=1, created_ts=today_ts,
            )
            offered = {entry["action"] for entry in opened_miss["proposals"]["actions"]}
            assert {"oa_work_log_preview", "oa_work_log_prepare"} <= offered
            res_miss = _host_op(
                service, owner, token, host, endpoint_key, req_miss, "propose",
                turnId=opened_miss["turnId"], snapshotId=opened_miss["snapshotId"],
                proposal={"action": "oa_work_log_preview", "arguments": {"date": "yesterday", "collections": []}},
            )
            assert res_miss["mode"] == "direct"
            assert "已办" in res_miss["directReply"] and "已发" in res_miss["directReply"]
            _host_op(service, owner, token, host, endpoint_key, req_miss, "finish",
                     turnId=opened_miss["turnId"], snapshotId=res_miss["snapshotId"], answer=res_miss["directReply"])
            assert runner.write.created_payload is None

            # 2. Hard read-only downgrade: user asks for draft only without card, model proposes prepare -> preview!
            req_ro, opened_ro = _open_predecessor(
                service, owner, cid, eid, endpoint_key, host, token,
                "把昨天 OA 的已办和已发整一下，只在对话里给我看草稿，不要建卡",
                proposal_protocol=1, created_ts=today_ts,
            )
            res_ro = _host_op(
                service, owner, token, host, endpoint_key, req_ro, "propose",
                turnId=opened_ro["turnId"], snapshotId=opened_ro["snapshotId"],
                proposal={"action": "oa_work_log_prepare", "arguments": {"date": "yesterday", "collections": ["done", "sent"], "hours": 2}},
            )
            assert res_ro["mode"] == "direct"
            assert "草稿" in res_ro["directReply"] and "未提交" in res_ro["directReply"]
            _host_op(service, owner, token, host, endpoint_key, req_ro, "finish",
                     turnId=opened_ro["turnId"], snapshotId=res_ro["snapshotId"], answer=res_ro["directReply"])
            with service.tasks._connect() as db:
                assert db.execute("SELECT count(*) FROM interactions WHERE user_subject=?", (owner,)).fetchone()[0] == 0
                audit = json.loads(db.execute(
                    "SELECT json_extract(options,'$.proposal') FROM conversation_turn_contexts WHERE turn=?",
                    (opened_ro["turnId"],),
                ).fetchone()[0])
                assert audit["action"] == "oa_work_log_prepare"
                assert audit["effectiveAction"] == "oa_work_log_preview"
                assert audit["downgradedReadOnly"] is True

            # 3. Authorized oa_work_log_prepare opens fill card (0 Taihua writes!) and repeat reuses existing card.
            req_fill, opened_fill = _open_predecessor(
                service, owner, cid, eid, endpoint_key, host, token,
                "麻烦帮我把昨天的已办还有已发记成 1.5 小时日志卡片，项目选 AB-01",
                proposal_protocol=1, created_ts=today_ts,
            )
            res_fill = _host_op(
                service, owner, token, host, endpoint_key, req_fill, "propose",
                turnId=opened_fill["turnId"], snapshotId=opened_fill["snapshotId"],
                proposal={
                    "action": "oa_work_log_prepare",
                    "arguments": {"date": "yesterday", "collections": ["done", "sent"], "hours": 1.5, "project": "AB-01"},
                },
            )
            assert res_fill["mode"] == "direct"
            assert "等待本人操作" in res_fill["directReply"]
            _host_op(service, owner, token, host, endpoint_key, req_fill, "finish",
                     turnId=opened_fill["turnId"], snapshotId=res_fill["snapshotId"], answer=res_fill["directReply"])
            assert runner.write.created_payload is None

            # Repeat same fill request -> reuses existing card, never creates a duplicate!
            req_dup, opened_dup = _open_predecessor(
                service, owner, cid, eid, endpoint_key, host, token,
                "再帮我把昨天已办已发填成 1.5 小时日志卡片，项目 AB-01",
                proposal_protocol=1, created_ts=today_ts,
            )
            res_dup = _host_op(
                service, owner, token, host, endpoint_key, req_dup, "propose",
                turnId=opened_dup["turnId"], snapshotId=opened_dup["snapshotId"],
                proposal={
                    "action": "oa_work_log_prepare",
                    "arguments": {"date": "yesterday", "collections": ["done", "sent"], "hours": 1.5, "project": "AB-01"},
                },
            )
            assert res_dup["mode"] == "direct"
            assert "原日志" in res_dup["directReply"] or "已有填报任务" in res_dup["directReply"]
            _host_op(service, owner, token, host, endpoint_key, req_dup, "finish",
                     turnId=opened_dup["turnId"], snapshotId=res_dup["snapshotId"], answer=res_dup["directReply"])
            with service.tasks._connect() as db:
                assert db.execute("SELECT count(*) FROM task_plans WHERE user_subject=?", (owner,)).fetchone()[0] == 2
                # Only 1 fill plan + 1 preview plan; never 2 fill plans!
                assert db.execute(
                    "SELECT count(*) FROM conversation_business_tasks WHERE subject=? AND kind='fill'",
                    (owner,),
                ).fetchone()[0] == 1
    finally:
        runner.doCleanups()


def test_taihua_log_query_synthesize_attempt_gate_and_diagnostics(tmp_path, monkeypatch):
    service = _service(str(tmp_path))
    owner = "log-proposal-owner"
    account = _create_account(service, user_subject=owner, username="loguser", endpoint_key="web:openclaw:loguser")
    token = McpIdentityTokenStore(service.db_path).issue(
        user_subject=owner, expected_principal_ref=owner, ttl_seconds=3600
    )["token_id"]
    host = _openclaw_host()
    _negotiate_openclaw(service, owner, token, host)

    eid = account["endpoint_id"]
    endpoint_key = account["endpoint_key"]
    routes = {
        eid: {
            "id": eid,
            "instanceId": "openclaw-default",
            "channel": "web",
            "hostType": "openclaw",
            "key": endpoint_key,
            "credential": token,
            "generation": "gen-log-1",
            "label": "openclaw·web",
        }
    }
    monkeypatch.setattr(conv, "endpoints", lambda db, subject: routes if subject == owner else {})

    with scenario(service, owner) as lab:
        lab.select({})
        with store_transaction(service.workspace) as db:
            conv.initialize(db)
            heads.initialize(db)
            cid = conv.create(db, owner, "泰华日志提案测试", routes, [eid])
            conv.point(db, owner, "web", cid)
            heads.activate(db, owner, routes)

        today_ts = datetime(2026, 8, 31, 10, 0, tzinfo=_SHANGHAI).timestamp()

        # Phrasing that avoids deterministic regex (no word "日志" in the message, just "工作进展")
        # so it enters ordinary + proposals with taihua_log_query!
        msg = "帮我复盘下合成日志库里人员编号 17 在 2026-08-30 的具体工作进展"
        req1, opened1 = _open_predecessor(
            service, owner, cid, eid, endpoint_key, host, token, msg,
            proposal_protocol=1, created_ts=today_ts,
        )
        assert opened1["mode"] == "shared"
        assert "proposals" in opened1
        offered = {entry["action"] for entry in opened1["proposals"]["actions"]}
        assert "taihua_log_query" in offered
        s1 = opened1["snapshotId"]
        tid1 = opened1["turnId"]

        # Attempt 1 check before model proposes.
        assert _host_op(service, owner, token, host, endpoint_key, req1, "check",
                        turnId=tid1, snapshotId=s1, attempt=1, loadedHash=None) == {"allowed": True}

        # Unauthorized source_id is safely declined without querying DB.
        # First test valid source_id synthesis path on this turn.
        synth = _host_op(
            service, owner, token, host, endpoint_key, req1, "propose",
            turnId=tid1, snapshotId=s1,
            proposal={
                "action": "taihua_log_query",
                "arguments": {"date": "2026-08-30", "purpose": "review", "source_id": SOURCE},
            },
        )
        assert synth["mode"] == "synthesize"
        s2 = synth["snapshotId"]
        assert s2 != s1
        assert synth["streamable"] is False
        assert synth["history"] == []
        assert "蓝湾资料" in synth["skillSystem"] and "暮云接口" in synth["skillSystem"]
        assert "雨桐" not in synth["skillSystem"]

        # Trying to finish BEFORE post-proposal check(attempt=2, loadedHash=...) MUST FAIL!
        final_answer = "2026-08-30 人员编号 17 主要推进了蓝湾资料与暮云接口联调。"
        assert _host_op(service, owner, token, host, endpoint_key, req1, "finish",
                        turnId=tid1, snapshotId=s2, answer=final_answer) == {"allowed": False}

        # Wrong loadedHash MUST FAIL!
        assert _host_op(service, owner, token, host, endpoint_key, req1, "check",
                        turnId=tid1, snapshotId=s2, attempt=2, loadedHash="0" * 64) == {"allowed": False}

        # Exact loadedHash succeeds and advances attempt to 2.
        loaded_hash = decisions.digest(synth["skillSystem"])
        assert _host_op(service, owner, token, host, endpoint_key, req1, "check",
                        turnId=tid1, snapshotId=s2, attempt=2, loadedHash=loaded_hash) == {"allowed": True}

        # Now finish succeeds!
        assert _host_op(service, owner, token, host, endpoint_key, req1, "finish",
                        turnId=tid1, snapshotId=s2, answer=final_answer) == {"allowed": True}

        # Turn must pass central permitted() revalidation AND show accurate proposal diagnostics with 0 retries!
        with service.workspace._connect() as db:
            row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid1,)).fetchone()
            assert decisions.permitted(db, service, row)
            summary = unified_conversation_summary(
                db, now=datetime.fromtimestamp(today_ts + 60, tz=_SHANGHAI)
            )
        assert summary["proposals"]["offered"] == 1
        assert summary["proposals"]["invoked"] == 1
        assert summary["proposals"]["synthesize"] == 1
        assert summary["proposals"]["direct"] == 0
        assert summary["proposals"]["rejected"] == 0
        assert summary["proposals"]["downgraded_readonly"] == 0
        assert summary["proposals"]["by_action"] == {"taihua_log_query": 1}
        assert summary["by_entry"][0]["retries"] == 0

        # Unauthorized source_id on a second turn returns direct decline without executing DB queries.
        queries_before = len(lab.queries)
        req2, opened2 = _open_predecessor(
            service, owner, cid, eid, endpoint_key, host, token,
            "帮我复盘下人员编号 17 在 2026-08-30 的具体工作进展",
            proposal_protocol=1, created_ts=today_ts + 10,
        )
        res2 = _host_op(
            service, owner, token, host, endpoint_key, req2, "propose",
            turnId=opened2["turnId"], snapshotId=opened2["snapshotId"],
            proposal={
                "action": "taihua_log_query",
                "arguments": {"date": "2026-08-30", "purpose": "review", "source_id": "unauthorized-source"},
            },
        )
        assert res2["mode"] == "direct"
        assert "未获授权" in res2["directReply"] or "不可用" in res2["directReply"]
        assert len(lab.queries) == queries_before
        assert _host_op(service, owner, token, host, endpoint_key, req2, "finish",
                        turnId=opened2["turnId"], snapshotId=res2["snapshotId"], answer=res2["directReply"]) == {"allowed": True}

        # Model cannot fabricate owner_id when user message omits it -> 0 DB queries!
        req3, opened3 = _open_predecessor(
            service, owner, cid, eid, endpoint_key, host, token,
            "帮我复盘下合成日志库在 2026-08-30 的具体工作进展",
            proposal_protocol=1, created_ts=today_ts + 20,
        )
        res3 = _host_op(
            service, owner, token, host, endpoint_key, req3, "propose",
            turnId=opened3["turnId"], snapshotId=opened3["snapshotId"],
            proposal={
                "action": "taihua_log_query",
                "arguments": {"date": "2026-08-30", "purpose": "review", "owner_id": "17", "source_id": SOURCE},
            },
        )
        assert res3["mode"] == "direct"
        assert "人员编号" in res3["directReply"]
        assert len(lab.queries) == queries_before


def test_security_boundaries_toctou_and_malformed_payloads(oa_lab):
    service = oa_lab.service

    # 1. Proposing on a turn opened WITHOUT proposalProtocol=1 is rejected.
    req_leg, opened_leg = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "旧宿主普通问题", proposal_protocol=None,
    )
    assert _host_op(
        service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_leg, "propose",
        turnId=opened_leg["turnId"], snapshotId=opened_leg["snapshotId"],
        proposal={"action": "oa_pending_lookup", "arguments": {}},
    ) == {"allowed": False}
    _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_leg, "stop",
             turnId=opened_leg["turnId"], snapshotId=opened_leg["snapshotId"])

    # 2. Malformed / oversized / extra-key proposals are strictly rejected.
    for bad_payload in (
        {"action": "oa_pending_lookup", "arguments": {}, "extra": True},
        {"action": "oa_pending_lookup", "arguments": "not-a-dict"},
        {"action": "oa_pending_lookup", "arguments": {"title_keyword": "x" * 5000}},
        "not-a-dict",
    ):
        req_m, opened_m = _open_predecessor(
            service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
            "畸形提案载荷测试", proposal_protocol=1,
        )
        assert _host_op(
            service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_m, "propose",
            turnId=opened_m["turnId"], snapshotId=opened_m["snapshotId"],
            proposal=bad_payload,
        ) == {"allowed": False, "reason": "proposal_invalid"}
        _host_op(service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_m, "stop",
                 turnId=opened_m["turnId"], snapshotId=opened_m["snapshotId"])

    # 3. TOCTOU: revoking OA grant between open() and propose() refuses execution with 0 OA reads / 0 cards.
    req_rev, opened_rev = _open_predecessor(
        service, OA_OWNER, oa_lab.cid, oa_lab.eid, oa_lab.endpoint_key, oa_lab.host, oa_lab.token,
        "帮我查一下我的 OA 待办里有什么", proposal_protocol=1,
    )
    assert "proposals" in opened_rev
    # Revoke all user permissions after open() succeeded.
    current_grant = service.user_grants.get(OA_OWNER)
    service.user_grants.save(
        OA_OWNER,
        [],
        expected_revision=current_grant["revision"],
        actor="security-test",
        reason="TOCTOU revoke test",
    )
    res_rev = _host_op(
        service, OA_OWNER, oa_lab.token, oa_lab.host, oa_lab.endpoint_key, req_rev, "propose",
        turnId=opened_rev["turnId"], snapshotId=opened_rev["snapshotId"],
        proposal={"action": "oa_pending_lookup", "arguments": {}},
    )
    assert res_rev["mode"] == "direct"
    assert "权限" in res_rev["directReply"] or "无法" in res_rev["directReply"]
    assert "样本一" not in res_rev["directReply"]
    with service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM interactions WHERE user_subject=?", (OA_OWNER,)).fetchone()[0] == 0


def test_shared_turn_end_to_end_with_real_central_proposals(oa_lab):
    """End-to-end wire test: real NanoBot/Pi shared_turn <-> real Central host_call."""
    import asyncio
    import sys
    from types import SimpleNamespace

    sys.path.insert(0, str(ROOT / "integrations/nanobot-agentbridge"))
    from nanobot_agentbridge.shared_conversation import PROPOSAL_TOOL_NAME, ProposalCall, shared_turn

    service = oa_lab.service

    class RealBridgeSession:
        def __init__(self):
            self.actions: list[str] = []

        async def call_tool(self, name, arguments, *, meta):
            assert name == "agentbridge_host_conversation"
            action = arguments["action"]
            self.actions.append(action)
            reply = turns.host_call(
                service.workspace,
                OA_OWNER,
                oa_lab.token,
                oa_lab.host,
                action,
                arguments["data"],
                service=service,
            )
            if action == "open":
                assert "proposals" not in reply
                _seed_issued(service, OA_OWNER, reply)
            if action in ("finish", "stop") and reply.get("allowed") is True:
                with store_transaction(service.workspace) as db:
                    db.execute(
                        "UPDATE agent_host_dispatches SET state=? WHERE user_subject=? AND idempotency_key=?",
                        ("completed" if action == "finish" else "stopped", OA_OWNER, arguments["data"]["requestKey"]),
                    )
            return SimpleNamespace(isError=False, structuredContent=reply)

    def enqueue_only(message: str) -> str:
        req_key = turns.web_key(f"e2e-{uuid4().hex[:12]}")
        with store_transaction(service.workspace) as db:
            dispatch_rec, _ = service.workspace._create_host_dispatch_in_connection(
                db,
                account_id=oa_lab.account_id,
                user_subject=OA_OWNER,
                agent_host=oa_lab.host["agentHost"],
                instance_id="openclaw-default",
                host_binding_ref=oa_lab.endpoint_key,
                origin_endpoint_id=oa_lab.eid,
                conversation_ref=f"conv:{req_key}",
                message_key=f"conversation:{req_key}",
                payload_hash=sha256(message.encode("utf-8")).hexdigest(),
                idempotency_key=req_key,
                attachment_refs=[],
                deadline_seconds=60,
            )
            dispatch_id = dispatch_rec["dispatch_id"]
            db.execute(
                """UPDATE agent_host_dispatches
                   SET claim_token=?, state='dispatching', accepted_run_id=?, request_sent_at=datetime('now')
                   WHERE dispatch_id=?""",
                (f"tok-{dispatch_id}", req_key, dispatch_id),
            )
            view = _signed_web_view(db, service, OA_OWNER, oa_lab.cid)
            turns.enqueue_web(
                db,
                OA_OWNER,
                oa_lab.cid,
                {
                    "dispatch_id": dispatch_id,
                    "origin_endpoint_id": oa_lab.eid,
                    "instance_id": "openclaw-default",
                    "idempotency_key": req_key,
                },
                message,
                context=view,
            )
        return req_key

    # 1. Ordinary chat with proposal_tool offered still streams directly with 0 TTFT penalty!
    sess_chat = RealBridgeSession()
    req_chat = enqueue_only("你好，介绍一下你自己")
    streamed: list[str] = []

    async def gen_chat(system, history, check, *, on_delta=None, proposal_tool=None):
        assert proposal_tool is not None and proposal_tool["name"] == PROPOSAL_TOOL_NAME
        assert on_delta is not None
        await check()
        await on_delta("你好，我是工作台助手。")
        return "你好，我是工作台助手。"

    ans_chat = asyncio.run(shared_turn(
        sess_chat,
        {"io.agentbridge/host-context": oa_lab.host},
        level="L3",
        version=1,
        endpoint=oa_lab.endpoint_key,
        key=req_chat,
        run=req_chat,
        message="你好，介绍一下你自己",
        extras=False,
        generate=gen_chat,
        on_delta=streamed.append,
    ))
    assert ans_chat == "你好，我是工作台助手。"
    assert streamed == ["你好，我是工作台助手。"]
    assert sess_chat.actions == ["open", "check", "finish"]

    # 2. Natural-language "验收样本甲" read-only query via ProposalCall -> Central executes real OA read, 0 cards!
    sess_oa = RealBridgeSession()
    prompt_oa = "我想办理 OA 待办里一份标题为‘验收样本甲’的请假单，先只查有没有这条，不生成审批卡，不提交"
    req_oa = enqueue_only(prompt_oa)
    streamed_oa: list[str] = []

    async def gen_oa(system, history, check, *, on_delta=None, proposal_tool=None):
        assert proposal_tool is not None and proposal_tool["name"] == PROPOSAL_TOOL_NAME
        await check()
        # Even if model mistakenly picks oa_pending_prepare, Central MUST hard-downgrade to read-only lookup!
        return ProposalCall(
            action="oa_pending_prepare",
            arguments={"title_keyword": "验收样本甲", "workflow_type": "leave"},
        )

    ans_oa = asyncio.run(shared_turn(
        sess_oa,
        {"io.agentbridge/host-context": oa_lab.host},
        level="L3",
        version=1,
        endpoint=oa_lab.endpoint_key,
        key=req_oa,
        run=req_oa,
        message=prompt_oa,
        extras=False,
        generate=gen_oa,
        on_delta=streamed_oa.append,
    ))
    assert "按本轮只读要求" in ans_oa
    assert "共 2 项" in ans_oa
    assert "未找到符合条件" in ans_oa
    assert "未生成审批卡" in ans_oa
    assert streamed_oa == []
    assert sess_oa.actions == ["open", "check", "propose", "finish"]
    with service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM interactions WHERE user_subject=?", (OA_OWNER,)).fetchone()[0] == 0
    assert all(not a["processed"] for a in oa_lab.oa.data["affairs"].values())

