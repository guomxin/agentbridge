"""D01–D09. Same-version database evidence and separately authorized files."""
import base64
from contextlib import closing
import csv
from datetime import datetime, timedelta
from hashlib import sha256
import io
import json
import os
import sqlite3
import time
from uuid import uuid4

import pytest

from agentbridge.core import conversation_database_results as snapshots
from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core import conversation_tool_reports as reports
from agentbridge.core.conversation_tool_reports import DOWNLOAD, EXPORT
from agentbridge.database.independent import DatabaseRejected, IndependentDatabase
from agentbridge.database.reports import Reports
from tests.database_fixtures import configured_source
from tests.support.native_actions import decide
from tests.support.native_tool_scenarios import OWNER, base, mark_rendered
from tests.support.web_items import _workspace, present
from tests.test_native_cross_endpoint import _checked, _finish, _hash, _step, conversation  # noqa: F401
from tests.test_native_database_tools import (
    COMMENT, CONTENT, EXECUTE, FREE, QUERY, SCHEMA, SID, SQL, STATS, SUBJECT, WINDOW, _Logs, lab,  # noqa: F401
)
from tests.test_native_database_windows import BASELINE, COVERAGE, window_source, windows  # noqa: F401
from tests.test_native_delivery import _authorize, _private_receipt, _propose
from tests.test_native_mixed_materials import shared  # noqa: F401
from tests.test_native_read_routes import client  # noqa: F401


@pytest.fixture
def native(client, monkeypatch):
    route = dict(client.rule, database=True, reports=True, freeSql=True, autonomy=True, links=True)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([route]))
    with closing(sqlite3.connect(":memory:")) as conn:
        fixture = _Logs(conn)
        client.sql = fixture
        monkeypatch.setattr("agentbridge.database.sources.connect",
                            lambda _, config: fixture.connect(_, dict(config, source_id=SID)))
        yield client


def _call(client, cap, **args):
    result, = client.call((EXECUTE, dict(capability=cap, source_id=base.SOURCE, arguments=args)))
    return result


def _index(client):
    result, = client.call(("list_results", {}))
    return result["result"]["items"]


@pytest.mark.parametrize("user_sql", [True, False])
def test_reopen_sealed_columns_no_raw_sql_no_refetch(native, user_sql):
    sql = SQL + " LIMIT 1"
    native.open("执行 " + sql if user_sql else "查数据库首个部门工时")
    output = _call(native, FREE, sql=sql)
    assert output["result"]["rows"] == [{"name": "运维", "total": 8}]
    native.finish("运维。")
    mark_rendered(native)
    next_turn = native.open("刚才工时？", turn_limits=dict(noFetch=True, noSend=True))
    assert not any(tool["name"] == EXECUTE for tool in next_turn["toolSession"]["tools"])
    assert sql not in str(next_turn) and sql not in str(native.view())
    item, = _index(native)
    assert item["source"] == EXECUTE and item["historical"]
    assert item["resultRef"] not in (output["result"]["queryRef"], output["resultRef"])
    page, = native.call(("read_result", dict(resultRef=item["resultRef"], fields=["total"])))
    assert json.loads(page["text"]) == dict(rows=[dict(total=8)])
    missing, = native.call(("read_result", dict(resultRef=item["resultRef"], fields=["not_recorded"])))
    assert missing["status"] == "invalid_arguments" and not missing["executed"]
    native.finish("工时 8。")
    assert len(native.sql.queries) == len(native.sql.previews) == 1


