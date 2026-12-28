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


def legacy_checkpoint(monkeypatch):
    """Model already-issued slice-2 run states without restoring prompt routing."""
    from agentbridge.core import conversation_tool_progress as progress

    resume = progress.start
    def seed(db, service, row, state, audience):
        if resume(db, service, row, state, audience):
            return True
        mode = seed.mode
        seed.mode = None
        if not mode:
            return False
        grant = service.user_grants.get(row["subject"])["revision"]
        state["private"]["analysisRead"] = True
        if mode == "count":
            state["analysis"] = dict(mode=mode, pages=3, size=3, counts={}, grant=grant)
        else:
            state["analysisTools"] = [READ, *sorted(catalog.NAVIGATION)]
            state["analysis"] = dict(mode=mode, known={}, grant=grant)
        return True

    seed.mode = None
    monkeypatch.setattr(progress, "start", seed)
    return seed


@pytest.fixture
def lab(conversation, monkeypatch):
    checkpoint = legacy_checkpoint(monkeypatch)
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
    def issued(mode, *args):
        checkpoint.mode = mode
        return start(*args)

    return SimpleNamespace(service=service, start=start, issued=issued, visible=visible, calls=calls, rules=rules)


def _call(page=1):
    return dict(key=READ, args=dict(page=page, size=3), nativeId=uuid4().hex, callId=uuid4().hex)


def _pause(lab, endpoint, *, present=True):
    op, opened = lab.issued("pause", endpoint, PAUSE)
    names = {t["name"] for t in opened["toolSession"]["tools"]}
    assert names.isdisjoint(
        {"resolve_object", "smartlight_session_login", "yuque_document_read", "smartlight_report_export"})
    if not any(rule.get("autonomy") for rule in json.loads(os.environ[catalog.ROUTES])):
        assert "yuque_document_search" not in names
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
    hint = json.loads(view["system"].splitlines()[-1])
    assert view["system"].splitlines()[-2] == READ and list(hint) == ["resultRef"]
    assert "必须先调用 read_result" in view["system"] and "历史中上一条用户问题" in view["system"]
    assert view["tools"][0]["parameters"] == dict(type="object", additionalProperties=False,
        required=["resultRef"], properties={"resultRef": dict(type="string", enum=[hint["resultRef"]])})
    proof = _checked(op, reply)
    assert not op("finish", **proof, answer="未读结果")["allowed"]
    assert not op("toolStep", **proof, batchId=uuid4().hex, calls=[_call()])["allowed"]
    call = dict(key="read_result", args=hint, callId=uuid4().hex, nativeId=uuid4().hex)
    req = dict(**proof, batchId=uuid4().hex, calls=[call])
    advanced = op("toolStep", **req)
    assert op("toolStatus", **req) == advanced
    assert advanced["mode"] == "continue"
    assert "X-174" in str(advanced) and "private-marker" not in str(advanced)
    page = json.loads(advanced["toolSession"]["groups"][-1]["results"][0]["content"])
    assert page["source"] == READ and page["returnedItemCount"] == 1 and page["nextOffset"] is None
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
    op, view = lab.issued("foreground", ENDS[0], FOREGROUND)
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
    op, view = lab.issued("pause", ENDS[0], PAUSE)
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


@pytest.mark.parametrize("prompt", [PAUSE, FOREGROUND, "请翻译“" + PAUSE + "”", PAUSE.replace("暂停分析", "不要暂停分析"),
                                    FOREGROUND.replace("查智慧照明", "重新查智慧照明"), "查询智慧照明 RTU"])
def test_no_implicit_checkpoint_or_cache(prompt):
    from agentbridge.core import conversation_tool_progress as progress
    state = dict(route=dict(links=True), view=dict(prompt=prompt))
    assert not progress.start(None, None, {}, state, {})
    assert "analysis" not in state


@pytest.mark.parametrize("prompt", ["继续分析", "继续分析，补查昨天的数据"])
def test_autonomous_followup_never_claims_the_old_checkpoint(prompt):
    from agentbridge.core import conversation_tool_progress as progress
    assert not progress.resuming(None, dict(tool_route=dict(autonomy=True, links=True)), prompt)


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
    op, view = lab.issued("pause", ENDS[0], PAUSE)
    proof = _checked(op, view)
    stopped = op("toolStep", **proof, batchId=uuid4().hex, calls=[_call()])
    answer = stopped["directReply"]
    assert "未保存进度" in answer
    proof.update(snapshotId=stopped["snapshotId"])
    assert op("finish", **proof, answer=answer)["allowed"]
    with lab.service.workspace._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_tool_resume").fetchone()


def _page_request(op, proof, args):
    call = dict(key="read_result", args=args, callId=uuid4().hex, nativeId=uuid4().hex)
    return op("toolStep", **proof, batchId=uuid4().hex, calls=[call])


