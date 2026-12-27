"""Checkpoint ownership and foreground deduplication through native host calls."""
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core.store_transactions import store_transaction
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.native_tool_scenarios import OWNER, mark_rendered
from tests.test_native_cross_endpoint import ENDS, _checked, _finish, _hash, _step, conversation

READ = "smartlight_rtu_status_list"
PAUSE = "分阶段分析。查智慧照明 RTU 状态列表第 1 页 3 条，查完暂停分析。继续时只回复实际返回的条数，省略设备信息。"
CONTINUE = "继续刚才的分析"
FOREGROUND = "连续只读分析。查智慧照明 RTU 状态列表的前三页，每页 3 条，给出统计。"


@pytest.fixture
def lab(conversation, monkeypatch):
    service, start, visible = conversation
    rules = [dict(r, smartlight=True, links=True, taihua=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    calls = []

    def invoke(**kw):
        assert kw["user_subject"] == OWNER and kw["capability_name"] == "smartlight.rtu.status.list"
        args = kw["arguments"]
        calls.append((kw["origin_endpoint_id"], args["page"]))
        return dict(status="succeeded", result=dict(page=args["page"], size=args["size"],
                                                   items=[dict(id=43, model="X-174", private="private-marker")]))
    monkeypatch.setattr(service, "invoke", invoke)
    return SimpleNamespace(service=service, start=start, visible=visible, calls=calls, rules=rules)


def _call(page=1):
    return dict(key=READ, args=dict(page=page, size=3), nativeId=uuid4().hex, callId=uuid4().hex)


def _pause(lab, endpoint, *, present=True):
    op, opened = lab.start(endpoint, PAUSE)
    assert {t["name"] for t in opened["toolSession"]["tools"]}.isdisjoint(
        {"resolve_object", "smartlight_session_login", "yuque_document_search", "smartlight_report_export"})
    req = dict(**_checked(op, opened), batchId=uuid4().hex, calls=[_call()])
    result = op("toolStep", **req)
    assert result["mode"] == "direct"
    assert op("toolStatus", **req) == op("toolStep", **req) == result
    answer = result["directReply"]
    assert "尚未归纳" in answer and "继续分析" in answer and "X-174" not in answer
    proof = {k: v for k, v in req.items() if k not in ("batchId", "calls")}
    proof["snapshotId"] = result["snapshotId"]
    assert not op("finish", **proof, answer="已分析完毕")["allowed"]
    assert op("finish", **proof, answer=answer)["allowed"]
    assert op("deliver", answerHash=_hash(answer))["allowed"]
    if present and endpoint.endswith("web"):
        mark_rendered(SimpleNamespace(store=lab.service.workspace, reply=result))
    elif present:
        assert op("present", answerHash=_hash(answer), messageIds=[lab.start.next_message()], complete=True,
                  presentationVersion=2, partCount=1)["allowed"]
    with lab.service.workspace._connect() as db:
        row = db.execute("SELECT * FROM conversation_tool_resume").fetchone()
        assert row["turn"] == result["turnId"] and b"X-174" not in bytes(row["sealed"])
    return answer


def _read(op, reply):
    view = reply["toolSession"]
    assert [t["name"] for t in view["tools"]] == ["read_result"]
    hint, = json.loads(view["system"].splitlines()[-1])
    assert hint["key"] == READ
    proof = _checked(op, reply)
    assert not op("finish", **proof, answer="未读结果")["allowed"]
    assert not op("toolStep", **proof, batchId=uuid4().hex, calls=[_call()])["allowed"]
    call = dict(key="read_result", args=dict(resultRef=hint["resultRef"]), callId=uuid4().hex, nativeId=uuid4().hex)
    req = dict(**proof, batchId=uuid4().hex, calls=[call])
    advanced = op("toolStep", **req)
    assert op("toolStatus", **req) == advanced
    assert advanced["mode"] == "continue"
    assert "X-174" in str(advanced) and "private-marker" not in str(advanced)
    return advanced


@pytest.mark.parametrize("source", ENDS)
@pytest.mark.parametrize("target", ENDS)
def test_resume_across_endpoints_once(lab, source, target):
    answer = _pause(lab, source)
    op, reply = lab.start(target, CONTINUE)
    assert reply["toolSession"]["history"] == [dict(prompt=PAUSE, answer=answer)]
    with lab.service.workspace._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_tool_resume").fetchone()
    advanced = _read(op, reply)
    _finish(op, advanced, "返回 1 条。")
    assert lab.calls == [(source, 1)]
    assert lab.visible() == [PAUSE, answer, CONTINUE, "返回 1 条。"]
    with lab.service.workspace._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_tool_runs WHERE sealed IS NOT NULL").fetchone()
        assert db.execute("SELECT count(*) FROM conversation_tool_calls").fetchone()[0] == 2


@pytest.mark.parametrize("fault", ["missing", "expired", "claimed", "disabled", "mismatch", "grants"])
def test_no_unproven_continuation(lab, monkeypatch, fault):
    source = ENDS[0]
    _pause(lab, source, present=fault != "missing")
    if fault in ("expired", "claimed", "mismatch"):
        with store_transaction(lab.service.workspace) as db:
            db.execute({
                "expired": "UPDATE conversation_tool_resume SET expires=0",
                "claimed": "UPDATE conversation_turn_contexts SET options=json_set(options,'$.analysisClaim','other')",
                "mismatch": "UPDATE conversation_turns SET answer='另一个回复'",
            }[fault])
    if fault == "disabled":
        monkeypatch.setenv(catalog.ROUTES, json.dumps(lab.rules[1:]))
    if fault == "grants":
        grant_permissions(lab.service.user_grants, OWNER, set(PERMISSIONS) - {"smartlight.read"})
    _, reply = lab.start(ENDS[3], "继续分析")
    assert "已失效" in reply["toolSession"]["system"] and "resultRef=" not in str(reply)
    assert not reply["toolSession"]["history"] and "X-174" not in str(reply)
    assert lab.calls == [(source, 1)]


def test_foreground_reuses_only_identical_reads(lab):
    op, view = lab.start(ENDS[0], FOREGROUND)
    for page in (1, 2, 1, 3):
        view, result = _step(op, view, READ, {"page": page, "size": 3})
        assert result["page"] == page
    _finish(op, view, "已核对三页。")
    assert lab.calls == [(ENDS[0], i) for i in (1, 2, 3)]
    with lab.service.workspace._connect() as db:
        assert db.execute("SELECT json_extract(options,'$.analysisReuse') FROM conversation_turn_contexts").fetchone()[0] == 1
        assert not db.execute("SELECT 1 FROM conversation_tool_resume").fetchone()


def test_third_host_only_receives_presented_summary(lab):
    _pause(lab, ENDS[0])
    op, reply = lab.start(ENDS[3], CONTINUE)
    answer = "列表返回了 1 条。"
    _finish(op, _read(op, reply), answer)
    assert op("present", answerHash=_hash(answer), messageIds=[lab.start.next_message()],
              complete=True, presentationVersion=2, partCount=1)["allowed"]
    last, summary = lab.start(ENDS[4], "继续分析")
    view = summary["toolSession"]
    assert view["history"] == [dict(prompt=CONTINUE, answer=answer)]
    assert [t["name"] for t in view["tools"]] == ["read_result"]
    assert "X-174" not in str(summary) and "上次分析已结束" in view["system"]
    _finish(last, summary, "1 条。")
    assert lab.calls == [(ENDS[0], 1)]


@pytest.mark.parametrize("fault", ["cancel", "grants", "deadline", "origin", "project", "clock", "route", "claim"])
def test_inflight_handoff_cannot_be_replayed(lab, monkeypatch, fault):
    from agentbridge.core import conversation_tools as tools
    _pause(lab, ENDS[0])
    op, reply = lab.start(ENDS[3], CONTINUE)
    view = _read(op, reply)
    proof = _checked(op, view)
    if fault == "cancel":
        assert op("toolCancel", **proof)["allowed"]
    elif fault == "grants":
        grant_permissions(lab.service.user_grants, OWNER, set(PERMISSIONS) - {"smartlight.read"})
    elif fault == "clock":
        monkeypatch.setattr(tools, "time", SimpleNamespace(time=lambda: 2**35))
    elif fault == "route":
        monkeypatch.setenv(catalog.ROUTES, json.dumps(lab.rules[1:]))
    else:
        sql = {
            "deadline": "UPDATE conversation_turns SET deadline=0 WHERE state='running'",
            "origin": "DELETE FROM conversation_renderings",
            "project": "UPDATE conversation_turn_contexts SET options=json_set(options,'$.project','foreign') WHERE completed IS NULL",
            "claim": "UPDATE conversation_turn_contexts SET options=json_set(options,'$.analysisClaim','other') WHERE completed IS NOT NULL",
        }[fault]
        with store_transaction(lab.service.workspace) as db:
            db.execute(sql)
    assert not op("finish", **proof, answer="结果不应呈现。").get("allowed")
    assert not op("deliver", answerHash=_hash("结果不应呈现。")).get("allowed")
    with lab.service.workspace._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_tool_runs WHERE sealed IS NOT NULL").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_tool_resume").fetchone()
    if fault == "cancel":
        _, again = lab.start(ENDS[4], "继续分析")
        assert "已失效" in again["toolSession"]["system"] and "X-174" not in str(again)
    assert lab.calls == [(ENDS[0], 1)]


def test_unknown_group_and_duplicate_request_never_issue_checkpoint(lab, monkeypatch):
    op, view = lab.start(ENDS[0], PAUSE)
    proof = _checked(op, view)
    assert not op("toolStep", **proof, batchId=uuid4().hex, calls=[_call(), _call()])["allowed"]
    assert not lab.calls
    actual = lab.service.invoke

    def interrupted(**kwargs):
        result = actual(**kwargs)
        if len(lab.calls) == 2:
            raise TimeoutError
        return result

    monkeypatch.setattr(lab.service, "invoke", interrupted)
    req = dict(**proof, batchId=uuid4().hex, calls=[_call(), _call(2)])
    assert op("toolStep", **req)["mode"] == "stop"
    for action in ("toolStep", "toolStatus"):
        assert not op(action, **req).get("allowed")
    assert lab.calls == [(ENDS[0], 1), (ENDS[0], 2)]
    with lab.service.workspace._connect() as db:
        assert [r[0] for r in db.execute("SELECT state FROM conversation_tool_calls ORDER BY ordinal")] == ["done", "unknown"]
        assert not db.execute("SELECT 1 FROM conversation_tool_resume").fetchone()


@pytest.mark.parametrize("prompt", ["请翻译“" + PAUSE + "”", PAUSE.replace("暂停分析", "不要暂停分析"),
                                    FOREGROUND.replace("查智慧照明", "重新查智慧照明"), "查询智慧照明 RTU"])
def test_no_implicit_checkpoint_or_cache(prompt):
    from agentbridge.core import conversation_tool_progress as progress
    state = dict(route=dict(links=True), view=dict(prompt=prompt))
    assert not progress.start(None, None, {}, state, {})
    assert "analysis" not in state


def test_queued_second_request_cannot_consume_or_repeat_a_claim(lab):
    """Queue the second endpoint before the first claimant's reply is visible."""
    import time
    from agentbridge.core import conversations as conv, conversation_turns as turns
    from tests.test_native_six_endpoints import ROUTE

    _pause(lab, "openclaw-web")
    op, first = lab.start("nanobot-telegram", CONTINUE)
    service = lab.service
    with service.workspace._connect() as db:
        recipient = conv.endpoints(db, OWNER)["pi-telegram"]
    rule, = [r for r in lab.rules if r["host"] == "pi" and r["channel"] == "telegram"]
    host = {field: rule[k] for k, field in catalog.MAPPING.items()}
    endpoint = recipient["key"]
    key = f"tg:{endpoint[9:]}:{lab.start.next_message()}"

    def peer(action, **options):
        data = dict(endpointKey=endpoint, requestKey=key, runId=key, **options)
        return turns.host_call(service.workspace, OWNER, recipient["credential"], host, action, data, service=service)

    assert peer("receive", kind="text", headProtocol=1, inputHash=_hash(CONTINUE),
                receivedAt=int(time.time()) + 2)["mode"] == "shared"
    request = dict(message=CONTINUE, hasExtras=False, skillProtocol=1, contextProtocol=1,
                   proposalProtocol=1, toolProtocol=1, toolRoute=ROUTE)
    assert peer("open", **request) == dict(mode="wait")
    _finish(op, _read(op, first), "已核对 1 条。")
    second = peer("open", **request)
    assert "已失效" in second["toolSession"]["system"]
    assert "X-174" not in str(second) and "已核对 1 条" not in str(second)
    assert not peer("toolStep", **_checked(peer, second), batchId=uuid4().hex, calls=[_call()])["allowed"]
    assert lab.calls == [("openclaw-web", 1)]
    with service.workspace._connect() as db:
        assert db.execute("""SELECT count(*) FROM conversation_turn_contexts
            WHERE json_type(options,'$.analysisClaim')='text'""").fetchone()[0] == 1


def test_no_checkpoint_for_oversized_group(lab, monkeypatch):
    monkeypatch.setattr("agentbridge.core.conversation_tool_resume.LIMIT", 2048)
    op, view = lab.start(ENDS[0], PAUSE)
    proof = _checked(op, view)
    stopped = op("toolStep", **proof, batchId=uuid4().hex, calls=[_call()])
    answer = stopped["directReply"]
    assert "未保存进度" in answer
    proof.update(snapshotId=stopped["snapshotId"])
    assert op("finish", **proof, answer=answer)["allowed"]
    with lab.service.workspace._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_tool_resume").fetchone()
