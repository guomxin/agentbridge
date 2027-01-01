"""Cross-domain and six-endpoint read acceptance with real central turns, synthetic downstreams."""
from contextlib import closing, nullcontext
from datetime import datetime
import json
import os
import sqlite3
from unittest.mock import Mock

import pytest

from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.database.independent import IndependentDatabase
from agentbridge.database.sources import Sources
from tests.database_fixtures import configured_source
from tests.support.native_tool_scenarios import OWNER, QUESTIONS, base, workspace
from tests.test_native_cross_endpoint import ENDS, _finish, _step, conversation  # noqa: F401
from tests.test_native_database_exploration import _ReadOnlyFixture, CATALOG, EXECUTE, FREE, SCHEMA
from tests.test_native_database_tools import SQL
from tests.test_native_tool_protocol import Host, ROUTE

PROMPT = dict(QUESTIONS)
SID = "synthetic_logs"
ALL = dict.fromkeys(("database", "freeSql", "oa", "yuque", "taihua", "smartlight", "operations"), True)
PROJECT = "taihua_project_search"
PROGRESS = "oa_observation_progress"


@pytest.fixture
def client(tmp_path, monkeypatch):
    real_execute = IndependentDatabase._execute
    with workspace(tmp_path) as lab, monkeypatch.context() as local:
        local.setattr(IndependentDatabase, "_execute", real_execute)
        client = Host(lab, monkeypatch)
        monkeypatch.setenv(catalog.ROUTES, json.dumps([{**client.rule, **ALL}]))
        yield client


def _names(reply):
    return {t["name"] for t in reply["toolSession"]["tools"]}


@pytest.mark.parametrize("case,expected", [
    ("B01", "oa_workflow_history_query"), ("B02", "oa_addressbook_person_search"),
    ("B03", "oa_certificate_search"), ("B04", "oa_meeting_room_availability_list"),
    ("B07", "smartlight_alarm_analysis"), ("B09", "taihua_work_log_team_list"), ("B10", PROJECT),
    ("B11", EXECUTE), ("B12", EXECUTE), ("B16", EXECUTE), ("B18", PROGRESS),
])
def test_combined_registry_routes_ordinary_reads(client, case, expected):
    opened = client.open(PROMPT[case])
    names = _names(opened)
    assert expected in names
    assert all(not any(w in key for w in ("prepare", "export", "commit", "download")) for key in names)
    assert len(catalog.encode(opened["toolSession"])) <= 88000


@pytest.mark.parametrize("prompt,domain,expected", [
    ("查昨天的泰华工作日志和工时", "taihua", "taihua_work_log_my_list"),
    ("查上月泰华团队日志，按工时排序", "taihua", "taihua_work_log_team_list"),
    ("查本周照明巡检日志", "smartlight", "smartlight_inspection_log_list"),
    ("查本周的巡检日志", "smartlight", "smartlight_inspection_log_list"),
    ("按部门统计上月填报工时", "database", EXECUTE),
])
def test_ordinary_reads_keep_the_requested_system(client, prompt, domain, expected):
    assert catalog.topic(prompt) == domain
    assert expected in _names(client.open(prompt))
    assert catalog.topic("用数据库工时核对泰华日志") is None


def test_relative_dates_use_acceptance_clock_across_month_boundary(client):
    accepted = datetime.fromisoformat("2026-02-28T16:05:00+00:00")
    client.key, client.reply = base._enqueue_and_open(
        client.service, OWNER, client.cid, client.eid, client.endpoint, client.host, client.token,
        PROMPT["B09"], tool_route=ROUTE, created_ts=accepted.timestamp())
    client.attempt = 0
    system = client.reply["toolSession"]["system"]
    assert "2026-03-01T00:05:00+08:00" in system
    client.call(("discover", {"domain": "taihua"}))
    assert client.reply["toolSession"]["system"] == system


