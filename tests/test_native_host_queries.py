"""Native host choices constrained by field, action, visible hierarchy and source."""
from datetime import datetime
import json
from unittest.mock import patch

import pytest

from agentbridge.core import conversation_tool_oa as oa, conversation_tool_scope as scope
from agentbridge.core import conversation_tool_files as files
from agentbridge.core import conversation_tool_links as links
from agentbridge.core import conversation_tool_analysis as analysis
from agentbridge.database.independent import DatabaseRejected, IndependentDatabase
from tests.database_fixtures import configured_source
from tests.test_native_cross_endpoint import ENDS, conversation
from tests.test_native_multisource import shared, _group, ASSET, LINK, SEARCH, ALARM, OA, _result
from tests.test_native_context_decisions import client, _new_document, _project
from tests.test_native_database_tools import lab, SCHEMA, FREE, SQL, SID, EXECUTE, CATALOG
from tests.test_native_files import client as reports, _report

DONE = "oa_workflow_done_list"
TEAM = "taihua_work_log_team_list"
MINE = "taihua_work_log_my_list"
X12 = ("这周南区项目交付风险在哪？结合告警、维修、泰华团队日志、OA 待办和语雀资料给出依据，"
       "更新我引用的周报，先别发送。请把已交付和待验收项目都列全，逐项写清各自的交付状态、告警状态、"
       "记录中的编号是什么编号，说明哪些对应关系尚不能确定。")


def test_each_query_window_uses_its_own_arguments():
    row = dict(prompt="对比上月与本月 OA 已办",
               created=datetime.fromisoformat("2026-12-27T10:00:00+08:00").timestamp())
    state = {"route": {"autonomy": True}}
    for kind, start, end in [("previous_calendar_month", "2026-11-01", "2026-11-30"),
                             ("current_calendar_month", "2026-12-01", "2026-12-27")]:
        absolute = dict(start_date=start, end_date=end)
        relative = dict(temporal=dict(kind=kind))
        oa.validate(DONE, relative)
        assert oa._arguments(row, state, DONE, absolute) == oa._arguments(row, state, DONE, relative) == absolute
        history = oa._arguments(row, state, "oa_workflow_history_query", dict(relative, collection="done"))
        assert history["temporal"] == dict(kind="absolute_range", start=start, end=end, date_basis="processed_at")
    with pytest.raises(ValueError):
        oa.validate(DONE, dict(absolute, **relative))
    with pytest.raises(ValueError):
        oa._arguments(dict(row, prompt="只查上个月 OA 已办"), state, DONE, absolute)


@pytest.mark.parametrize("endpoint", ENDS)
def test_multiple_periods_survive_unrelated_failure(shared, monkeypatch, endpoint):
    service, start, _ = shared
    observed = []

    def invoke(**kw):
        assert kw["capability_name"] == "oa.workflow.done.list"
        observed.append(kw["arguments"])
        return dict(status="succeeded", result=dict(collection="done", items=[]))

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start(endpoint, "对比上月与本月 OA 已办")
    periods = [dict(temporal=dict(kind=k)) for k in ("previous_calendar_month", "current_calendar_month")]
    _, (past, failed, current) = _group(op, view, (DONE, periods[0]), ("read_result", dict(resultRef="unknown")),
                                         (DONE, periods[1]))
    assert past["status"] == current["status"] == "succeeded"
    assert failed["status"] == "invalid_arguments" and failed["executed"] is False
    assert len(observed) == 2 and observed[0]["end_date"] < observed[1]["start_date"]
    assert all(set(x) == {"start_date", "end_date"} for x in observed)


@pytest.mark.parametrize("suffix,allowed", [
    ("，不要把结果发给别人", True), ("，先别发送", True), ("，不办理", True), ("，只查不发送", True),
    ("，不得把型号传给语雀", False), ("，先别查语雀", False), ("，不跨系统传值", False),
    ("，别把设备型号发给语雀", False), ("，不能传给语雀", False),
    ("，说明哪些对应关系尚不能确定", True), ("，把仍不能证实的部分标出来", True),
    ("，哪些判断还不能直接下结论？", True), ("，不可据此断定两者相同", True),
    ("，不能确认的单列，不能把型号带到语雀", False), ("，不能确定时禁止传值", False),
    ("，不能确认后再转给语雀", False), ("，严禁泄露设备编码", False),
    ("，不要按型号搜索语雀", False), ("，对缺项不能想当然", True),
    ("，无法核实时不要揣测", True), ("，仍不明确时再查语雀", True),
])
def test_user_restriction_applies_to_its_action(shared, monkeypatch, suffix, allowed):
    service, start, _ = shared
    observed = []

    def invoke(**kw):
        key = kw["capability_name"]
        observed.append((key, kw["arguments"]))
        if key == "smartlight.asset.detail":
            result = dict(assetType="rtu", assetId="17", found=True,
                          detail=dict(assetType="rtu", id="17", model="M17", name="local-only"))
        else:
            assert key == "yuque.document.search"
            result = dict(items=[dict(id=1, title="设备手册")])
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("nanobot-web", "查智慧照明 RTU 编号17，按设备型号查语雀手册" + suffix, capture_open=True)
    names = {spec["name"] for spec in view["toolSession"]["tools"]}
    view, (asset,) = _group(op, view, (ASSET, dict(asset_type="rtu", asset_id="17")))
    assert ("link" in asset["result"]["detail"]) == allowed
    if suffix == "，先别查语雀":
        assert ASSET in names and not {LINK, SEARCH} & names
        assert len(observed) == 1
        return
    lookup = dict(fromRef=asset["resultRef"], rowIndex=0, field="model", targetTool=SEARCH, targetArgument="query")
    view, (valid, bad, raw) = _group(op, view, (LINK, lookup), (LINK, dict(lookup, field="name")),
                                    (SEARCH, {"query": "M17"}))
    assert (valid["status"] == "succeeded") == allowed
    assert bad["status"] == "invalid_arguments" and raw["status"] == "source_condition_required"
    assert observed[1:] == ([("yuque.document.search", {"query": "M17"})] if allowed else [])


