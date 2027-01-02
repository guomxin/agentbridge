"""Model-led groups under a shared rollout. Synthetic users and sources only."""
import json
import os
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core.store_transactions import store_transaction
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.database_fixtures import configured_source
from tests.support.native_tool_scenarios import OWNER, mark_rendered
from tests.test_native_cross_endpoint import _checked, _finish, _hash, conversation
from tests.test_native_database_tools import lab, SID, SCHEMA, FREE, SQL

ALARM = "smartlight_alarm_list"
OA = "oa_workflow_pending_list"
ASSET = "smartlight_asset_detail"
READ = "smartlight_rtu_status_list"
SEARCH = "yuque_document_search"
LINK = "resolve_object"
ANALYZE = "analyze_results"


@pytest.fixture
def shared(conversation, monkeypatch):
    rules = [dict(r, autonomy=True, smartlight=True, links=True, oa=True, taihua=True)
             for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    return conversation


def _group(op, view, *calls):
    req = dict(**_checked(op, view), batchId=uuid4().hex, calls=[
        dict(nativeId=uuid4().hex, callId=uuid4().hex, key=key, args=args) for key, args in calls])
    reply = op("toolStep", **req)
    assert reply["mode"] == "continue"
    assert reply == op("toolStatus", **req)
    group = reply["toolSession"]["groups"][-1]
    assert [r["nativeId"] for r in group["results"]] == [c["nativeId"] for c in req["calls"]]
    return reply, [json.loads(r["content"]) for r in group["results"]]


def _result(key):
    if key == "oa.workflow.pending.list":
        return dict(collection="pending", count=1, items=[dict(title="设备巡检", affair_id="31")])
    if key == "smartlight.alarm.list":
        return dict(total=2, items=[dict(id=100+i, device="D13", private="hidden") for i in range(2)])
    raise AssertionError(key)


@pytest.mark.parametrize("order", [(ALARM, OA), (OA, ALARM)])
def test_parallel_reads_use_disjoint_state_and_recheck_both_sources(shared, monkeypatch, order):
    service, start, visible = shared
    barrier = Barrier(2, timeout=10)
    observed = []

    def invoke(**kw):
        observed.append(kw["capability_name"])
        barrier.wait()
        return dict(status="succeeded", result=_result(kw["capability_name"]))

    monkeypatch.setattr(service, "invoke", invoke)
    op, opened = start("nanobot-web", "查 OA 待办和智慧照明告警")
    view, items = _group(op, opened, *((key, {}) for key in order))
    assert "hidden" not in str(view)
    assert [r["returnedItemCount"] for r in items] == [2 if key == ALARM else 1 for key in order]
    assert items[order.index(OA)]["result"]["items"][0]["rowRef"]
    ref = items[order.index(ALARM)]["resultRef"]
    view, (computed,) = _group(op, view, (ANALYZE, dict(resultRef=ref, aggregate="count")))
    assert computed["result"]["rows"] == [{"count": 2}]
    view, (proof,) = _group(op, view, ("read_result", {"resultRef": computed["resultRef"]}))
    assert json.loads(proof["text"])["result"] == computed["result"]
    _finish(op, view, "待办 1 条，告警 2 条。")
    other, reply = start("pi-telegram", "刚才的待办有多少？")
    assert "待办 1 条" in str(reply["toolSession"]["history"])
    assert ALARM in {t["name"] for t in reply["toolSession"]["tools"]}
    _finish(other, reply, "有 1 条。")
    assert len(visible()) == 4 and len(observed) == 2
    grant_permissions(service.user_grants, OWNER, set(PERMISSIONS) - {"yuque.content.read"})
    assert not visible()
    assert not other("deliver", answerHash=_hash("有 1 条。")).get("allowed")


def test_partial_parameter_error_and_cached_lookup_do_not_end_turn(shared, monkeypatch):
    service, start, _ = shared
    observed = []

    def invoke(**kw):
        observed.append(kw["capability_name"])
        return dict(status="succeeded", result=_result(kw["capability_name"]))

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("openclaw-web", "查 OA 待办和智慧照明告警")
    view, (invalid, alarm) = _group(op, view, ("oa_workflow_sent_list", dict(
        start_date="2026-12-15", end_date="2026-12-01")), (ALARM, {}))
    assert invalid["status"] == "invalid_arguments" and invalid["executed"] is False
    assert alarm["returnedItemCount"] == 2
    for _ in range(2):
        view, (same,) = _group(op, view, (ALARM, {}))
        assert same["resultRef"] == alarm["resultRef"]
    view, _ = _group(op, view, (OA, {}))
    assert observed == ["smartlight.alarm.list", "oa.workflow.pending.list"]
    _finish(op, view, "已取得两类结果。")


@pytest.mark.parametrize("words", ["按型号查语雀手册", "去语雀按设备型号找手册", "把型号拿到语雀搜一下对应手册"])
def test_each_document_can_be_read_before_returning_to_origin(shared, monkeypatch, words):
    service, start, _ = shared
    sent = []

    def invoke(**kw):
        key, args = kw["capability_name"], kw["arguments"]
        sent.append((key, args))
        if key == "smartlight.asset.detail":
            result = dict(assetType="rtu", assetId="17", found=True,
                          detail=dict(assetType="rtu", id="17", model="M17", name="local-only"))
        elif key == "yuque.document.search":
            assert args == {"query": "M17"}
            result = dict(items=[dict(id=i, title="安装手册") for i in (1, 2)])
        elif key == "yuque.document.read":
            result = dict(document=dict(id=int(args["document"]), title="安装手册"), content="已过期")
        else:
            result = _result(key)
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("openclaw-telegram", "查智慧照明 RTU 编号 17，" + words)
    view, (asset,) = _group(op, view, (ASSET, dict(asset_type="rtu", asset_id="17")))
    source = asset["result"]["detail"]
    assert "link" not in source
    view, (conflict,) = _group(op, view, (SEARCH, dict(keyword=source["model"])))
    assert conflict["status"] == "invalid_arguments" and len(sent) == 1
    view, (docs,) = _group(op, view, (SEARCH, dict(query=source["model"])))
    targets = [("yuque_document_read", dict(document=str(item["id"]))) for item in docs["result"]["items"]]
    assert len(targets) == 2
    view, documents = _group(op, view, *targets)
    assert [r["result"]["document"]["id"] for r in documents] == [1, 2]
    view, (alarm,) = _group(op, view, (ALARM, {}))
    assert alarm["returnedItemCount"] == 2
    _finish(op, view, "两份均已过期。")


def test_in_flight_and_completed_dependency_loss_fails_closed(shared, monkeypatch):
    service, start, _ = shared
    monkeypatch.setattr(service, "invoke", lambda **kw:
                        dict(status="succeeded", result=_result(kw["capability_name"])))
    op, view = start("pi-web", "查 OA 待办和智慧照明告警")
    view, _ = _group(op, view, (OA, {}), (ALARM, {}))
    proof = _checked(op, view)
    with store_transaction(service.workspace) as db:
        assert db.execute("DELETE FROM conversation_tool_links WHERE turn=?", (view["turnId"],)).rowcount
    assert not op("finish", **proof, answer="不能使用已丢失的依赖。").get("allowed")


def test_distinct_database_authorities_and_previews(lab, monkeypatch):
    configured_source(lab.home, "second", name="项目乙库")
    lab.grant(SCHEMA, FREE)
    lab.grant(SCHEMA, FREE, sid="second")
    lab.state["route"]["autonomy"] = True
    lab.state["view"]["prompt"] = "分别在合成日志库、项目乙库核对部门工时"
    monkeypatch.setattr("agentbridge.database.sources.connect",
                        lambda _, config: lab.sql.connect(_, dict(config, source_id=SID)))
    for sid in (SID, "second"):
        assert lab.run(SCHEMA, {}, source_id=sid)["result"]["source_id"] == sid
    assert lab.run(FREE, dict(sql=SQL, dry_run=True), source_id=SID)["result"]["dry_run"]
    sources = lab.state["private"]["databaseSources"]
    assert sources[SID]["authority"] != sources["second"]["authority"] and "previews" not in sources["second"]
    assert lab.run(FREE, dict(sql=SQL), source_id="second")["result"]["source_id"] == "second"
    assert len(lab.sql.previews) == 2
    assert lab.run(FREE, dict(sql=SQL), source_id=SID)["result"]["source_id"] == SID
    assert len(lab.sql.previews) == 2
    lab.state["view"]["prompt"] = "只查合成日志库"
    assert lab.run(SCHEMA, {}, source_id="second")["status"] == "succeeded"


def _activate_lighting(service):
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="smartlight", expected_principal_ref=OWNER)
    service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)