def test_s02_worklog_preview_keeps_private_task_and_creates_no_card(client, monkeypatch):
    service = client.service
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref=OWNER)
    service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
    service.session_states.save(session["session_id"], {"cookies": []})
    worker = Mock(spec=["restore_session_state", "capture_session_state"],
                  capture_session_state=lambda: {"cookies": []})
    monkeypatch.setitem(service._worker_factories_by_system, "oa", lambda *_: nullcontext(worker))
    for attempt in range(2):
        reply = client.open("根据 2026-08-30 的 OA 已办和已发预览工作日志草稿。")
        assert "toolSession" not in reply and "proposals" not in reply
        text = reply["directReply"]
        assert ("从 2 条 OA 记录中选入 2 条" if attempt == 0 else "未重新读取") in text
        assert client.op("finish", turnId=reply["turnId"], snapshotId=reply["snapshotId"], answer=text)["allowed"]
    assert client.rows("SELECT effect_outcome FROM task_plans") == [dict(effect_outcome="preview_ready")]
    assert not client.rows("SELECT 1 FROM write_authorizations")
    assert not client.rows("SELECT 1 FROM field_submissions")
    assert not client.rows("SELECT 1 FROM operations WHERE capability_name LIKE 'taihua.%'")


def test_same_group_and_previous_domain_do_not_supply_outbound_inputs(client, monkeypatch):
    args = {"keyword": "南区"}
    calls = []

    def invoke(**kwargs):
        calls.append(kwargs)
        return dict(status="succeeded", result=dict(items=[dict(id="2", name="南区项目")]))
    monkeypatch.setattr(client.service, "invoke", invoke)
    client.open(PROMPT["B10"])
    client.check()
    assert not client.op("toolStep", **client.batch((PROJECT, args), (CATALOG, {})))["allowed"]
    assert not calls
    client.reply = client.op("toolStep", **client.batch((PROJECT, args)))
    assert PROJECT in _names(client.reply) and CATALOG not in _names(client.reply)
    assert len(calls) == 1
    assert client.call(("discover", {"domain": "database"})) == [{"items": []}]
    client.finish("只有南区项目。")
    follow = client.open("继续查看刚才的项目")
    assert "南区项目" in str(follow["toolSession"]["history"]) and EXECUTE not in _names(follow)
    client.finish("此前有一个项目。")
    new = client.open(PROMPT["B12"])
    assert EXECUTE in _names(new) and "南区项目" not in str(new)


@pytest.mark.parametrize("question,key", [
    ("最近三天的能耗记录", "smartlight_energy_record_list"),
    ("昨天的巡检任务执行进度", "smartlight_inspection_task_list"),
    ("矿区的维修记录", "smartlight_maintenance_record_list"),
    ("查询我的营业执照", "oa_certificate_search"),
    ("查我近一周的 OA 操作记录", "agentbridge_operation_list"),
    ("查看我在泰华的操作历史", "agentbridge_operation_list"),
    ("查询我在语雀的操作状态", "agentbridge_operation_get"),
    ("查智慧照明系统的操作记录", "agentbridge_operation_list"),
])
def test_change_system_after_project_search(client, monkeypatch, question, key):
    monkeypatch.setattr(client.service, "invoke", lambda **kw: dict(
        status="succeeded", result=dict(items=[dict(id="12", name="南区乙项目")])))
    client.open(PROMPT["B10"])
    result, = client.call((PROJECT, {"keyword": "南区"}))
    client.finish(result["result"]["items"][0]["name"])
    opened = client.open(question)
    assert key in _names(opened)
    assert "南区乙项目" not in str(opened)


def test_separate_operation_and_business_requests_remain_ambiguous():
    assert catalog.topic("查我的操作记录和 OA 待办") is None
    assert catalog.topic("查泰华项目并核对 OA 操作历史") is None


def test_login_and_progress_authorized_before_sending(client, monkeypatch):
    client.open(PROMPT["B18"])
    result, = client.call((PROGRESS, {}))
    if "resultRef" in result:
        assert result["nextOffset"] and "items" in result["availableFields"]
    else:
        assert result["status"] == "succeeded"
    client.finish("这是观察进度。")
    client.open("检查泰华登录状态")
    monkeypatch.setattr(client.service, "session_status", lambda **kw: {"status": "expired"})
    client.check()
    direct = client.op("toolStep", **client.batch(("taihua_session_status", {})))
    assert direct["mode"] == "direct" and "登录泰华" in direct["directReply"] and "语雀" not in str(direct)


def _setup_sql(service, monkeypatch):
    configured_source(service.home, SID, name="合成日志库")
    db = IndependentDatabase(service.home)
    db.grants.set(OWNER, [SCHEMA, FREE], source_id=SID)
    rules = json.loads(os.getenv(catalog.ROUTES))
    monkeypatch.setenv(catalog.ROUTES, json.dumps([{**r, **ALL} for r in rules]))
    return db


def _sql(sql=SQL, **args):
    return dict(source_id=SID, capability=FREE, arguments=dict(sql=sql, **args))