def _content(reply):
    return json.loads(reply["toolSession"]["groups"][-1]["results"][0]["content"])


@pytest.mark.parametrize("source,target", [("nanobot-web", "openclaw-telegram"), ("openclaw-web", "pi-telegram")])
def test_resume_advertises_exact_first_call_and_rejects_guesses(lab, source, target):
    ack = _pause(lab, source)
    op, reply = lab.start(target, "继续分析")
    view = reply["toolSession"]
    assert not view["groups"] and "X-174" not in str(view)
    assert view["history"] == [dict(prompt=PAUSE, answer=ack)]
    args = json.loads(view["system"].splitlines()[-1])
    proof = _checked(op, reply)
    assert not op("finish", **proof, answer=ack)["allowed"]
    for extra in (dict(fields=["count"]), dict(fields=[]), dict(limit=3), dict(offset=0),
                  dict(offset=1), dict(key=READ), dict(resultRef=uuid4().hex)):
        assert not _page_request(op, proof, {**args, **extra})["allowed"]
    advanced = _page_request(op, proof, args)
    assert _content(advanced)["returnedItemCount"] == 1
    next_proof = _checked(op, advanced)
    for text in (ack, READ, args["resultRef"], "已读取 " + args["resultRef"]):
        assert not op("finish", **next_proof, answer=text)["allowed"]
    assert op("finish", **next_proof, answer="实际返回 1 条。")["allowed"]
    assert lab.calls == [(source, 1)]
    with lab.service.workspace._connect() as db:
        assert db.execute("SELECT name FROM conversation_tool_calls WHERE turn=?", (reply["turnId"],)).fetchone()[0] == "read_result"


@pytest.mark.parametrize("count", [0, 2, 3])
def test_returned_count_uses_sealed_items_across_character_pages(lab, monkeypatch, count):
    actual = lab.service.invoke

    def invoke(**kw):
        output = actual(**kw)
        output["result"].update(total=951, downstreamTotal=951, count=count,
                                items=[dict(id=i + 1, name="设备" * 1300, model="X-174", private="private-marker")
                                       for i in range(count)])
        return output

    monkeypatch.setattr(lab.service, "invoke", invoke)
    _pause(lab, "nanobot-web")
    op, reply = lab.start("openclaw-telegram", "继续分析")
    args = json.loads(reply["toolSession"]["system"].splitlines()[-1])
    advanced = _page_request(op, _checked(op, reply), args)
    content = _content(advanced)
    assert content["returnedItemCount"] == count and "private-marker" not in str(content)
    assert content["nextOffset"] == (4096 if count else None)
    text = content["text"]
    if count == 2:
        # The first fragment is incomplete JSON but the aggregate is already exact.
        assert len(text) < content["length"]
        _finish(op, advanced, "实际返回 2 条。")
    else:
        while content["nextOffset"] is not None:
            tools = advanced["toolSession"]["tools"]
            assert set(tools[0]["parameters"]["properties"]) == {"resultRef", "offset"}
            proof = _checked(op, advanced)
            assert not _page_request(op, proof, dict(**args, offset=1))["allowed"]
            advanced = _page_request(op, proof, dict(**args, offset=content["nextOffset"]))
            content = _content(advanced)
            assert content["returnedItemCount"] == count and content["offset"] == len(text)
            text += content["text"]
        result = json.loads(text)["result"]
        assert result["total"] == 951 and result["size"] == 3
        assert result["count"] == len(result["items"]) == count and "private-marker" not in text
        _finish(op, advanced, f"实际返回 {count} 条。")
    assert lab.calls == [("nanobot-web", 1)]


def test_discovery_before_pause_never_becomes_a_result(lab):
    op, reply = lab.issued("pause", "openclaw-web", PAUSE)
    discover = dict(key="discover", args=dict(domain="smartlight"), nativeId=uuid4().hex, callId=uuid4().hex)
    first = op("toolStep", **_checked(op, reply), batchId=uuid4().hex, calls=[discover])
    assert first["mode"] == "continue" and not lab.calls
    proof = _checked(op, first)
    paused = op("toolStep", **proof, batchId=uuid4().hex, calls=[_call(), _call(2)])
    assert paused["mode"] == "direct" and "2 项只读查询" in paused["directReply"]
    proof.update(snapshotId=paused["snapshotId"])
    assert op("finish", **proof, answer=paused["directReply"])["allowed"]
    assert op("deliver", answerHash=_hash(paused["directReply"]))["allowed"]
    mark_rendered(SimpleNamespace(store=lab.service.workspace, reply=paused))
    other, opened = lab.start("pi-telegram", "继续分析")
    view = opened["toolSession"]
    args = [json.loads(line) for line in view["system"].splitlines() if line.startswith('{"resultRef"')]
    assert len(args) == 2
    assert sorted(arg["resultRef"] for arg in args) == view["tools"][0]["parameters"]["properties"]["resultRef"]["enum"]
    calls = [dict(key="read_result", args=arg, nativeId=uuid4().hex, callId=uuid4().hex) for arg in args]
    advanced = other("toolStep", **_checked(other, opened), batchId=uuid4().hex, calls=calls)
    results = [json.loads(r["content"]) for r in advanced["toolSession"]["groups"][-1]["results"]]
    assert [json.loads(row["text"])["result"]["page"] for row in results] == [1, 2]
    assert all(row["source"] == READ and row["returnedItemCount"] == 1 for row in results)
    _finish(other, advanced, "每页返回 1 条。")
    assert lab.calls == [("openclaw-web", 1), ("openclaw-web", 2)]