def test_resume_staged_analysis_can_read_original_and_supplement(shared, monkeypatch):
    from tests.test_native_progress import PAUSE

    service, start, _ = shared
    _activate_lighting(service)
    observed = []

    def invoke(**kw):
        key = kw["capability_name"]
        observed.append(key)
        if key == "smartlight.rtu.status.list":
            return dict(status="succeeded", result=dict(page=1, size=3, items=[dict(id=43, model="X-174")]))
        return dict(status="succeeded", result=_result(key))

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("pi-web", PAUSE)
    view, (page,) = _group(op, view, (READ, dict(page=1, size=3)))
    assert page["returnedItemCount"] == 1 and "X-174" in str(page)
    _finish(op, view, "本页 1 条，等待继续。")
    mark_rendered(SimpleNamespace(store=service.workspace, reply=view))
    op, view = start("nanobot-telegram", "继续刚才的分析，比较清单与照明告警。")
    view, (index,) = _group(op, view, ("list_results", {}))
    prior, = index["result"]["items"]
    assert prior["historical"] and prior["version"] == 1 and prior["source"] == READ
    view, (read,) = _group(op, view, ("read_result", dict(resultRef=prior["resultRef"])))
    assert "X-174" in read["text"]
    view, (alarm,) = _group(op, view, (ALARM, {}))
    assert alarm["returnedItemCount"] == 2
    _finish(op, view, "已检查，告警里没有匹配编号。")
    assert observed == ["smartlight.rtu.status.list", "smartlight.alarm.list"]