@pytest.mark.parametrize("ban,allowed", [("先别发送报告", True), ("不要给其他人发消息", True),
                                        ("禁止把型号发给语雀", False), ("别发送设备编号", False)])
def test_repeated_device_evidence_retains_action_scoped_links(shared, monkeypatch, ban, allowed):
    service, start, _ = shared
    captures = []

    def invoke(**kw):
        key = kw["capability_name"]
        captures.append((key, kw["arguments"]))
        if key == "smartlight.rtu.status.list":
            payload = dict(items=[dict(id=17, model="Z72")])
        elif key == "smartlight.asset.detail":
            payload = dict(assetType="rtu", assetId="17", found=True,
                           detail=dict(assetType="rtu", id="17", model="Z72"))
        elif key == "yuque.document.search":
            payload = dict(items=[dict(id=4, title="现行手册")])
        else:
            assert key == "yuque.document.read"
            payload = dict(document=dict(id=4, title="现行手册"), content="预留 53 厘米")
        return dict(status="succeeded", result=payload)

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("pi-web", ban + "，去智慧照明看 17 号 RTU 的型号，再拿型号去语雀核实手册。")
    view, (row, detail) = _group(op, view, ("smartlight_rtu_status_list", {}), (ASSET, dict(asset_type="rtu", asset_id="17")))
    for item in (row["result"]["items"][0], detail["result"]["detail"]):
        assert bool(item.get("link")) == allowed
    if allowed:
        link = row["result"]["items"][0]["link"]
        assert link == detail["result"]["detail"]["link"]
        view, (found,) = _group(op, view, (LINK, link))
        view, (result,) = _group(op, view, (LINK, found["result"]["items"][0]["link"]))
        assert "53 厘米" in result["result"]["content"]
        assert captures[2:] == [("yuque.document.search", {"query": "Z72"}), ("yuque.document.read", {"document": "4"})]


def test_host_chooses_placement_by_type_not_question_template(shared, monkeypatch):
    service, start, _ = shared
    observed = []

    def invoke(**kw):
        key = kw["capability_name"]
        observed.append((key, kw["arguments"]))
        if key == "smartlight.alarm.list":
            result = dict(items=[dict(deviceCode="D1"), dict(deviceCode="D2")])
        elif key == "smartlight.maintenance_record.list":
            result = dict(items=[dict(deviceCode="D2")])
        elif key == "taihua.project.search":
            result = dict(items=[])
        else:
            result = _result(key)
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("pi-web", "核实最值得关注的风险")
    view, (alarms, _) = _group(op, view, (ALARM, {}), (OA, {}))
    args = dict(fromRef=alarms["resultRef"], field="deviceCode", rowIndex=1,
                targetTool="smartlight_maintenance_record_list", targetArgument="keyword")
    view, (bad, good, search, mismatch) = _group(
        op, view, (LINK, dict(args, rowIndex=2)), (LINK, args), (LINK, dict(args, targetTool=links.PROJECT)),
        (LINK, dict(args, targetTool=links.READ, targetArgument="document")))
    assert search["match"]["operation"] == "search"
    assert bad["status"] == mismatch["status"] == "invalid_arguments"
    assert good["result"]["items"] == [dict(deviceCode="D2")]
    assert observed[2:] == [("smartlight.maintenance_record.list", {"keyword": "D2"}),
                            ("taihua.project.search", {"keyword": "D2"})]


@pytest.mark.parametrize("tool", [MINE, TEAM])
def test_original_document_code_filters_without_forwarding_text(client, monkeypatch, tool):
    _project(client)
    _new_document(client)
    window = dict(start_date="2026-12-21", end_date="2026-12-27")
    observed = []

    def invoke(**kw):
        observed.append(kw["arguments"])
        return dict(status="succeeded", result=dict(
            startDate=window["start_date"], endDate=window["end_date"], total=4, hasMore=True, nextOffset=3,
            items=[dict(logDate="2026-12-23", projectCode=code, projectName="同名", content=text)
                   for code, text in [("B36", "已完成"), ("B360", "未开始"), (None, "待核对")]]))

    monkeypatch.setattr(client.service, "invoke", invoke)
    client.open("沿用这版周报，按项目约定的周期补齐本期泰华日志，写成两段。")
    blocked, unbound, selected = client.call((tool, dict(window, keyword="B36")),
                                             (tool, dict(window, project_code="B3")),
                                             (tool, dict(window, project_code="B36")))
    assert observed == [window]
    assert blocked["status"] == "source_condition_required" and unbound["status"] == "invalid_arguments"
    result = selected["result"]
    assert result["items"] == [dict(logDate="2026-12-23", projectCode="B36", projectName="同名", content="已完成")]
    assert result["total"] == 4 and result["count"] == 1 and result["partial"]
    assert result["projectFilter"]["missingCode"] == 1
    assert "未开始" not in str(selected) and "待核对" not in str(selected)