@pytest.mark.parametrize("change", ["not_shown", "regrant", "source", "history"])
def test_no_revival_of_unavailable_original(native, change):
    native.open("查数据库工时")
    _call(native, FREE, sql=SQL)
    native.finish("原查询。")
    if change != "not_shown":
        mark_rendered(native)
    runtime = IndependentDatabase(native.service.home)
    if change == "regrant":
        old = runtime.grants.get(OWNER, base.SOURCE)["capabilities"]
        for names in ([], old):
            runtime.grants.set(OWNER, names, source_id=base.SOURCE)
    if change == "source":
        from agentbridge.database.sources import Sources
        with closing(sqlite3.connect(Sources(native.service.home).path)) as db, db:
            db.execute("UPDATE sources SET record=json_set(record, '$.revision', 2)")
    native.open("核对工时", turn_limits={"noHistory" if change == "history" else "noFetch": True})
    assert not _index(native)
    assert len(native.sql.queries) == 1


def test_partial_snapshot_never_loses_coverage_or_includes_private_receipts():
    raw = dict(rows=[dict(content="长" * 68000, source_url="internal", comment_scope="internal",
                           additional="SELECT * FROM example.private")] * 2,
               queryRef="internal", reportRef="internal", has_more=False, total_matching=2)
    saved = snapshots.project(dict(result=raw))
    data = saved["result"]
    assert data["retrievedRows"] == 2 and data["snapshotTruncated"] and data["snapshotRows"] == len(data["rows"]) == 1
    assert data["total_matching"] == 2 and "internal" not in str(saved) and "SELECT" not in str(saved)
    assert len(catalog.encode(saved)) <= 256 * 1024


def test_alternate_sources_and_reopen_both_without_mixing_versions(native):
    other = "other"
    configured_source(native.service.home, other, name="同名镜像")
    runtime = IndependentDatabase(native.service.home)
    runtime.grants.set(OWNER, [FREE], source_id=other)
    native.open("比较两个库的工时")
    for sid, limit in [(base.SOURCE, 1), (other, 2), (base.SOURCE, 3)]:
        args = dict(capability=FREE, source_id=sid, arguments=dict(sql=SQL + f" LIMIT {limit}"))
        value, = native.call((EXECUTE, args))
        assert value["result"]["source_id"] == sid
    native.finish("已查询两库。")
    mark_rendered(native)
    native.open("核对两个库的结果", turn_limits={"noFetch": True})
    items = _index(native)
    assert sorted(item["source_id"] for item in items) == sorted([base.SOURCE, other, base.SOURCE])
    assert len({(item["resultRef"], item["version"]) for item in items}) == 3
    for item in items:
        page, = native.call(("read_result", dict(resultRef=item["resultRef"], fields=["source_id", "total"])))
        data = json.loads(page["text"])
        assert data["source_id"] == item["source_id"] and len(data["rows"]) == item["retrievedRows"]
    assert len(native.sql.queries) == len(native.sql.previews) == 3


def test_material_catalog_does_not_block_an_independent_database_result(shared, monkeypatch):
    from tests.support.shared_media_samples import attachment, pdf
    service, start = shared
    rules = json.loads(os.environ[catalog.ROUTES])
    monkeypatch.setenv(catalog.ROUTES, json.dumps(
        [dict(r, database=True, freeSql=True, links=True) for r in rules]))
    configured_source(service.home, SID, name="合成日志库")
    IndependentDatabase(service.home).grants.set(OWNER, [FREE], source_id=SID)
    op, view = start("pi-web", "上传共享附件", attachment=attachment(pdf("private-marker")))
    _finish(op, view, "收到文件。")
    _ack_web(service)
    with closing(sqlite3.connect(":memory:")) as conn:
        fixture = _Logs(conn)
        monkeypatch.setattr("agentbridge.database.sources.connect", fixture.connect)
        op, view = start("pi-web", "只查合成日志库的工时")
        assert "本会话附件目录" in view["toolSession"]["system"]
        view, _ = _step(op, view, EXECUTE, dict(capability=FREE, source_id=SID, arguments=dict(sql=SQL)))
        _finish(op, view, "已查工时。")
        _ack_web(service)
        op, view = start("pi-web", "核对同版工时", turn_limits={"noFetch": True})
        view, data = _step(op, view, "list_results", {})
        item, = data["items"]
        assert item["source_id"] == SID and item["historical"]
        view, page = _local_page(op, view, item["resultRef"], ["total"])
        assert page["rows"][0] == {"total": 8} and len(fixture.queries) == 1
        assert "private-marker" not in str(view)