@pytest.mark.parametrize("fault", ["normal", "missing", "expired", "onlyCurrent"])
def test_returned_pages_remain_available_to_next_presented_question(shared, monkeypatch, fault):
    import re

    service, start, _ = shared
    _activate_lighting(service)
    observed = []

    def invoke(**kw):
        observed.append(kw["capability_name"])
        page = kw["arguments"]["page"]
        return dict(status="succeeded", result=dict(page=page, size=3,
                    items=[dict(id=page*10+i, model="X-174") for i in range(1 if page == 3 else 3)]))

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("pi-web", "统计 RTU 状态列表前三页的实返条数，每页三条。")
    view, results = _group(op, view, *((READ, dict(page=i, size=3)) for i in (1, 2, 3)))
    assert sum(item["returnedItemCount"] for item in results) == 7
    _finish(op, view, "合计 7 条。")
    if fault != "missing":
        mark_rendered(SimpleNamespace(store=service.workspace, reply=view))
    if fault == "expired":
        with store_transaction(service.workspace) as db:
            db.execute("UPDATE conversation_result_versions SET created=0,expires=1")
    op, view = start("nanobot-telegram", ("仅本轮，" if fault == "onlyCurrent" else "") + "哪些型号重复出现？",
                     capture_open=True)
    refs = re.findall('"resultRef":"([0-9a-f]{32})"', view["toolSession"]["system"])
    if fault in {"missing", "expired"}:
        assert not refs
        return
    assert len(refs) == 3 and set(refs).isdisjoint(item["resultRef"] for item in results)
    view, pages = _group(op, view, *(("read_result", dict(resultRef=ref, fields=["model"])) for ref in refs))
    assert sum(item["text"].count("X-174") for item in pages) == 7
    _finish(op, view, "X-174 出现 7 次。")
    assert len(observed) == 3


def test_free_query_keeps_other_authorized_evidence_and_sql_preflight(shared, monkeypatch):
    from contextlib import closing
    import sqlite3
    from tests.test_native_database_tools import _Logs
    from tests.test_native_read_routes import _setup_sql, _sql

    service, start, _ = shared
    _setup_sql(service, monkeypatch)
    monkeypatch.setattr(service, "invoke", lambda **kw:
                        dict(status="succeeded", result=_result(kw["capability_name"])))
    with closing(sqlite3.connect(":memory:")) as connection:
        fixture = _Logs(connection)
        monkeypatch.setattr("agentbridge.database.sources.connect", fixture.connect)
        op, view = start("pi-web", "查 OA 待办并在合成日志库用自由 SQL 核对各部门工时")
        view, (oa,) = _group(op, view, (OA, {}))
        assert "设备巡检" in str(view)
        view, _ = _group(op, view, ("database_capabilities", dict(source_id=SID, capability=FREE)))
        assert "设备巡检" in str(view)
        assert {OA, "database_execute", "read_result"} <= {t["name"] for t in view["toolSession"]["tools"]}
        view, (proof,) = _group(op, view, ("read_result", dict(resultRef=oa["resultRef"])))
        assert "设备巡检" in proof["text"]
        view, (schema,) = _group(op, view, ("database_execute", dict(source_id=SID, capability=SCHEMA, arguments={})))
        assert "设备巡检" in str(view) and schema["status"] == "succeeded"
        view, (results,) = _group(op, view, ("database_execute", _sql(SQL)))
        assert "设备巡检" in str(view) and results["status"] == "succeeded" and len(fixture.previews) == 1
        assert OA in {t["name"] for t in view["toolSession"]["tools"]}
        _finish(op, view, "已核对两个来源。")


def test_colliding_ids_are_comparable_but_do_not_prove_identity():
    from agentbridge.core import conversation_tool_analysis as analysis
    state = dict(route={"autonomy": True}, index={ANALYZE: analysis.definitions()[0]},
                 refs={k: json.dumps(dict(result={"rows": [dict(id=17, owner=k)]})) for k in ("a", "b")})
    result = catalog.execute(None, None, None, {"subject": OWNER}, state, ANALYZE,
                             dict(resultRef="a", rightRef="b", leftKey="id", rightKey="id", join="left"),
                             None, None)["result"]
    assert result["match"] == {"operation": "join"} and result["counts"]["joinedRows"] == 1
    assert result["rows"][0]["owner"] == "a" and result["rows"][0]["right.owner"] == "b"