def test_search_excerpt_cannot_supply_filter_until_original_is_read(client):
    _project(client)
    _new_document(client)
    client.open("你好")
    client.finish("你好！")
    client.open("看看之前文稿写了什么")
    found, = client.call(("search_context", dict(kind="document", query="合成项目")))
    item, = found["result"]["items"]
    query = (TEAM, dict(project_code="B36", start_date="2026-12-21", end_date="2026-12-27"))
    with patch.object(client.service, "invoke", return_value=dict(status="succeeded", result=dict(items=[]))) as invoke:
        blocked, = client.call(query)
        assert blocked["status"] == "invalid_arguments" and not invoke.called
        value, = client.call(("read_context", dict(contextRef=item["contextRef"])))
        assert value["result"]["document"]["version"] == 1
        selected, = client.call(query)
        assert selected["status"] == "succeeded" and "project_code" not in invoke.call_args.kwargs["arguments"]


@pytest.mark.parametrize("words,allowed", [("东区下属综合部", True), ("西区/综合部", False), ("综合部", False)])
def test_export_uses_unique_visible_hierarchy(reports, words, allowed):
    reports.open("请导出" + words + "通讯录为 CSV")
    rows = [dict(name="东区", department_id="1"), dict(name="西区", department_id="2"),
            dict(name="综合部", department_id="3", parent_department_id="1"),
            dict(name="综合部", department_id="4", parent_department_id="2")]
    with patch.object(reports.service, "invoke", return_value=dict(status="succeeded", result=dict(items=rows))):
        tree, = reports.call(("oa_addressbook_organization_tree", {}))
    ref = tree["result"]["items"][2]["departmentRef"]
    with patch.object(reports.service, "invoke", side_effect=lambda **kw: _report(reports, **kw)) as invoke:
        answer, = reports.call((files.ADDRESS, dict(source="department_members", departmentRef=ref)))
        if allowed:
            assert answer["status"] == "succeeded" and invoke.call_args.kwargs["arguments"]["department_id"] == "3"
        else:
            assert answer["status"] == "confirmation_required" and not invoke.called


@pytest.mark.parametrize("name,kind", [("配电柜", "cabinet"), ("终端", "rtu"), ("灯柱", "lamppost")])
def test_asset_alias_has_one_consistent_interpretation(reports, name, kind):
    reports.open("请导出智慧照明" + name + "为 CSV")
    with patch.object(reports.service, "invoke", side_effect=lambda **kw: _report(reports, **kw)) as invoke:
        answer, = reports.call((files.REPORT, dict(report_type="asset_inventory", asset_type=kind)))
        assert answer["status"] == "succeeded" and invoke.call_args.kwargs["arguments"]["asset_type"] == kind


def test_changed_schema_invalidate_source_cache_and_corrective_guidance(lab):
    lab.grant(SCHEMA, FREE)
    lab.state["route"]["autonomy"] = True
    call = dict(key=EXECUTE, args=dict(source_id=SID, capability=SCHEMA, arguments={}))
    prior = scope._read_key(lab.state, call)
    lab.run(FREE, dict(sql=SQL, dry_run=True), source_id=SID)
    with patch.object(IndependentDatabase, "execute", side_effect=DatabaseRejected("DATABASE_SCHEMA_CHANGED")):
        failure = lab.run(FREE, dict(sql=SQL), source_id=SID)
    assert failure["recovery"]["action"] == "inspect_schema"
    assert scope._read_key(lab.state, call) != prior
    assert not lab.state["private"]["databaseSources"][SID].get("previews")


def test_multi_source_exclusion_and_discovery_are_independent(lab):
    lab.state["route"]["autonomy"] = True
    configured_source(lab.home, "second", name="项目乙库")
    lab.grant(SCHEMA)
    lab.grant(SCHEMA, sid="second")
    lab.state["view"]["prompt"] = "排除项目乙库，查看其他数据库的结构"
    assert lab.run(SCHEMA, {}, source_id=SID)["code"] == "DATABASE_SOURCE_SELECTION_REQUIRED"
    assert lab.call(CATALOG, {})["status"] == "succeeded"
    assert lab.run(SCHEMA, {}, source_id=SID)["status"] == "succeeded"
    assert lab.run(SCHEMA, {}, source_id="second")["code"] == "DATABASE_SOURCE_SELECTION_REQUIRED"


