"""D08/D09: issue only a bound CSV from authorized synthetic query results."""

import asyncio
import base64
from contextlib import closing
import csv
import io
import json
import os
import sqlite3
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_database as tools
from agentbridge.core import conversation_tool_delivery
from agentbridge.core.conversation_tool_reports import DOWNLOAD, EXPORT
from agentbridge.database.independent import IndependentDatabase
from agentbridge.database.registry import EXPORTABLE_CAPABILITIES
from agentbridge.database.reports import Reports
from tests.database_fixtures import configured_source
from tests.support.native_tool_scenarios import OWNER, base, mark_rendered
from tests.support.native_actions import decide
from tests.support.web_items import present, post
from tests.test_native_cross_endpoint import conversation  # noqa: F401
from tests.test_native_read_routes import client  # noqa: F401
from tests.test_native_database_tools import (
    lab, _Logs, CATALOG, COMMENT, CONTENT, DIRECTORY, EXECUTE, FREE, QUERY, SCHEMA, SID, SQL, STATS,
    SUBJECT, WINDOW,
)

PROMPT = "查合成日志库的各部门工时并导出 CSV"
CASES = {
    DIRECTORY: {"entity": "users", "keyword": "张工"},
    STATS: {**WINDOW, "group_by": "project_hours_top10"},
    QUERY: WINDOW,
    COMMENT: WINDOW,
    FREE: {"sql": SQL},
}


@pytest.fixture
def csv_lab(lab, monkeypatch):
    lab.state["route"]["reports"] = True
    lab.state["confirmed"] = True  # Adapter unit tests after consumption. Native tests below use real POSTs.
    lab.state["view"]["prompt"] = PROMPT
    lab.stage = Mock(return_value={"status": "staged"})
    monkeypatch.setattr(conversation_tool_delivery, "stage", lab.stage)
    return lab


def _query(case, cap=FREE, data=None):
    return case.run(cap, CASES[cap] if data is None else data)["result"]["queryRef"]


def _export(case, ref):
    return case.run(EXPORT, {"queryRef": ref})["result"]


def _download(case, report):
    return case.run(DOWNLOAD, {"reportRef": report["reportRef"]})


def _names(case):
    return {c["name"] for source in case.call(CATALOG, {})["result"]["sources"] for c in source["capabilities"]}


def test_only_authorized_query_and_export_pair_enable_both_actions(csv_lab):
    case = csv_lab
    for grants in [(FREE,), (EXPORT,), (SCHEMA, CONTENT, EXPORT)]:
        case.grant(*grants)
        assert not _names(case).intersection({EXPORT, DOWNLOAD})
    case.grant(FREE, EXPORT)
    case.state["route"]["freeSql"] = False
    assert not case.definitions()
    case.state["route"]["freeSql"] = True
    assert _names(case) == {FREE, EXPORT, DOWNLOAD}
    for cap, arg in ((EXPORT, "queryRef"), (DOWNLOAD, "reportRef")):
        schema = case.call(CATALOG, {"capability": cap, "source_id": SID})["result"]["capability"]["input_schema"]
        assert schema["required"] == [arg] and set(schema["properties"]) == ({arg, "mode", "scope"} if cap == EXPORT else {arg})
        with pytest.raises(ValueError):
            case.run(cap, {arg: "0"*32, "report_id": "1"*32})
        assert case.run(cap, {arg: "0"*32})["code"] == "DATABASE_REPORT_REFERENCE_REQUIRED"
    case.state["route"]["reports"] = False
    assert _names(case) == {FREE}
    assert "queryRef" not in case.run(FREE, CASES[FREE])["result"]