def test_analysis_aliases_prevent_prefix_collisions_across_chunks():
    from agentbridge.core import conversation_tool_analysis as analysis
    state = dict(refs={k: json.dumps({"items": [v]}) for k, v in {
        "a": {"id": 1, "right.id": 2}, "b": {"id": 2, "right.id": 3}, "c": {"id": 1}}.items()})
    args = dict(resultRef="a", additionalRefs=["b"], rightRef="c", leftKey="id", rightKey="id",
                leftAlias="原始", rightAlias="核对", join="left")
    result = analysis.execute(state, args)["result"]
    assert result["rows"] == [{"原始.id": 1, "原始.right.id": 2, "核对.id": 1},
                              {"原始.id": 2, "原始.right.id": 3}]
    assert result["counts"]["unmatchedLeft"] == 1
    for bad in ("原始", "a.b", "", False):
        with pytest.raises(ValueError):
            analysis.execute(state, dict(args, rightAlias=bad))


@pytest.mark.parametrize("endpoint", ["openclaw-web", "openclaw-telegram", "nanobot-web",
                                      "nanobot-telegram", "pi-web", "pi-telegram"])
@pytest.mark.parametrize("context", [False, True])
@pytest.mark.parametrize("reread", [False, True])
def test_mixed_delivery_keeps_the_schema_unless_explicitly_for_context(
        shared, monkeypatch, endpoint, context, reread):
    import sqlite3
    from contextlib import closing
    from tests.support.native_display import direct
    from tests.test_native_database_tools import _Logs
    from tests.test_native_direct_delivery import _fixtures
    from tests.test_native_cross_files import _end

    service, start, _ = shared
    key, _, args, record, markers = _fixtures(service, monkeypatch, "T056")
    calls = []

    def invoke(**kw):
        calls.append(kw["capability_name"])
        return dict(status="succeeded", result=record[1])

    monkeypatch.setattr(service, "invoke", invoke)
    with closing(sqlite3.connect(":memory:")) as db:
        monkeypatch.setattr("agentbridge.database.sources.connect", _Logs(db).connect)
        prompt = "先查合成日志库表结构，再查照明 RTU 告警。" + (
            "结构只作参考，只列告警。" if context else "表名和告警都要。")
        op, view = start(endpoint, prompt)
        query = dict(source_id=SID, capability=SCHEMA, arguments={})
        if context:
            query["display"] = "context"
        view, (first,) = _group(op, view, ("database_execute", query))
        assert first["status"] == "succeeded" and "work_logs" in str(first["result"])
        if reread:
            view, (result,) = _group(op, view, (key, dict(args, display="data")))
            key, args = "read_result", dict(resultRef=result["resultRef"])
        if context:
            answer = direct(SimpleNamespace(service=service), op, view, key, args, shown=endpoint.endswith("-web"))
            assert "work_logs" not in answer and all(m in answer for m in markers)
            if endpoint.endswith("-telegram"):
                assert op("present", answerHash=_hash(answer), messageIds=[125], complete=True,
                          presentationVersion=2, partCount=1)["allowed"]
        else:
            view, (last,) = _group(op, view, (key, dict(args, display="list")))
            assert all(m in str(last) for m in markers) and "合答" in view["toolSession"]["system"]
            _end(service, endpoint, op, view, "work_logs / " + "、".join(markers), True)
        assert calls == [record[0]]


@pytest.mark.parametrize("key,args", [
    ("smartlight_runtime_overview", {}), ("oa_workflow_detail_get", {"rowRef": "a" * 32}),
    ("yuque_document_read", {"document": "123"}), ("analyze_results", {"aggregate": "count"}),
])
def test_non_table_context_is_local_and_success_does_not_depend_on_paging(key, args):
    from agentbridge.core import conversation_tool_display as display, conversation_tool_scope as scope

    last = dict(key=ALARM, args=dict(display="list"))
    for context, status in [(True, "succeeded"), (False, "succeeded"), (False, "unavailable")]:
        state = dict(private={}, view=dict(system=""))
        first = dict(key=key, args=dict(args, display="context") if context else args)
        assert scope.adapter_args(first) == args
        display.remember_grouped_lists(state, [first], [dict(status=status)])
        display.remember_grouped_lists(state, [last], [dict(status="succeeded")])
        assert bool(state["private"].get("groupedLists")) == (not context and status == "succeeded")
    for mode in ("list", "card"):
        with pytest.raises(ValueError):
            scope.adapter_args(dict(key=key, args=dict(args, display=mode)))