def test_join_pages_by_composite_columns_and_time_window():
    def page(*items):
        return json.dumps(dict(items=items))

    state = dict(refs={
        "a": page(dict(id=1, category="X", created="2026-12-15T10:00:00")),
        "b": page(dict(id=1, category="Y", created="2026-12-15T10:01:00")),
        "c": page(dict(number=1, kind="X", done="2026-12-15T09:59:00")),
        "d": page(dict(number=1, kind="X", done="2026-12-15T10:00:55"), dict(number=1, kind="Y", done=None)),
    })
    args = dict(resultRef="a", additionalRefs=["b"], rightRef="c", rightAdditionalRefs=["d"],
                join="inner", leftKeys=["id", "category"], rightKeys=["number", "kind"],
                leftTime="created", rightTime="done", minGapSeconds=0, maxGapSeconds=60)
    value = analysis.execute(state, args)["result"]
    assert value["counts"]["joinedRows"] == 1 and value["rows"][0]["category"] == "X"
    assert value["counts"]["unmatchedRight"] == 2 and value["counts"]["rightMissingTime"] == 1
    assert value["coverage"] == "partial"
    for extra in [dict(additionalRefs=["a"]), dict(rightKeys=["number"]), dict(minGapSeconds=61),
                  dict(leftKey="id", rightKey="number")]:
        with pytest.raises(ValueError):
            analysis.execute(state, {**args, **extra})


@pytest.mark.parametrize("listing,arg", [(SEARCH, "query"), ("yuque_document_catalog", "keyword")])
def test_multisource_document_read_uses_only_offered_ids(shared, monkeypatch, listing, arg):
    service, start, _ = shared
    observed = []

    def invoke(**kw):
        key, args = kw["capability_name"], kw["arguments"]
        if key == "yuque.document.read":
            observed.append(args)
            payload = dict(document=dict(id=int(args["document"])), content="留存复测记录")
        elif key == "oa.workflow.pending.list":
            payload = _result(key)
        else:
            payload = dict(items=[dict(id=5, title="过期"), dict(id=9, title="现行"), dict(id="3x", title="无效")])
        return dict(status="succeeded", result=payload)

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("openclaw-web", "对照南区 OA 待办和语雀验收要求，查证后写周报，先别发送。")
    view, (found, _) = _group(op, view, (listing, {arg: "南区"}), (OA, {}))
    old, chosen, bad = found["result"]["items"]
    assert old["link"] != chosen["link"] and "link" not in bad
    read = "yuque_document_read"
    view, (selected, forged, title, extra) = _group(
        op, view, (read, dict(document="9", max_rows=40)), (read, dict(document="3")),
        (read, dict(document="现行")), (read, dict(document="9", book="未核验")))
    assert selected["result"]["content"] == "留存复测记录"
    assert {r["status"] for r in (forged, title, extra)} == {"source_condition_required"}
    view, (via_link,) = _group(op, view, (LINK, chosen["link"]))
    assert via_link["result"]["document"]["id"] == 9
    assert observed == [dict(document="9", max_rows=40), dict(document="9")]


@pytest.mark.parametrize("endpoint", ENDS)
def test_evidence_limits_do_not_block_verified_document_navigation(shared, monkeypatch, endpoint):
    service, start, _ = shared
    read_ids = []

    def invoke(**kw):
        key = kw["capability_name"]
        if key == "yuque.document.search":
            result = dict(items=[dict(id=15, title="旧版"), dict(id=29, title="南区验收")])
        elif key == "yuque.document.read":
            read_ids.append(kw["arguments"]["document"])
            result = dict(document=dict(id=29), content="分批验收")
        else:
            result = _result(key)
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start(endpoint, X12)
    view, (_, _, found) = _group(op, view, (OA, {}), (ALARM, {}), (SEARCH, dict(query="南区 项目 交付 风险")))
    page = dict(fromRef=found["resultRef"], rowIndex=1, field="id", targetTool=links.READ, targetArgument="document")
    link = found["result"]["items"][1]["link"]
    _, (direct, via_link, via_page, forged) = _group(
        op, view, (links.READ, dict(document="29")), (LINK, link), (LINK, page), (links.READ, dict(document="30")))
    assert [r["result"]["content"] for r in (direct, via_link, via_page)] == ["分批验收"] * 3
    assert forged["status"] == "source_condition_required" and read_ids == ["29"] * 3


@pytest.mark.parametrize("suffix", ["禁止跨系统传值", "各自查，不能把型号交给语雀", "不跨系统关联"])
def test_navigation_pin_cannot_be_used_for_cross_source_search(shared, monkeypatch, suffix):
    service, start, _ = shared
    queries = []

    def invoke(**kw):
        key = kw["capability_name"]
        if key == "smartlight.asset.detail":
            result = dict(assetType="rtu", assetId="17", found=True, detail=dict(assetType="rtu", id="17", model="M17"))
        elif key == "yuque.document.search":
            queries.append(kw["arguments"]["query"])
            result = dict(items=[dict(id=29, title="南区资料")])
        else:
            assert key == "yuque.document.read" and kw["arguments"] == dict(document="29")
            result = dict(document=dict(id=29), content="南区记录")
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("pi-web", "查智慧照明 RTU 编号17，核对语雀南区资料，" + suffix)
    view, (device, docs) = _group(op, view, (ASSET, dict(asset_type="rtu", asset_id="17")),
                                  (SEARCH, dict(query="南区")))
    assert not device["result"]["detail"].get("link")
    page = dict(fromRef=device["resultRef"], rowIndex=0, field="model", targetTool=SEARCH, targetArgument="query")
    _, (typed, raw, linked, direct) = _group(op, view, (LINK, page), (SEARCH, dict(query="M17")),
                                            (LINK, docs["result"]["items"][0]["link"]),
                                            (links.READ, dict(document="29")))
    assert typed["status"] == "invalid_arguments" and raw["status"] == "source_condition_required"
    assert direct["result"]["content"] == linked["result"]["content"] == "南区记录"
    assert queries == ["南区"]