@pytest.mark.parametrize("cap", sorted(CASES))
def test_all_existing_export_contracts_requery_once_then_stage_without_disclosure(csv_lab, cap):
    case = csv_lab
    assert set(CASES) == EXPORTABLE_CAPABILITIES
    case.grant(cap, EXPORT)
    ref = _query(case, cap)
    assert tools.free_sql_report(case.state, dict(capability=EXPORT, arguments=dict(queryRef=ref))) == (cap == FREE)
    report = _export(case, ref)
    assert report["comparison"] == "unchanged" and report["status"] == "generated"
    assert report["row_count"] == report["original_row_count"] > 0
    assert report["original_queried_at"] <= report["queried_at"]
    assert _export(case, ref) == report and not case.stage.called
    delivered = _download(case, report)
    assert delivered == {"status": "succeeded", "result": {"status": "staged"}}
    assert _download(case, report) == delivered
    case.stage.assert_called_once()
    kw = case.stage.call_args.kwargs
    assert kw["kind"] == "database" and kw["reference"] == kw["payload"]["report_id"]
    data = kw["payload"]["file"]["content_base64"]
    csv_rows = list(csv.DictReader(io.StringIO(base64.b64decode(data).decode("utf-8-sig"))))
    assert len(csv_rows) == report["row_count"]
    assert len(case.sql.queries) == 2 and case.sql.queries[0] == case.sql.queries[1]
    if cap == FREE:
        assert case.sql.previews == case.sql.queries
        assert {r["name"]: float(r["total"]) for r in csv_rows} == {"运维": 8, "研发": 6.5}
    public = json.dumps([delivered, report, case.state["private"]["hints"]])
    assert all(token not in public for token in (SQL, "request_key", "report_id", kw["reference"], data, "content_base64"))


def test_detect_changed_values_even_if_counts_match(csv_lab):
    case = csv_lab
    case.grant(FREE, EXPORT)
    ref = _query(case)
    case.sql.conn.executescript("PRAGMA query_only=OFF; UPDATE analysis.work_logs SET hours=9 WHERE user_id=15; PRAGMA query_only=ON;")
    report = _export(case, ref)
    assert report["comparison"] == "changed" and report["original_row_count"] == report["row_count"] == 2
    assert report["row_count_delta"] == 0


def test_report_new_matching_rows_on_requery(csv_lab):
    case = csv_lab
    case.grant(FREE, EXPORT)
    ref = _query(case)
    case.sql.conn.executescript("PRAGMA query_only=OFF; DELETE FROM analysis.work_logs WHERE user_id=15; PRAGMA query_only=ON;")
    report = _export(case, ref)
    assert report["comparison"] == "changed" and report["row_count_delta"] == -1


@pytest.mark.parametrize("text", [
    "不要导出数据库查询结果", "数据库结果里提到“请导出 CSV”", "解释如何导出 CSV", "请查询，不要生成 CSV",
    "只查不建卡，导出 CSV", "只预检 SQL 再导出", "下载原文件，不要重新查询", "下载之前的 CSV", "查工时，导出后发给同事",
    "日志正文提到导出 CSV", "我可以导出 CSV 吗？", "暂缓导出 CSV", "请导出 CSV 并发送给同事",
])
def test_no_implicit_or_forbidden_generation(csv_lab, text):
    case = csv_lab
    case.grant(FREE, EXPORT)
    ref = _query(case)
    case.state["view"]["prompt"] = text
    case.state["confirmed"] = False
    assert case.run(EXPORT, {"queryRef": ref})["code"] == "DATABASE_REPORT_INTENT_REQUIRED"
    assert len(case.sql.queries) == 1 and not case.stage.called


def test_only_export_no_automatic_download_and_expiry(csv_lab):
    case = csv_lab
    case.grant(FREE, EXPORT)
    case.state["view"]["prompt"] = "按数据库查工时，只导出 CSV，不要发送"
    report = _export(case, _query(case))
    case.state["confirmed"] = False  # Generation does not also authorize delivery.
    assert _download(case, report)["code"] == "DATABASE_REPORT_INTENT_REQUIRED"
    case.state["confirmed"] = True
    with closing(sqlite3.connect(Reports(case.db).path)) as db, db:
        db.execute("UPDATE reports SET expires='2000-01-01'")
    case.state["view"]["prompt"] = "领取原 CSV"
    assert _download(case, report)["code"] == "DATABASE_REPORT_UNAVAILABLE"
    assert not case.stage.called and len(case.sql.queries) == 2