@pytest.mark.parametrize("flag", ["confirmedItem", "mediaLookup", "released", "materialReads"])
def test_material_permissions_never_create_an_independent_result(flag):
    state = dict(private={} if flag == "confirmedItem" else {flag: True}, confirmedItem=flag == "confirmedItem")
    args = dict(capability=FREE, source_id=SID)
    assert not snapshots.dependencies(None, {}, state, None, args, dict(args, rows=[]))


def test_last_schema_column_survives_on_its_own_page_without_a_query_ref(native, monkeypatch):
    with window_source(native, monkeypatch) as fixture:
        native.open("核对宽表第 205 列")
        last = _call(native, SCHEMA, offset=200)["result"]
        assert last["returned_columns"] == 5 and last["total_columns"] == 205 and "queryRef" not in last
        native.finish("末页还有五列。")
        mark_rendered(native)
        native.open("末列叫什么？", turn_limits={"noFetch": True})
        item, = _index(native)
        assert item["offset"] == 200 and item["total_columns"] == 205 and item["retrievedRows"] == 5
        page, = native.call(("read_result", dict(resultRef=item["resultRef"], fields=["column_name"])))
        assert json.loads(page["text"])["rows"][-1] == {"column_name": "extra182"}
        assert fixture.connect.call_count == 1


def test_empty_result_is_a_header_only_file(lab):
    lab.grant(FREE, EXPORT)
    lab.state["route"]["reports"] = True
    result = lab.run(FREE, dict(sql=SQL + " LIMIT 0"))["result"]
    assert result["rows"] == []
    lab.state["confirmed"] = True
    report = lab.run(EXPORT, dict(queryRef=result["queryRef"]))["result"]
    assert report["row_count"] == report["original_row_count"] == 0 and report["comparison"] == "unchanged"
    private = lab.state["private"]["resume"]["database"]["reports"][report["reportRef"]]
    encoded = lab.db.execute(SUBJECT, DOWNLOAD, {"report_id":private["report_id"]}, SID)
    raw = base64.b64decode(encoded["file"]["content_base64"]).decode("utf-8-sig")
    assert list(csv.reader(io.StringIO(raw))) == [["name", "total"]]


@pytest.mark.parametrize("cap", [QUERY, CONTENT, COMMENT])
def test_only_authenticated_workspace_has_current_original_locations(native, cap):
    native.open("查日志证据")
    result = _call(native, cap, **WINDOW)["result"]
    assert result["rows"] and not any(r.get("source_url") for r in result["rows"])
    native.finish("已取原文证据。")
    mark_rendered(native)
    messages = _workspace(native.service, OWNER)["messages"]
    assert len(messages) == 2 and "databaseOriginals" not in messages[0]
    locations = messages[-1]["databaseOriginals"]
    assert len(locations) == len(result["rows"])
    for item, row in zip(locations, result["rows"], strict=True):
        assert item["source"] == base.SOURCE and item["sourceRevision"] == result["source_revision"]
        assert item["log"] == str(row.get("work_log_id", row["id"]))
        assert item["revision"] == row.get("log_revision_hash", row["source_revision_hash"])
        if cap == COMMENT:
            assert item["comment"] == str(row["id"]) and item["commentRevision"] == row["source_revision_hash"]
    assert "/database/logs/" not in str(messages)
    IndependentDatabase(native.service.home).grants.set(OWNER, [], source_id=base.SOURCE)
    assert "databaseOriginals" not in str(_workspace(native.service, OWNER)["messages"])