@pytest.mark.parametrize("endpoint", ENDS)
def test_six_endpoints_switch_domains_without_reusing_private_inputs(conversation, endpoint, monkeypatch):
    service, start, visible = conversation
    _setup_sql(service, monkeypatch)
    calls = []
    responses = {
        "oa.addressbook.person.search": dict(items=[dict(name="王甲", person_ref="private-marker")]),
        "oa.addressbook.person.get": dict(item=dict(name="王甲", person_ref="private-marker", department="北区")),
        "smartlight.alarm.analysis": dict(analyzedCount=1, truncated=False,
            recentRecords=[dict(id="A31", workArea="东区", private="private-marker")]),
        "taihua.project.search": dict(items=[dict(id="P12", name="南区乙项目", private="private-marker")]),
    }

    def invoke(**kwargs):
        assert kwargs["user_subject"] == OWNER and kwargs["origin_endpoint_id"] == endpoint
        assert kwargs["host_type"] == endpoint.split("-")[0]
        name = kwargs["capability_name"]
        calls.append(name)
        if name == "oa.addressbook.person.get":
            assert kwargs["arguments"] == {"person_ref": "private-marker"}
        return dict(status="succeeded", result=responses[name])

    monkeypatch.setattr(service, "invoke", invoke)
    op, reply = start(endpoint, PROMPT["B02"])
    reply, result = _step(op, reply, "oa_addressbook_person_search", {"query": "王"})
    ref = result["items"][0]["personRef"]
    reply, detail = _step(op, reply, "oa_addressbook_person_get", {"personRef": ref})
    assert detail["item"]["department"] == "北区"
    _finish(op, reply, "王甲在北区。")

    op, reply = start(endpoint, PROMPT["B07"])
    assert not reply["toolSession"]["history"] and ref not in str(reply)
    reply, alarms = _step(op, reply, "smartlight_alarm_analysis", {"last_days": 3})
    assert alarms["workAreaCoverage"]["complete"] and alarms["recentRecords"][0]["workArea"] == "东区"
    _finish(op, reply, "东区一条告警。")

    op, reply = start(endpoint, PROMPT["B10"])
    assert not reply["toolSession"]["history"]
    reply, projects = _step(op, reply, PROJECT, {"keyword": "南区"})
    assert projects["items"][0]["name"] == "南区乙项目"
    _finish(op, reply, "南区乙项目。")

    op, reply = start(endpoint, "查看本人的操作历史")
    assert not reply["toolSession"]["history"]
    reply, page = _step(op, reply, "agentbridge_operation_list", {"limit": 1})
    assert page["items"] == []  # The simulated downstream created no operations.
    _finish(op, reply, "未查到操作。")
    assert calls == list(responses)
    assert visible()[1::2] == ["王甲在北区。", "东区一条告警。", "南区乙项目。", "未查到操作。"]


@pytest.mark.parametrize("change", ["swap", "regrant", "source"])
def test_database_authority_frozen_before_first_call(client, monkeypatch, change):
    """A new source can expose exactly the same tool names and schemas."""
    home = client.service.home
    grants = IndependentDatabase(home).grants
    grants.set(OWNER, [SCHEMA], source_id=SID)
    configured_source(home, "other_logs")
    before = client.open("查询数据库结构")
    client.check()
    original = client.batch((EXECUTE, dict(capability=SCHEMA, arguments={})))
    if change == "source":
        with closing(sqlite3.connect(Sources(home).path)) as db, db:
            db.execute("UPDATE sources SET record=json_set(record,'$.revision',2)")
    else:
        grants.set(OWNER, [], source_id=SID)
        grants.set(OWNER, [SCHEMA], source_id="other_logs" if change == "swap" else SID)
    connect = Mock(side_effect=AssertionError("unexpected database connection"))
    monkeypatch.setattr("agentbridge.database.sources.connect", connect)
    assert client.op("toolStep", **original)["mode"] == "stop"
    connect.assert_not_called()
    assert not client.rows("SELECT * FROM conversation_tool_calls")
    after = client.open("查询数据库结构")
    assert _names(after) == _names(before)
    assert after["toolSession"]["catalogRevision"] != before["toolSession"]["catalogRevision"]
    directory, = client.call((CATALOG, {}))
    source, = directory["result"]["sources"]
    assert source["source_id"] == ("other_logs" if change == "swap" else SID)