@pytest.mark.parametrize("suffix", ["正文不要读", "只看标题", "仅查看文档标题", "全文暂时别打开", "不用读取正文"])
def test_user_metadata_only_limit_blocks_typed_and_raw_document_read(shared, monkeypatch, suffix):
    service, start, _ = shared
    prompt = "查语雀南区资料，文档编号29，" + suffix
    assert not links.permits_content(prompt)
    assert scope._foreign(dict(view=dict(prompt=prompt), private={}), links.READ, dict(document="29"))

    def invoke(**kw):
        assert kw["capability_name"] == "yuque.document.search"
        return dict(status="succeeded", result=dict(items=[dict(id=29, title="南区资料")]))

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("nanobot-web", prompt, capture_open=True)
    names = {tool["name"] for tool in view["toolSession"]["tools"]}
    assert SEARCH in names
    view, (docs,) = _group(op, view, (SEARCH, dict(query="南区")))
    assert "link" not in docs["result"]["items"][0]
    if links.READ not in names:  # Explicit detail bans may also narrow the catalog.
        assert LINK not in names
        return
    page = dict(fromRef=docs["resultRef"], rowIndex=0, field="id", targetTool=links.READ, targetArgument="document")
    _, (typed, direct) = _group(op, view, (LINK, page), (links.READ, dict(document="29")))
    assert typed["status"] == "invalid_arguments"
    assert direct["status"] == "source_condition_required" and direct["canRevise"] is False


@pytest.mark.parametrize("endpoint", ENDS)
def test_platform_inspection_does_not_block_a_multisource_first_group(shared, monkeypatch, endpoint):
    from agentbridge.core import conversation_tool_catalog as catalog

    service, start, _ = shared
    observed = []

    def invoke(**kw):
        observed.append(kw["capability_name"])
        return dict(status="succeeded", result=_result(kw["capability_name"]))

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start(endpoint, "查 OA 待办和智慧照明告警，同时看看可用的助手。")
    _, (items, pending, profile, invalid, alarms, unavailable) = _group(
        op, view, (catalog.CATALOG, {}), (OA, {}), (catalog.PROFILE, {}),
        (catalog.DETAIL, {}), (ALARM, {}), (catalog.DETAIL, {"skill_id": "unassigned"}))
    assert "items" in items and {"OA", "智慧照明"} <= set(profile["domains"])
    assert invalid["status"] == unavailable["status"] == "invalid_arguments"
    assert invalid["executed"] is False
    assert pending["returnedItemCount"] == 1 and alarms["returnedItemCount"] == 2
    assert observed == ["oa.workflow.pending.list", "smartlight.alarm.list"]


def test_reviewed_platform_metadata_complete_and_separate_from_side_effects():
    from agentbridge.core import conversation_tool_catalog as catalog
    from agentbridge.core import conversation_tool_proposal as proposal

    assert {spec["name"] for spec in catalog._BASE} <= scope._PLATFORM_READS
    assert not (catalog.FILE_KEYS | catalog.WATCH_KEYS | oa.SINGLE_ONLY | set(proposal.KEYS)) & scope._PLATFORM_READS
    assert "inspect_material" not in scope._PLATFORM_READS


def test_user_phrase_tokenization_and_verified_page_metadata(shared, monkeypatch):
    service, start, _ = shared
    observed = []

    def invoke(**kw):
        key, args = kw["capability_name"], kw["arguments"]
        if key == "taihua.project.search":
            result = dict(items=[dict(name="巡检", code="A01")])
        elif key == "yuque.document.search":
            observed.append(args)
            result = dict(items=[])
        else:
            result = _result(key)
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("pi-web", "查北区项目交付风险，结合 OA、泰华、语雀。")
    view, (_, projects) = _group(op, view, (OA, {}), ("taihua_project_search", dict(keyword="北区")))
    args = dict(fromRef=projects["resultRef"], rowIndex=0, field="name", kind="project", purpose="search",
                targetDomain="yuque", targetTool=SEARCH, targetArgument="query", transform="trim")
    _, (valid, wrong, segmented, altered) = _group(
        op, view, (LINK, args), (LINK, dict(args, purpose="read")),
        (SEARCH, dict(query="北区 项目 交付 风险")), (SEARCH, dict(query="北区 其他 风险")))
    assert valid["status"] == segmented["status"] == "succeeded"
    assert wrong["status"] == "invalid_arguments" and altered["status"] == "source_condition_required"
    assert observed == [dict(query="巡检"), dict(query="北区 项目 交付 风险")]