def test_comment_anchor_looks_up_real_offset_in_same_log(windows):
    last = windows.db.read_original(SUBJECT, SID, "1", comment_anchor="201", source_revision=1)
    assert last["comment_offset"] == 200 and last["comments"][0]["id"] == "201"
    assert last["comments"][0]["revision"] == sha256("评论201".encode()).hexdigest()
    other = windows.db.read_original(SUBJECT, SID, "1", comment_anchor=202)
    assert other["comment_offset"] == 0 and not any(c["id"] == "202" for c in other["comments"])
    assert last["source_revision"] == 1
    with pytest.raises(DatabaseRejected, match="DATABASE_AUTHORIZATION_CHANGED"):
        windows.db.read_original(SUBJECT, SID, "1", comment_anchor=201, source_revision=2)
    for only in [QUERY, COMMENT]:
        windows.grant(only)
        with pytest.raises(DatabaseRejected, match="DATABASE_CAPABILITY_DENIED"):
            windows.db.read_original(SUBJECT, SID, "1", comment_anchor=201)
    assert windows.connect.call_count == 2


@pytest.mark.parametrize("extra, total", [({}, 2), (BASELINE, 3)])
def test_group_and_comparison_denominator_precedes_top_one(windows, extra, total):
    result = windows.run(STATS, dict(WINDOW, **extra, group_by="department", top_n=1))["result"]
    assert result["total_groups"] == total and len(result["rows"]) == 1


def test_ranked_and_full_reports_have_different_scopes_and_lifetimes(windows):
    windows.grant(STATS, EXPORT)
    windows.state["route"]["reports"] = True
    result = windows.run(STATS, dict(COVERAGE, top_n=1, sort_by="registered_hours"))["result"]
    params = dict(queryRef=result["queryRef"], scope="all_matching")
    summary = reports.summary(windows.state, dict(capability=EXPORT, arguments=params))
    assert summary["total_people"] == 202 and summary["原已取行数"] == 1 and "去掉 top_n" in summary["导出范围"]
    assert windows.run(EXPORT, params)["code"] == "DATABASE_REPORT_INTENT_REQUIRED"
    assert windows.connect.call_count == 1
    windows.state["confirmed"] = True
    first = windows.run(EXPORT, dict(queryRef=params["queryRef"]))["result"]
    assert first["row_count"] == 1
    assert windows.run(EXPORT, dict(params, mode="reuse"))["code"] == "DATABASE_REPORT_NOT_FOUND"
    report = windows.run(EXPORT, params)["result"]
    assert report["scope"] == "all_matching" and report["comparison"] == "partial"
    assert report["original_row_count"] == report["original_top_n"] == 1
    assert report["row_count"] == report["original_matching"] == 202 and report["matching_count_delta"] == 0
    sealed = windows.state["private"]["resume"]["database"]
    file = sealed["reports"][report["reportRef"]]
    assert file["expires"] > sealed["queries"][params["queryRef"]]["expires"]
    encoded = windows.db.execute(SUBJECT, DOWNLOAD, {"report_id":file["report_id"]}, SID)
    rows = list(csv.DictReader(io.StringIO(base64.b64decode(encoded["file"]["content_base64"]).decode("utf-8-sig"))))
    assert len(rows) == 202 and rows[0]["group_id"] == "17"
    assert len({r["group_id"] for r in rows}) == 202
    windows.state["limits"] = dict(noFetch=True)
    assert windows.run(EXPORT, params)["result"] == report
    assert windows.connect.call_count == 3


@pytest.mark.parametrize("defect", ["columns", "cell"])
def test_changed_column_order_or_missing_cell_never_produces_incomplete_csv(native, monkeypatch, defect):
    native.open("查数据库工时")
    ref = _call(native, FREE, sql=SQL)["result"]["queryRef"]
    assert _call(native, EXPORT, queryRef=ref)["status"] == "confirmation_required"
    execute = IndependentDatabase._execute

    def incomplete(self, *args, **kwargs):
        raw = execute(self, *args, **kwargs)
        if kwargs.get("export"):
            if defect == "columns":
                raw["columns"].reverse()
            else:
                raw["rows"][0].pop("total")
        return raw

    monkeypatch.setattr(IndependentDatabase, "_execute", incomplete)
    result = decide(native)
    assert result["state"] != "completed"
    assert Reports(IndependentDatabase(native.service.home)).stats()["active_ready"] == 0