def test_export_replays_only_the_bound_query_with_a_valid_reference(csv_lab):
    case = csv_lab
    case.grant(FREE, EXPORT)
    assert "queryRef" not in case.run(FREE, dict(sql=SQL, dry_run=True))["result"]
    ref = _query(case)
    request = dict(capability=EXPORT, arguments={"queryRef": ref})
    for extra in ("sql", "request_key", "query_arguments", "query_capability"):
        with pytest.raises(ValueError):
            case.run(EXPORT, {"queryRef": ref, extra: "new"})
    with pytest.raises(ValueError):
        catalog.preflight(case.service, case.token, dict(subject=SUBJECT), case.state,
                          [{"key": CATALOG, "args": {}}, {"key": EXECUTE, "args": request}])
    case.state["view"]["prompt"] = "请执行并导出以下 SQL\n```sql\n" + SQL + " LIMIT 1\n```"
    assert case.call(EXECUTE, request)["result"]["status"] == "generated"
    assert len(case.sql.queries) == 2 and case.sql.queries[0] == case.sql.queries[1]
    case.state["view"]["prompt"] = "执行以下只读 SQL，导出并下载 CSV\n```sql\n" + SQL + ";\n```"
    assert _download(case, _export(case, ref))["status"] == "succeeded"
    assert len(case.sql.queries) == 2


@pytest.mark.parametrize("prompt", ["导出数据库查询结果为 CSV", "生成刚才的查询结果 CSV", "下载原文件，不要重新查询"])
def test_an_authorized_read_does_not_supply_a_missing_prior_file(csv_lab, prompt):
    case = csv_lab
    case.grant(FREE, EXPORT)
    case.state["view"]["prompt"] = prompt
    case.state["confirmed"] = False
    ref = _query(case)
    assert ref and len(case.sql.queries) == len(case.sql.previews) == 1
    assert case.run(EXPORT, {"queryRef": ref})["code"] in {
        "DATABASE_REPORT_REFERENCE_REQUIRED", "DATABASE_REPORT_INTENT_REQUIRED"}
    assert case.run(DOWNLOAD, {"reportRef": "a" * 32})["code"] == "DATABASE_REPORT_REFERENCE_REQUIRED"
    assert len(case.sql.queries) == 1 and not case.stage.called


def test_reject_source_switch_and_stale_read_reference(csv_lab):
    case = csv_lab
    case.grant(FREE, EXPORT)
    ref = _query(case)
    assert case.run(EXPORT, {"queryRef": ref}, source_id="elsewhere")["code"] == "DATABASE_CAPABILITY_DENIED"
    case.state["private"]["resume"]["database"]["queries"][ref]["expires"] = 0
    assert case.run(EXPORT, {"queryRef": ref})["code"] == "DATABASE_REPORT_UNAVAILABLE"
    assert len(case.sql.queries) == len(case.sql.previews) == 1


@pytest.mark.parametrize("grants", [(FREE,), (EXPORT,), (FREE, EXPORT)])
def test_revoke_or_restore_does_not_resurrect_report(csv_lab, grants):
    case = csv_lab
    case.grant(FREE, EXPORT)
    report = _export(case, _query(case))
    case.grant(*grants)
    if grants == (FREE, EXPORT):
        with pytest.raises(PermissionError):
            _download(case, report)
    else:
        assert _download(case, report)["code"] == "DATABASE_CAPABILITY_DENIED"
    assert len(case.sql.queries) == 2 and not case.stage.called