@pytest.mark.parametrize("change", ["cancel", "disable", "expire"])
def test_turn_stopped_between_automatic_preview_and_read(client, monkeypatch, change):
    client.open(PROMPT["B12"])
    client.check()
    batch = client.batch((EXECUTE, _sql()))
    execute = IndependentDatabase.execute

    def interrupt(db, *args, **kwargs):
        result = execute(db, *args, **kwargs)
        if result.get("dry_run"):
            if change == "cancel":
                assert client.op("toolCancel", **client.proof())["allowed"]
            elif change == "disable":
                monkeypatch.delenv(catalog.ROUTES)
            else:
                with client.store._connect() as connection:
                    connection.execute("UPDATE conversation_turns SET deadline=0 WHERE id=?", (batch["turnId"],))
        return result

    with closing(sqlite3.connect(":memory:")) as connection:
        fixture = _ReadOnlyFixture(connection)
        monkeypatch.setattr("agentbridge.database.sources.connect", fixture.connect)
        monkeypatch.setattr(IndependentDatabase, "execute", interrupt)
        assert client.op("toolStep", **batch)["mode"] == "stop"
        assert client.op("toolStep", **batch)["mode"] == "stop"
        assert len(fixture.previews) == 1 and not fixture.queries
        assert client.rows("SELECT phase,sealed FROM conversation_tool_runs") == [dict(phase="stopped", sealed=None)]


@pytest.mark.parametrize("endpoint", ENDS)
def test_six_endpoints_sql_and_cross_endpoint_authorization(conversation, endpoint, monkeypatch):
    service, start, visible = conversation
    db = _setup_sql(service, monkeypatch)
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.row_factory = lambda cursor, row: {c[0]: v for c, v in zip(cursor.description, row, strict=True)}
        fixture = _ReadOnlyFixture(connection)
        monkeypatch.setattr("agentbridge.database.sources.connect", fixture.connect)
        op, reply = start(endpoint, PROMPT["B12"])
        reply, sources = _step(op, reply, CATALOG, {})
        assert {s["source_id"] for s in sources["sources"]} == {SID}
        reply, schema = _step(op, reply, EXECUTE, dict(source_id=SID, capability=SCHEMA, arguments={}))
        assert any(c["column_name"] == "hours" for c in schema["rows"])
        reply, preview = _step(op, reply, EXECUTE, _sql(dry_run=True))
        assert preview["dry_run"] and not fixture.queries
        reply, result = _step(op, reply, EXECUTE, _sql())
        assert len(fixture.previews) == 1 and fixture.queries == fixture.previews
        assert {r["name"]: float(r["total"]) for r in result["rows"]} == {"研发": 6.5, "运维": 8}
        answer = "研发 6.5 小时，运维 8 小时。"
        _finish(op, reply, answer)
        assert visible() == [PROMPT["B12"], answer]
        target = ENDS[(ENDS.index(endpoint) + 1) % len(ENDS)]
        op, reply = start(target, "合计多少？")
        assert answer in str(reply["toolSession"]["history"]) and SQL not in str(reply)
        _finish(op, reply, "共 14.5 小时。")
        rules = json.loads(os.environ[catalog.ROUTES])
        monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(r, freeSql=False) for r in rules]))
        op, reply = start(target, "请查数据库")
        assert reply["toolSession"]["history"] == [] and EXECUTE in _names(reply)
        _finish(op, reply, "可以查结构。")
        db.grants.set(OWNER, [SCHEMA], source_id=SID)
        assert answer not in visible() and "共 14.5 小时。" not in visible()


def test_given_sql_can_be_revised_and_remains_ephemeral(client, monkeypatch):
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.row_factory = lambda cursor, row: {c[0]: v for c, v in zip(cursor.description, row, strict=True)}
        fixture = _ReadOnlyFixture(connection)
        monkeypatch.setattr("agentbridge.database.sources.connect", lambda _, config: fixture.connect(_, dict(config, source_id=SID)))
        opened = client.open("只预检以下 SQL\n```sql\n" + SQL + ";\n```")
        assert EXECUTE in _names(opened) and PROJECT not in _names(opened)
        source = base.SOURCE
        changed, = client.call((EXECUTE, dict(_sql(SQL + " LIMIT 1", dry_run=True), source_id=source)))
        assert changed["result"]["dry_run"] and len(fixture.previews) == 1
        preview, = client.call((EXECUTE, dict(_sql(dry_run=True), source_id=source)))
        assert preview["result"]["dry_run"] and len(fixture.previews) == 2 and not fixture.queries
        assert fixture.previews[0] != fixture.previews[1]
        client.check()
        assert not client.op("finish", **client.proof(), answer="执行的语句为 " + SQL)["allowed"]
        assert client.op("finish", **client.proof(), answer="预检通过，未读取数据。")["allowed"]
        assert SQL not in str(client.view()) and SQL not in str(client.open("继续"))
        assert client.rows("SELECT COUNT(*) n FROM conversation_tool_runs WHERE phase='answered' AND sealed IS NOT NULL")[0]["n"] == 0