def _ack_web(service):
    page = _workspace(service, OWNER)
    context = page["context"]
    render = dict(page=uuid4().hex, sequence=1, visible=[pair[0] for pair in context["seen"]],
                  items=context.get("items", []))
    _workspace(service, OWNER, dict(action="present", expectedRevision=page["revision"], context=context, render=render))


def _local_page(op, view, ref, fields):
    call = dict(key="read_result", args=dict(resultRef=ref, fields=fields), callId=uuid4().hex, nativeId=uuid4().hex)
    view = op("toolStep", **_checked(op, view), batchId=uuid4().hex, calls=[call])
    result, = view["toolSession"]["groups"][-1]["results"]
    return view, json.loads(json.loads(result["content"])["text"])


def _rank_to_file(service, start, fixture):
    stamps = {}
    first = time.perf_counter()
    op, view = start("openclaw-web", "看合成库研发部门登记工时第一名")
    view, top = _step(op, view, EXECUTE, dict(source_id=SID, capability=STATS,
        arguments=dict(COVERAGE, top_n=1, sort_by="registered_hours")))
    assert top["rows"][0]["group_id"] == 17 and top["total_people"] == 202
    _finish(op, view, "登记工时第一名为人员17。")
    _ack_web(service)
    stamps["first_row"] = time.perf_counter() - first
    assert fixture.connect.call_count == 1

    op, view = start("pi-web", "核对上次的总人数和末列", turn_limits={"noFetch": True})
    results = json.JSONDecoder().raw_decode(view["toolSession"]["system"].split("或 analyze_results。")[-1])[0]
    ref = next(r["resultRef"] for r in results if r["source"] == EXECUTE)
    view, page = _local_page(op, view, ref, ["total_people", "last_log_date"])
    assert page["total_people"] == 202 and page["rows"] == [dict(last_log_date="2026-08-31", total_people=202)]
    _finish(op, view, "该部门共 202 人，下次可单独导出。")
    _ack_web(service)
    assert fixture.connect.call_count == 1

    op, view = start("pi-web", "保留筛选范围，去掉排名限制，导出全部匹配行")
    assert top["queryRef"] in view["toolSession"]["system"]
    view = _propose(op, view, EXECUTE, dict(source_id=SID, capability=EXPORT,
                    arguments=dict(queryRef=top["queryRef"], scope="all_matching")))
    assert fixture.connect.call_count == 1
    at = time.perf_counter()
    generated, = _authorize(service, op, view, "请核对全部匹配组。")
    assert generated["row_count"] == 202 and generated["scope"] == "all_matching"
    stamps["to_file"] = time.perf_counter() - at
    present(service, OWNER)
    assert fixture.connect.call_count == 2

    op, view = start("nanobot-telegram", "领取生成的同一版 CSV", turn_limits={"noFetch": True})
    assert generated["reportRef"] in view["toolSession"]["system"]
    view = _propose(op, view, EXECUTE, dict(source_id=SID, capability=DOWNLOAD,
                    arguments=dict(reportRef=generated["reportRef"])))
    message = "请核对领取请求。"
    pending, = _authorize(service, op, view, message)
    assert pending["delivery"] == "pending"
    at = time.perf_counter()
    _private_receipt(op, message, 200)
    proof = {"answerHash": _hash(message)}
    file = op("fileClaim", **proof)["file"]
    data = base64.b64decode(file["contentBase64"], validate=True)
    assert sha256(data).hexdigest() == file["sha256"]
    rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
    assert sorted(int(r["group_id"]) for r in rows) == list(range(1, 203))
    assert rows[0]["group_id"] == "17"
    assert op("fileAck", **proof, fileId=file["id"], messageId=201, sha256=file["sha256"])["allowed"]
    stamps["delivery"] = time.perf_counter() - at
    assert fixture.connect.call_count == 2
    assert Reports(IndependentDatabase(service.home)).stats()["active_ready"] == 1
    return stamps