def test_revoke_between_export_explain_and_fetch(csv_lab, monkeypatch):
    case = csv_lab
    case.grant(FREE, EXPORT)
    ref = _query(case)
    execute = IndependentDatabase.execute

    def revoke(self, *args, **kwargs):
        preview = execute(self, *args, **kwargs)
        assert preview["dry_run"]
        case.grant(FREE)
        return preview

    monkeypatch.setattr(IndependentDatabase, "execute", revoke)
    with pytest.raises(PermissionError):
        _export(case, ref)
    assert len(case.sql.previews) == 2 and len(case.sql.queries) == 1


def test_partial_read_requires_explicit_scope_and_never_claims_equal(csv_lab):
    case = csv_lab
    case.grant(QUERY, EXPORT)
    ref = _query(case, QUERY, dict(**WINDOW, page_size=1))
    case.state["confirmed"] = False
    assert case.run(EXPORT, {"queryRef": ref})["code"] == "DATABASE_REPORT_INTENT_REQUIRED"
    case.state["confirmed"] = True
    case.state["view"]["prompt"] = "按原条件导出全部匹配数据"
    result = _export(case, ref)
    assert result["comparison"] == "partial" and result["row_count"] > result["original_row_count"] == 1
    assert "row_count_delta" not in result


@pytest.mark.parametrize("rendered", [False, True])
def test_resume_presented_read_then_generate_and_collect_in_separate_turns(client, monkeypatch, rendered):
    route = {**client.rule, "database": True, "reports": True, "freeSql": True}
    monkeypatch.setenv(catalog.ROUTES, json.dumps([route]))
    with closing(sqlite3.connect(":memory:")) as conn:
        fixture = _Logs(conn)
        monkeypatch.setattr("agentbridge.database.sources.connect",
                            lambda _, config: fixture.connect(_, dict(config, source_id=SID)))

        def invoke(cap, **args):
            reply, = client.call((EXECUTE, dict(capability=cap, arguments=args, source_id=base.SOURCE)))
            return reply

        client.open("在合成日志库用自由 SQL 查询各部门工时")
        ref = invoke(FREE, sql=SQL)["result"]["queryRef"]
        client.finish("运维 8 小时，研发 6.5 小时。")
        if rendered:
            mark_rendered(client)
        next_turn = client.open("把刚才数据库查询结果导出为 CSV")
        assert SQL not in str(next_turn) and SQL not in str(client.view())
        assert (ref in next_turn["toolSession"]["system"]) == rendered
        generated = invoke(EXPORT, queryRef=ref)
        if not rendered:
            assert generated["code"] == "DATABASE_REPORT_REFERENCE_REQUIRED"
            assert len(fixture.queries) == 1
            return
        assert generated["status"] == "confirmation_required" and len(fixture.queries) == 1
        report = decide(client)["result"]["result"]
        assert report["comparison"] == "unchanged" and len(fixture.queries) == 2
        present(client.service, OWNER)
        last = client.open("领取上次生成的 CSV")
        assert report["reportRef"] in last["toolSession"]["system"] and SQL not in str(last)
        received = invoke(DOWNLOAD, reportRef=report["reportRef"])
        assert received["status"] == "confirmation_required"
        assert decide(client)["result"]["result"]["delivery"] == "pending" and len(fixture.queries) == 2
        assert not any(k in str(client.reply) for k in ("content_base64", "report_id", "download_expires_at", SQL))
        assert len(client.rows("SELECT id FROM conversation_tool_files WHERE state='ready'")) == 1


def _decision(results, report=None):
    if not results:
        action, arguments = (DOWNLOAD, {"reportRef": report}) if report else (STATS, CASES[STATS])
    elif len(results) == 1 and not report:
        value = json.loads(results[0])
        assert value["status"] == "succeeded"
        action, arguments = EXPORT, {"queryRef": value["result"]["queryRef"]}
    else:
        assert json.loads(results[-1])["status"] == "confirmation_required"
        return "已提交领取提议，请本人确认。" if report else "按原条件重查前请核对导出范围。"
    return [dict(nativeId=f"call_{len(results)}", key=EXECUTE,
                 args=dict(source_id=SID, capability=action, arguments=arguments))]