@pytest.mark.parametrize("endpoint", ENDS)
def test_verified_separate_search_terms_and_typed_codes(shared, monkeypatch, endpoint):
    service, start, _ = shared
    sent = []

    def invoke(**kw):
        key, args = kw["capability_name"], kw["arguments"]
        if key == "taihua.work_log.team.list":
            result = dict(items=[dict(projectCode="J31", projectName="南区", content="内部记录")])
        elif key == "smartlight.alarm.list":
            result = dict(items=[dict(id=87, deviceCode="B81", message="内部备注")])
        else:
            assert key in ("yuque.document.search", "yuque.document.catalog")
            sent.append(args)
            result = dict(items=[dict(id=23, title="候选资料")])
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start(endpoint, X12)
    view, (alarm, log) = _group(op, view, (ALARM, {}), (TEAM, {}))
    device = dict(fromRef=alarm["resultRef"], rowIndex=0, field="deviceCode", targetTool=SEARCH, targetArgument="query")
    project = dict(fromRef=log["resultRef"], rowIndex=0, field="projectCode",
                   targetTool="yuque_document_catalog", targetArgument="keyword")
    assert device in alarm["links"] and project in log["links"]
    assert not {"message", "content", "id"} & {p["field"] for p in alarm["links"] + log["links"]}
    view, (raw, missing, wrong, ok) = _group(
        op, view, (SEARCH, dict(query="B81")), (SEARCH, dict(query="南区 复测")),
        (LINK, dict(device, field="id")), (SEARCH, dict(query="南区 验收")))
    assert raw["status"] == missing["status"] == "source_condition_required"
    assert wrong["status"] == "invalid_arguments" and device in wrong["links"]
    assert raw["canRevise"] and raw["executed"] is False and device in raw["links"]
    assert ok["status"] == "succeeded" and sent == [dict(query="南区 验收")]
    _, (matched, listed) = _group(op, view, (LINK, device), (LINK, project))
    assert all(item["match"]["operation"] == "search" for item in [matched, listed])
    assert sent[1:] == [dict(query="B81"), dict(keyword="J31")]


@pytest.mark.parametrize("requested,allowed", [
    ("复核 状态", True), ("状态 复核", True), ("海港 W-317", True), ("W-31", False), ("317", False),
    ("海港 查", False), ("海港 海港", False), ("海港状态", False), ("海港 未给词", False),
    ("海港 Q129", False), ("海港 F-28", False), ("海港 R56", False),
])
def test_terms_are_whole_original_conditions_not_guessed_ids(requested, allowed):
    prompt = "到语雀复核海港的设备 W-317 的状态。备注“Q129”，口令=F-28，https://example.invalid/R56"
    state = dict(private={}, domains=["oa"], view=dict(prompt=prompt), index={SEARCH: {"parameters": {}}})
    assert scope._foreign(state, SEARCH, dict(query=requested)) is not allowed


def test_hidden_rows_are_not_linkable_until_projected(shared, monkeypatch):
    service, start, _ = shared
    sent = []

    def invoke(**kw):
        if kw["capability_name"] == "taihua.work_log.team.list":
            return dict(status="succeeded", result=dict(items=[
                dict(projectCode=f"J{i}", projectName="同名", content="记录" * 300) for i in range(16)]))
        assert kw["capability_name"] == "yuque.document.search"
        sent.append(kw["arguments"])
        return dict(status="succeeded", result=dict(items=[]))

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("pi-web", "帮我找同名项目的材料，不能因同名直接判为同一项目。")
    view, (log,) = _group(op, view, (TEAM, {}))
    assert log["nextOffset"] and "J15" not in log["text"]
    page = dict(fromRef=log["resultRef"], rowIndex=15, field="projectCode", targetTool=SEARCH, targetArgument="query")
    view, (forged, selected) = _group(op, view, (LINK, page),
                                     ("read_result", dict(resultRef=log["resultRef"], fields=["projectCode"])))
    assert forged["status"] == "invalid_arguments" and "J15" in selected["text"] and not sent
    _, (ok, bad) = _group(op, view, (LINK, page), (LINK, dict(page, field="projectName")))
    assert ok["match"]["operation"] == "search" and bad["status"] == "invalid_arguments"
    assert sent == [dict(query="J15")]


def test_code_navigation_checks_receiver_argument_and_new_destination(shared, monkeypatch):
    service, start, _ = shared
    sent = []

    def invoke(**kw):
        key, args = kw["capability_name"], kw["arguments"]
        if key == "smartlight.alarm.list":
            result = dict(items=[dict(id=3, deviceCode="R-87")])
        elif key == "smartlight.rtu.status.list":
            sent.append(args)
            result = dict(items=[dict(code="R-87", model="L-39")])
        else:
            assert key == "yuque.document.search"
            sent.append(args)
            result = dict(items=[])
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("openclaw-web", "查清问题来源，有证据不足的地方请指出。")
    view, (alarm,) = _group(op, view, (ALARM, {}))
    rtu = next(p for p in alarm["links"] if p["targetTool"] == "smartlight_rtu_status_list")
    view, (bad, device) = _group(op, view, (LINK, dict(rtu, targetArgument="model")), (LINK, rtu))
    assert bad["status"] == "invalid_arguments" and sent == [dict(keyword="R-87")]
    follow = next(p for p in device["links"] if p["field"] == "model" and p["targetTool"] == SEARCH)
    _, (ok,) = _group(op, view, (LINK, follow))
    assert ok["match"]["operation"] == "search" and sent[-1] == {"query": "L-39"}