def test_top_one_recheck_on_other_host_then_all_rows_delivered_once(conversation, monkeypatch):
    from types import SimpleNamespace

    service, start, _ = conversation
    rules = json.loads(os.environ[catalog.ROUTES])
    monkeypatch.setenv(catalog.ROUTES, json.dumps(
        [dict(r, database=True, reports=True, autonomy=True, links=True) for r in rules]))
    configured_source(service.home, SID, name="合成日志库")
    IndependentDatabase(service.home).grants.set(OWNER, [STATS, EXPORT], source_id=SID)
    with closing(sqlite3.connect(":memory:")) as conn:
        with window_source(SimpleNamespace(sql=_Logs(conn)), monkeypatch) as fixture:
            _rank_to_file(service, start, fixture)


def test_local_recheck_carries_only_the_reviewed_query_reference(conversation, monkeypatch):
    service, start, _ = conversation
    rules = json.loads(os.environ[catalog.ROUTES])
    monkeypatch.setenv(catalog.ROUTES, json.dumps(
        [dict(r, database=True, freeSql=True, reports=True, autonomy=True, links=True) for r in rules]))
    configured_source(service.home, SID, name="合成日志库")
    IndependentDatabase(service.home).grants.set(OWNER, [FREE, EXPORT], source_id=SID)
    with closing(sqlite3.connect(":memory:")) as conn:
        fixture = _Logs(conn)
        monkeypatch.setattr("agentbridge.database.sources.connect", fixture.connect)
        op, view = start("openclaw-web", "查前一和前二")
        refs = []
        for n in [1, 2]:
            view, output = _step(op, view, EXECUTE, dict(source_id=SID, capability=FREE,
                                 arguments=dict(sql=SQL + f" LIMIT {n}")))
            refs.append(output["queryRef"])
        _finish(op, view, "两个范围的工时已取。")
        _ack_web(service)
        op, view = start("pi-web", "只核对第一份", turn_limits={"noFetch": True})
        view, data = _step(op, view, "list_results", {})
        ref, = [item["resultRef"] for item in data["items"] if item["retrievedRows"] == 1]
        view, page = _local_page(op, view, ref, ["total"])
        assert page["rows"] == [{"total": 8}]
        _finish(op, view, "已核对首份。")
        _ack_web(service)
        op, view = start("pi-web", "生成核对过的那份")
        system = view["toolSession"]["system"]
        assert refs[0] in system and refs[1] not in system
        assert len(fixture.queries) == 2 and SQL not in system


def test_completed_csv_retained_past_query_ttl_without_refetch(native, monkeypatch):
    native.open("按原查询获取工时")
    ref = _call(native, FREE, sql=SQL)["result"]["queryRef"]
    assert _call(native, EXPORT, queryRef=ref)["status"] == "confirmation_required"
    report = decide(native)["result"]["result"]
    present(native.service, OWNER)
    assert len(native.sql.queries) == 2
    real = time.time
    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(seconds=970)
    monkeypatch.setattr("agentbridge.database.reports.datetime", Later)
    monkeypatch.setattr(time, "time", lambda: real() + 970)
    opened = native.open("只领取同一个文件", turn_limits={"noFetch": True})
    assert ref not in opened["toolSession"]["system"]
    assert report["reportRef"] in opened["toolSession"]["system"]
    assert _call(native, DOWNLOAD, reportRef=report["reportRef"])["status"] == "confirmation_required"
    assert decide(native)["result"]["result"]["delivery"] == "pending"
    assert len(native.sql.queries) == 2