def _confirm_csv(service, op, private, answer, *, download=False):
    from tests.test_native_delivery import _private_receipt
    from tests.test_native_cross_endpoint import _hash

    if private:
        _private_receipt(op, answer, 121 if download else 120, count=0)
    else:
        assert op("deliver", answerHash=_hash(answer))["allowed"]
    (item, body), = present(service, OWNER)
    assert item["state"] == "waiting" and SID in item["summary"] and SQL not in str(item)
    accepted = post(service, OWNER, body, decision="confirm")
    assert accepted["state"] == "completed"
    result = accepted["result"]["result"]
    visible = present(service, OWNER)[0][0]["summary"]
    if download:
        assert result["delivery"] == "pending"
        if private:
            assert op("deliver", answerHash=_hash(answer), presentationVersion=3)["fileCount"] == 1
    else:
        assert result["comparison"] == "unchanged" and result["original_row_count"] == result["row_count"] == 2
        assert "unchanged" in visible and not any(x in visible for x in ("reportRef","report_id",SQL))
        return result["reportRef"]


@pytest.mark.parametrize("host", ["openclaw", "pi", "nanobot"])
def test_telegram_csv_uses_sealed_report_not_predicted_delivery(conversation, monkeypatch, host):
    from tests.test_native_cross_endpoint import _checked

    service, start, _ = conversation
    rules = json.loads(os.environ[catalog.ROUTES])
    monkeypatch.setenv(catalog.ROUTES, json.dumps([{**r, "database": True, "reports": True} for r in rules]))
    configured_source(service.home, SID, name="合成日志库")
    IndependentDatabase(service.home).grants.set(OWNER, [STATS, EXPORT], source_id=SID)
    with closing(sqlite3.connect(":memory:")) as conn:
        fixture = _Logs(conn)
        monkeypatch.setattr("agentbridge.database.sources.connect", fixture.connect)
        report = None
        for prompt in ("查合成日志库项目工时前十，导出 CSV", "领取刚才数据库生成的 CSV"):
            op, reply = start(host + "-telegram", prompt)
            if report:
                assert report in reply["toolSession"]["system"]
            for _ in range(2 if report else 3):
                proof = _checked(op, reply)
                choice = _decision([r["content"] for group in reply["toolSession"]["groups"] for r in group["results"]], report)
                if isinstance(choice, str):
                    assert op("finish", **proof, answer=choice)["allowed"]
                    assert len(fixture.queries) == (2 if report else 1)
                    report = _confirm_csv(service, op, True, choice, download=bool(report))
                    break
                batch = dict(**proof, batchId=uuid4().hex, calls=[dict(choice[0], callId=uuid4().hex)])
                reply = op("toolStep", **batch)
                assert op("toolStatus", **batch) == reply
        assert len(fixture.queries) == 2