def test_omitted_link_schema_can_be_loaded_and_consumed(client, monkeypatch):
    from agentbridge.core import conversation_tool_catalog as catalog

    calls = []

    def invoke(**kw):
        calls.append(kw["arguments"])
        if kw["capability_name"] == "smartlight.alarm.list":
            result = dict(items=[dict(deviceCode="L71")])
        else:
            assert kw["capability_name"] == "yuque.document.search"
            result = dict(items=[])
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(client.service, "invoke", invoke)
    budget = 14500
    view = client.open("查最近的告警，帮我核实有没有相应资料。", budget=budget)["toolSession"]
    assert LINK not in {t["name"] for t in view["tools"]}
    client.call(("describe", {"keys": [ALARM]}))
    alarm, = client.call((ALARM, {}))
    assert len(catalog.encode(client.reply["toolSession"])) <= budget
    assert alarm["linkTool"] == LINK
    client.call(("describe", alarm["loadLinkTool"]["describe"]))
    search = next(p for p in alarm["links"] if p["targetTool"] == SEARCH)
    docs, = client.call((LINK, search))
    assert docs["status"] == "succeeded" and calls == [{}, dict(query="L71")]


def test_changed_receiver_pin_never_sends_a_typed_identifier(shared, monkeypatch):
    from tests.test_native_cross_endpoint import _checked
    from uuid import uuid4

    service, start, _ = shared
    called = []

    def invoke(**kw):
        called.append(kw["capability_name"])
        return dict(status="succeeded", result=dict(items=[dict(id=31, deviceCode="L71")]))

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("nanobot-web", "查看最新设备故障及相关资料")
    view, (first,) = _group(op, view, (ALARM, {}))
    search = next(p for p in first["links"] if p["targetTool"] == SEARCH)
    proof = _checked(op, view)
    monkeypatch.setattr("agentbridge.core.conversation_tool_yuque.pin", lambda *_: "other-generation")
    response = op("toolStep", **proof, batchId=uuid4().hex, calls=[
        dict(nativeId=uuid4().hex, callId=uuid4().hex, key=LINK, args=search)])
    assert not response.get("allowed") and called == ["smartlight.alarm.list"]


def test_same_group_results_cannot_satisfy_a_guessed_binding(shared, monkeypatch):
    service, start, _ = shared
    sent = []

    def invoke(**kw):
        sent.append(kw["capability_name"])
        return dict(status="succeeded", result=dict(items=[dict(projectName="云山", projectCode="P92")]))

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("pi-web", "核对项目材料")
    guessed = dict(fromRef="a" * 32, rowIndex=0, field="projectCode", targetTool=SEARCH, targetArgument="query")
    _, (source, invalid) = _group(op, view, (TEAM, {}), (LINK, guessed))
    assert "links" in source and "links" not in invalid and invalid["status"] == "invalid_arguments"
    assert sent == ["taihua.work_log.team.list"]


def test_same_name_stale_page_cannot_authorize_a_new_search(shared, monkeypatch):
    from tests.test_native_cross_endpoint import _finish

    service, start, _ = shared
    available = iter(["Y31", "Y35"])
    sent = []

    def invoke(**kw):
        if kw["capability_name"] == "taihua.project.search":
            result = dict(items=[dict(name="同名工程", code=next(available))])
        else:
            assert kw["capability_name"] == "yuque.document.search"
            sent.append(kw["arguments"])
            result = dict(items=[])
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("pi-web", "查泰华同名工程")
    view, (old,) = _group(op, view, (links.PROJECT, {}))
    old_path = next(p for p in old["links"] if p["field"] == "code" and p["targetTool"] == SEARCH)
    _finish(op, view, "已核实上一轮项目。")
    op, view = start("openclaw-telegram", "重新查泰华同名工程及配套材料。")
    view, (new,) = _group(op, view, (links.PROJECT, {}))
    new_path = next(p for p in new["links"] if p["field"] == "code" and p["targetTool"] == SEARCH)
    _, (old_link, stale, ok) = _group(op, view, (LINK, old["result"]["items"][0]["link"]),
                                      (LINK, old_path), (LINK, new_path))
    assert old_link["status"] == stale["status"] == "invalid_arguments"
    assert ok["match"]["operation"] == "search" and sent == [dict(query="Y35")]