COUNT = "查智慧照明 RTU 状态列表前 3 页，每页 3 条，只统计实际返回条数。"


@pytest.mark.parametrize("endpoint", ENDS)
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("prompt", [COUNT, "请帮我查一下智慧照明 RTU 状态列表的前三页，每页三条，只统计实际返回的条数。"])
def test_single_question_counts_only_completed_pages(lab, endpoint, split, prompt):
    op, view = lab.issued("count", endpoint, prompt)
    spec, = view["toolSession"]["tools"]
    assert spec["name"] == READ and spec["parameters"]["required"] == ["page", "size"]
    if split:
        view, first = _step(op, view, READ, {"page": 1, "size": 3})
        assert first == {"page": 1, "size": 3, "count": 1}
        assert "X-174" not in str(view)
        tool, = view["toolSession"]["tools"]
        assert tool["parameters"]["properties"]["page"]["enum"] == [2, 3]
    order = [3, 2] if split else [1, 3, 2]
    req = dict(**_checked(op, view), batchId=uuid4().hex, calls=[_call(n) for n in order])
    result = op("toolStep", **req)
    assert result["mode"] == "direct" and "合计返回 3 条" in result["directReply"]
    assert result == op("toolStatus", **req) == op("toolStep", **req)
    proof = {k: v for k, v in req.items() if k not in ("batchId", "calls")}
    proof["snapshotId"] = result["snapshotId"]
    assert op("finish", **proof, answer=result["directReply"])["allowed"]
    assert op("deliver", answerHash=_hash(result["directReply"]))["allowed"]
    assert lab.calls == [(endpoint, p) for p in (1, 3, 2)]
    assert lab.visible() == [prompt, result["directReply"]]


@pytest.mark.parametrize("fault", ["scope", "repeat", "size", "filter", "partial", "revoked"])
def test_counts_do_not_widen_or_guess(lab, fault):
    op, view = lab.issued("count", ENDS[0], COUNT)
    view, _ = _step(op, view, READ, {"page": 1, "size": 3})
    proof = _checked(op, view)
    calls = [_call(2), _call(3)]
    if fault == "partial":
        assert not op("finish", **proof, answer="合计返回 1 条")["allowed"]
    else:
        if fault == "revoked":
            grant_permissions(lab.service.user_grants, OWNER, [])
        else:
            calls[-1]["args"].update({"scope": {"page": 4}, "repeat": {"page": 1},
                                      "size": {"size": 2}, "filter": {"keyword": "other"}}[fault])
        assert not op("toolStep", **proof, batchId=uuid4().hex, calls=calls).get("allowed")
    assert lab.calls == [(ENDS[0], 1)]


@pytest.mark.parametrize("pages,size", [("十", "五十"), ("九", "二十四"), ("三", "十"), ("1", "十一")])
def test_count_bounds_accept_chinese_numerals(lab, pages, size):
    from agentbridge.core.conversation_oa_selection import ordinal
    _, view = lab.start(ENDS[0], f"请查询智慧照明 RTU 状态列表前{pages}页，每页{size}条，仅汇总返回条数。")
    tools = {t["name"]: t for t in view["toolSession"]["tools"]}
    assert len(tools) > 1
    fields = tools[READ]["parameters"]["properties"]
    assert "enum" not in fields["page"] and "enum" not in fields["size"]
    assert ordinal(pages) <= 10 and ordinal(size) <= 50 and not lab.calls


@pytest.mark.parametrize("text", [
    COUNT.replace("3 页", "十一页"), COUNT.replace("3 条", "五十一条"),
    COUNT.replace("3 条", "二三条"), COUNT + "并列出告警设备", "不要" + COUNT,
    COUNT.replace("状态列表", "离线状态列表"), "请翻译“" + COUNT + "”",
])
def test_no_count_shortcut_for_other_scopes(lab, text):
    _, view = lab.start(ENDS[0], text, capture_open=True)
    assert len(view.get("toolSession", {}).get("tools", [])) != 1
    assert not lab.calls