@pytest.mark.parametrize("endpoint", ["pi-web", "pi-telegram", "nanobot-web", "nanobot-telegram"])
def test_pinned_responses_sdks_on_synthetic_web_and_telegram(conversation, endpoint, tmp_path, monkeypatch):
    """Exercise the actual SDK serializers. Only model replies and downstream rows are synthetic."""
    from tests import test_native_cross_endpoint as cross
    from tests import test_native_nanobot_yuque as nano
    from tests import test_native_pi_tools as pi

    service, start, _ = conversation
    message = "查合成日志库 2026 年 8 月 30 日项目工时前十，导出 CSV 并领取"
    report, sends = None, []
    if endpoint.startswith("pi"):
        if not pi.NODE or not (pi.SDK / "dist/index.js").is_file():
            pytest.skip("Pi 1.6.0 unavailable")
        folder = tmp_path / "runtime"
        folder.mkdir()
        runtime = pi.recorded_runtime(folder, "responses")
        route = dict(model="openai-codex/fixture", mode="nativeStep", protocol="responses")

        def generate(view, check):
            results = [r["content"] for group in view["groups"] for r in group["results"]]
            choice = _decision(results, report)
            frames = (pi.packets("responses", [], answer=choice) if isinstance(choice, str) else
                      pi.packets("responses", [json.dumps(choice[0]["args"])], key=EXECUTE, offset=len(results)))
            pi.write_private(folder / "reply", frames)
            response = pi.invoke(runtime, view, check)
            sent = (folder / "sent").read_text()
            assert not any(k in sent for k in ("report_id", "content_base64", "request_key"))
            return response.get("nativeCalls", response.get("text"))
    else:
        pytest.importorskip("nanobot")
        route = dict(model=nano.MODELS["responses"], mode="nativeStep", protocol="responses")
        monkeypatch.setattr(nano, "PROMPT", message)
        monkeypatch.setattr(nano, "_decide", lambda items: _decision(items, report))
        ask = nano._sdk(monkeypatch, route, sends)

        def generate(view, check):
            return asyncio.run(ask(view["system"], view["history"], check, native=view))

    monkeypatch.setattr(cross, "ROUTE", route)
    rules = json.loads(os.environ[catalog.ROUTES])
    monkeypatch.setenv(catalog.ROUTES, json.dumps([{**r, **route, "database": True, "reports": True} for r in rules]))
    configured_source(service.home, SID, name="合成日志库")
    IndependentDatabase(service.home).grants.set(OWNER, [STATS, EXPORT], source_id=SID)
    with closing(sqlite3.connect(":memory:")) as conn:
        fixture = _Logs(conn)
        monkeypatch.setattr("agentbridge.database.sources.connect", fixture.connect)
        for prompt in (message, "领取刚才数据库生成的 CSV"):
            sends.clear()
            monkeypatch.setattr(nano, "PROMPT", prompt)
            op, reply = start(endpoint, prompt)
            for i in range(2 if report else 3):
                proof = {}
                check = AsyncMock(side_effect=lambda: proof.update(cross._checked(op, reply)))
                choice = generate(reply["toolSession"], check)
                check.assert_awaited_once()
                if isinstance(choice, str):
                    assert i == (1 if report else 2)
                    assert op("finish", **proof, answer=choice)["allowed"]
                    report = _confirm_csv(service, op, endpoint.endswith("-telegram"), choice, download=bool(report))
                    break
                call, = choice
                reply = op("toolStep", **proof, batchId=uuid4().hex, calls=[dict(call, callId=uuid4().hex)])
                assert reply["mode"] == "continue"
        assert len(fixture.queries) == 2 and fixture.queries[0] == fixture.queries[1]


@pytest.mark.parametrize("limit", ["previewOnly", "noSend"])
def test_explicit_limits_exclude_report_actions_even_with_account_grants(csv_lab, limit):
    case = csv_lab
    case.grant(FREE, EXPORT)
    assert {EXPORT, DOWNLOAD} <= _names(case)
    case.state["limits"] = {limit: True}
    assert _names(case) == {FREE}
    case.state["view"]["prompt"] = "查询数据库条数"
    assert "queryRef" not in case.run(FREE, CASES[FREE])["result"]
    for cap, name in ((EXPORT, "queryRef"), (DOWNLOAD, "reportRef")):
        assert case.run(cap, {name: "0" * 32})["code"] == "DATABASE_CAPABILITY_DENIED"
    case.stage.assert_not_called()