def test_discovery_accepts_multiple_filter_terms_without_crossing_domains(client):
    client.open(PROMPT["B03"], budget=5200)
    result, = client.call(("discover", {"domain": "oa", "keywords": "营业执照 证照 扫描件 下载 yuque"}))
    assert "oa_certificate_search" in {tool["name"] for tool in result["items"]}
    assert all(tool["domain"] == "oa" for tool in result["items"])


def test_combined_registry_requires_discovery_in_small_windows(client):
    opened = client.open(PROMPT["B12"], budget=5200)
    assert _names(opened) == catalog.NAVIGATION
    result, = client.call(("discover", {"domain": "database"}))
    assert {t["name"] for t in result["items"]} == {CATALOG, EXECUTE}
    client.call(("describe", {"keys": [EXECUTE]}))
    assert _names(client.reply) == catalog.NAVIGATION | {EXECUTE}


def test_independent_previews_survive_same_group_and_reverse_execution(client, monkeypatch):
    total = "SELECT sum(hours) AS total FROM analysis.work_logs"
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.row_factory = lambda cursor, row: {c[0]: v for c, v in zip(cursor.description, row, strict=True)}
        fixture = _ReadOnlyFixture(connection)
        monkeypatch.setattr("agentbridge.database.sources.connect", lambda _, config: fixture.connect(_, dict(config, source_id=SID)))
        client.open(PROMPT["B12"])

        def request(sql, **args):
            return EXECUTE, dict(_sql(sql, **args), source_id=base.SOURCE)

        checks = client.call(request(SQL, dry_run=True), request(total, dry_run=True))
        assert all(r["result"]["dry_run"] for r in checks)
        assert len(fixture.previews) == 2 and not fixture.queries
        client.check()
        changed = client.batch(request(total), request(SQL + " LIMIT 1", dry_run=True), request(SQL + " LIMIT 1"))
        assert not client.op("toolStep", **changed)["allowed"] and not fixture.queries
        client.reply = client.op("toolStep", **client.batch(request(total), request(SQL)))
        results = [json.loads(r["content"])["result"] for r in client.reply["toolSession"]["groups"][-1]["results"]]
        assert results[0]["rows"][0]["total"] == sum(r["total"] for r in results[1]["rows"]) == 14.5
        assert fixture.queries == list(reversed(fixture.previews))
        client.finish("登记工时合计 14.5。")


def test_wide_result_selects_row_fields_even_when_metadata_uses_same_name(client, monkeypatch):
    """L03. Selecting only source_id must not silently drop the queried column."""
    sql = ("SELECT d.name AS source_id, a.user_id AS employee, b.hours AS hours, c.hours AS other_hours "
           "FROM analysis.departments AS d CROSS JOIN analysis.work_logs AS a "
           "CROSS JOIN analysis.work_logs AS b CROSS JOIN analysis.work_logs AS c ORDER BY d.id")
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.row_factory = lambda cursor, row: {c[0]: v for c, v in zip(cursor.description, row, strict=True)}
        fixture = _ReadOnlyFixture(connection)
        monkeypatch.setattr("agentbridge.database.sources.connect",
                            lambda db, cfg: fixture.connect(db, dict(cfg, source_id=SID)))
        client.open("在合成日志库用自由 SQL 查看来源列 source_id")
        page, = client.call((EXECUTE, dict(_sql(sql), source_id=base.SOURCE)))
        assert page["nextOffset"] and "source_id" in page["availableFields"]
        selected, = client.call(("read_result", dict(resultRef=page["resultRef"], fields=["source_id"])))
        body = json.loads(selected["text"])
        assert body["source_id"] == base.SOURCE
        assert body["rows"] == [{"source_id": label} for label in ("运维", "研发") for _ in range(64)]
        assert len(fixture.queries) == len(fixture.previews) == 1