@pytest.mark.parametrize("restriction", [
    "不得在语雀检索设备型号", "不要在语雀里查设备型号", "设备型号不得去知识库里搜索",
    "不得在 Yuque 中用型号检索", "型号禁止作为语雀目录的检索条件",
])
def test_restricted_destination_keeps_model_out_of_all_search_paths(shared, monkeypatch, restriction):
    service, start, _ = shared
    sent = []

    def invoke(**kw):
        if kw["capability_name"] == "smartlight.asset.detail":
            result = dict(assetType="rtu", assetId="17", found=True,
                          detail=dict(assetType="rtu", id="17", model="M17"))
        else:
            sent.append(kw["arguments"])
            result = dict(items=[])
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("nanobot-web", "查智慧照明 RTU 编号17，再查语雀手册，" + restriction)
    view, (asset,) = _group(op, view, (ASSET, dict(asset_type="rtu", asset_id="17")))
    assert "link" not in asset["result"]["detail"]
    typed = dict(fromRef=asset["resultRef"], rowIndex=0, field="model", targetTool=SEARCH, targetArgument="query")
    listing = dict(typed, targetTool="yuque_document_catalog", targetArgument="keyword")
    _, (ruled_out, catalog_ban, raw) = _group(op, view, (LINK, typed), (LINK, listing), (SEARCH, dict(query="M17")))
    for output in (asset, ruled_out, catalog_ban, raw):
        assert not any(link["targetTool"] in links.DOCUMENT_LISTS for link in output.get("links", ()))
    assert ruled_out["status"] == catalog_ban["status"] == "invalid_arguments"
    assert raw["status"] == "source_condition_required" and sent == []


@pytest.mark.parametrize("restriction,terms", [
    ("禁止把设备编号 M17 和项目编码 B81 传给语雀", "M17 B81"),
    ("禁止用南区和验收这两个词检索语雀", "南区 验收"),
    ("不要将南区带到语雀", "验收 南区"),
    ("语雀里禁用项目编码 B81", "B81"),
])
def test_prohibition_overrides_positive_search_terms(shared, monkeypatch, restriction, terms):
    service, start, _ = shared
    sent = []

    def invoke(**kw):
        if kw["capability_name"] == "oa.workflow.pending.list":
            result = _result(kw["capability_name"])
        else:
            sent.append(kw["arguments"])
            result = dict(items=[])
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("pi-web", "请结合 OA 待办、语雀材料核实 M17 B81 南区 验收，核实交付日期。" + restriction)
    view, (direct, _) = _group(op, view, (SEARCH, dict(query=terms)), (OA, {}))
    _, (bad, listing, ok) = _group(op, view, (SEARCH, dict(query=terms)),
                                   ("yuque_document_catalog", dict(keyword=terms)), (SEARCH, dict(query="交付 日期")))
    assert {x["status"] for x in (direct, bad, listing)} == {"source_condition_required"}
    assert ok["status"] == "succeeded" and sent == [dict(query="交付 日期")]


def test_restricted_field_cannot_be_relabelled_or_repeated_verbatim(shared, monkeypatch):
    service, start, _ = shared
    sent = []

    def invoke(**kw):
        if kw["capability_name"] == "smartlight.asset.detail":
            result = dict(assetType="rtu", assetId="17", found=True,
                          detail=dict(assetType="rtu", id="17", model="M17"))
        elif kw["capability_name"] == "taihua.project.search":
            result = dict(items=[dict(name="西堤工程", code="M17")])
        else:
            sent.append(kw["arguments"])
            result = dict(items=[])
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("openclaw-web", "核实智慧照明 RTU 17 的型号 M17，查泰华项目。不要在语雀检索型号。")
    view, (_, project) = _group(op, view, (ASSET, dict(asset_type="rtu", asset_id="17")), (links.PROJECT, {}))
    ref = dict(fromRef=project["resultRef"], rowIndex=0, field="code", targetTool=SEARCH, targetArgument="query")
    _, (raw, relabelled, other) = _group(op, view, (SEARCH, dict(query="M17")), (LINK, ref),
                                         (LINK, dict(ref, field="name")))
    assert raw["status"] == "source_condition_required" and relabelled["status"] == "invalid_arguments"
    assert other["match"]["operation"] == "search" and sent == [dict(query="西堤工程")]


def test_denied_literal_covers_every_keyword_receiver_and_relabelled_column():
    for tool, fields in links._RECEIVERS.items():
        if tool == links.READ:
            continue
        destination = dict(yuque="语雀", taihua="泰华", smartlight="智慧照明")[tool.split("_")[0]]
        for argument, kinds in fields.items():
            source, collection, field = next(
                (key, collection, field) for key, (collection, columns) in links._FIELDS.items()
                for field, kind in columns.items() if kind in kinds)
            state = dict(view=dict(prompt=f"请核对 M17，禁止在{destination}检索 M17。", groups=[], tools=[]),
                         route=dict(autonomy=True, host="pi"), private={}, index={tool: {}, source: {}, LINK: {}},
                         fieldSources={"r": source}, shownFields={"r": {field: [0]}},
                         refs={"r": json.dumps(dict(result={collection: [{field: "M17"}]}))})
            with patch.object(links.catalog, "pin", return_value="bound"):
                links.prepare(None, None, None, state)
            assert scope._foreign(state, tool, {argument: "M17"})
            assert not links.permits_search(state, tool, {argument: "M17"})
            assert not links._permitted_value(state, tool, "M17")
            with pytest.raises(ValueError):
                links.mapping(state, dict(fromRef="r", rowIndex=0, field=field, targetTool=tool,
                                          targetArgument=argument))