def test_report_modes_keep_local_only_requests_off_the_wire(csv_lab):
    case = csv_lab
    case.grant(FREE, EXPORT)
    ref = _query(case)
    assert case.run(EXPORT, dict(queryRef=ref, mode="reuse"))["code"] == "DATABASE_REPORT_NOT_FOUND"
    case.state["limits"] = dict(noFetch=True)
    assert case.run(EXPORT, dict(queryRef=ref, mode="refresh"))["code"] == "DATABASE_REPORT_NOT_FOUND"
    assert len(case.sql.queries) == len(case.sql.previews) == 1
    case.state["limits"] = {}
    first = _export(case, ref)
    case.state["actionId"] = "7" * 32
    second = case.run(EXPORT, dict(queryRef=ref, mode="refresh"))["result"]
    assert first["reportRef"] != second["reportRef"]
    case.state["limits"] = dict(noFetch=True)
    assert case.run(EXPORT, dict(queryRef=ref, mode="refresh"))["result"] == second
    assert _download(case, first)["status"] == "succeeded"
    assert len(case.sql.queries) == len(case.sql.previews) == 3
    assert case.stage.call_args.kwargs["reference"] == case.state["private"]["resume"]["database"]["reports"][first["reportRef"]]["report_id"]


def test_visible_report_by_display_position_after_intervening_turn_no_fetch(client, monkeypatch):
    route = dict(client.rule, database=True, reports=True, freeSql=True, autonomy=True, links=True)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([route]))
    with closing(sqlite3.connect(":memory:")) as conn:
        fixture = _Logs(conn)
        monkeypatch.setattr("agentbridge.database.sources.connect",
                            lambda _, config: fixture.connect(_, dict(config, source_id=SID)))

        def invoke(cap, **args):
            result, = client.call((EXECUTE, dict(capability=cap, arguments=args, source_id=base.SOURCE)))
            return result

        client.open("取工时并准备导出")
        ref = invoke(FREE, sql=SQL)["result"]["queryRef"]
        for mode in ("auto", "refresh"):
            params = {} if mode == "auto" else {"mode": mode}
            assert invoke(EXPORT, queryRef=ref, **params)["status"] == "confirmation_required"
        client.finish("两份工时表已提议。")
        issued = []
        for _ in range(2):
            actions = present(client.service, OWNER)
            item, body = next((a, b) for a, b in actions if a["state"] == "waiting")
            accepted = post(client.service, OWNER, body, decision="confirm")
            issued.append((len(issued) + 1, accepted["result"]["result"]["reportRef"]))
        present(client.service, OWNER)
        assert len(fixture.queries) == 3
        client.open("说一件无关的事")
        client.finish("普通问答。")
        mark_rendered(client)
        opened = client.open("取第一份工时表", turn_limits={"noFetch": True})
        tools = {t["name"]: t for t in opened["toolSession"]["tools"]}
        assert set(tools[EXECUTE]["parameters"]["properties"]["capability"]["enum"]) == {EXPORT, DOWNLOAD}
        found, = client.call(("search_context", dict(query="两份工时表")))
        item, = found["result"]["items"]
        old, = client.call(("read_context", dict(contextRef=item["contextRef"], fields=["results"])))
        reports = old["result"]["reports"]
        assert [(r["displayPosition"], r["reportRef"]) for r in reports] == issued
        assert invoke(DOWNLOAD, reportRef=reports[0]["reportRef"])["status"] == "confirmation_required"
        assert decide(client)["result"]["result"]["delivery"] == "pending"
        assert len(fixture.queries) == 3


def test_export_confirmation_uses_full_sealed_filters_without_internal_refs():
    from agentbridge.core import conversation_tool_reports as reports, conversation_actions as actions
    state = {"private": {}}
    ref = uuid4().hex
    filters = dict(**WINDOW, user_id="17", project_id="63", keyword="验收范围")
    reports._save(state, "queries", ref, dict(arguments=filters, query_capability=QUERY,
                  public=dict(queryRef=ref, query_capability=QUERY, source_id=SID, row_count=10, partial=True)))
    text = actions._summary({}, EXECUTE, dict(capability=EXPORT, arguments=dict(queryRef=ref, mode="refresh")), state)
    assert all(v in text for v in filters.values()) and ref not in text
    assert "原已取行数：10" in text and "全部匹配行数未知" in text and "重新查询" in text


def test_seen_executing_revision_cannot_attest_completed_report(client, monkeypatch):
    from agentbridge.core import conversation_tool_reports as reports

    route = dict(client.rule, database=True, reports=True, freeSql=True, autonomy=True, links=True)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([route]))
    with closing(sqlite3.connect(":memory:")) as conn:
        fixture = _Logs(conn)
        monkeypatch.setattr("agentbridge.database.sources.connect",
                            lambda _, config: fixture.connect(_, dict(config, source_id=SID)))
        original, seen = reports.execute, []

        def while_running(*args, **kwargs):
            (item, _), = present(client.service, OWNER)
            assert item["state"] == "executing"
            seen.append(item["revision"])
            return original(*args, **kwargs)

        client.open("按原查询生成合成报表")
        query, = client.call((EXECUTE, dict(capability=FREE, arguments={"sql": SQL}, source_id=SID)))
        proposal, = client.call((EXECUTE, dict(capability=EXPORT,
            arguments={"queryRef": query["result"]["queryRef"]}, source_id=SID)))
        assert proposal["status"] == "confirmation_required"
        monkeypatch.setattr(reports, "execute", while_running)
        ref = decide(client)["result"]["result"]["reportRef"]
        assert seen == [2]
        next_view = client.open("上一份报表", turn_limits={"noFetch": True})
        assert ref not in str(next_view)
        assert len(fixture.queries) == 2


def test_unseen_file_cannot_renumber_a_previously_rendered_report(client, monkeypatch):
    route = dict(client.rule, database=True, reports=True, freeSql=True, autonomy=True, links=True)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([route]))
    with closing(sqlite3.connect(":memory:")) as conn:
        fixture = _Logs(conn)
        monkeypatch.setattr("agentbridge.database.sources.connect",
                            lambda _, config: fixture.connect(_, dict(config, source_id=SID)))

        def invoke(cap, **args):
            result, = client.call((EXECUTE, dict(capability=cap, arguments=args, source_id=SID)))
            return result

        client.open("导出工时表")
        query = invoke(FREE, sql=SQL)["result"]["queryRef"]
        assert invoke(EXPORT, queryRef=query)["status"] == "confirmation_required"
        first = decide(client)["result"]["result"]["reportRef"]
        present(client.service, OWNER)

        client.open("领取旧表，并按最新数据导出工时表")
        assert invoke(DOWNLOAD, reportRef=first)["status"] == "confirmation_required"
        query = invoke(FREE, sql=SQL)["result"]["queryRef"]
        assert invoke(EXPORT, queryRef=query, mode="refresh")["status"] == "confirmation_required"
        client.finish("两份工时表已提议。")
        _, (_, export) = present(client.service, OWNER)
        second = post(client.service, OWNER, export, decision="confirm")["result"]["result"]["reportRef"]
        (waiting, download), (completed, _) = present(client.service, OWNER)
        assert (waiting["state"], completed["state"]) == ("waiting", "completed")

        # The first action now has a child file. The last render still had only two items.
        assert post(client.service, OWNER, download, decision="confirm")["result"]["result"]["delivery"] == "pending"
        assert client.rows("SELECT state FROM conversation_item_receipts WHERE kind='file'") == [{"state": "pending"}]
        before = len(fixture.queries)
        opened = client.open("取第二项工时表", turn_limits={"noFetch": True})
        hints = [json.loads(line[line.index('{"database":'):])["database"]
                 for line in opened["toolSession"]["system"].splitlines() if '{"database":' in line and second in line]
        found, = client.call(("search_context", dict(query="两份工时表")))
        item, = found["result"]["items"]
        old, = client.call(("read_context", dict(contextRef=item["contextRef"], fields=["results"])))
        hint, = hints
        for reports in (hint["reports"], old["result"]["reports"]):
            assert [(r["displayPosition"], r["reportRef"]) for r in reports] == [(2, second)]
        assert len(fixture.queries) == before
