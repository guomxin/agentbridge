"""Native database adapter with synthetic identities, grants and read-only rows."""

from contextlib import closing, contextmanager
import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

from agentbridge.core import conversation_tool_catalog, conversation_tool_database as tools
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.database.independent import IndependentDatabase
from agentbridge.database.sources import Sources
from tests.authorization_fixtures import authorized_service
from tests.database_fixtures import configured_source
from tests.test_database_project_hours import run_sql
from tests.test_native_database_exploration import _ReadOnlyFixture, CATALOG, EXECUTE, FREE, PROMPT, SCHEMA, SUBJECT

SID = "synthetic_logs"
STATS = "database.logs.analyze"
QUERY = "database.logs.query"
CONTENT = "database.logs.content_analyze"
COMMENT = "database.comments.analyze"
DIRECTORY = "database.directory"
WINDOW = dict(start_date="2026-08-30", end_date_exclusive="2026-08-31")
SQL = ("SELECT d.name, sum(w.hours) AS total FROM analysis.work_logs w "
       "JOIN analysis.users u ON u.id=w.user_id JOIN analysis.departments d ON d.id=u.dept_id "
       "GROUP BY d.id,d.name ORDER BY d.id")


class _Logs(_ReadOnlyFixture):
    def __init__(self, conn):
        super().__init__(conn)
        conn.create_function("strpos", 2, lambda value, text: value.find(text) + 1)
        conn.executescript("""
            PRAGMA query_only=OFF;
            ALTER TABLE analysis.users ADD COLUMN fullname TEXT DEFAULT '张工';
            ALTER TABLE analysis.users ADD COLUMN username TEXT DEFAULT 'reader';
            ALTER TABLE analysis.users ADD COLUMN status TEXT DEFAULT 'active';
            ALTER TABLE analysis.work_logs ADD COLUMN id INTEGER;
            UPDATE analysis.work_logs SET id=rowid;
            ALTER TABLE analysis.work_logs ADD COLUMN log_date TEXT DEFAULT '2026-08-30';
            ALTER TABLE analysis.work_logs ADD COLUMN type_code TEXT DEFAULT 'DAILY';
            ALTER TABLE analysis.work_logs ADD COLUMN project_id INTEGER DEFAULT 1;
            ALTER TABLE analysis.work_logs ADD COLUMN content TEXT DEFAULT '完成联调';
            ALTER TABLE analysis.work_logs ADD COLUMN status TEXT;
            UPDATE analysis.work_logs SET project_id=NULL WHERE user_id=17;
            CREATE TABLE analysis.projects (id INTEGER, name TEXT);
            INSERT INTO analysis.projects VALUES(1,'甲');
            CREATE TABLE analysis.work_log_comments
                (id INTEGER, work_log_id INTEGER, created_at TEXT, user_id INTEGER, content TEXT);
            INSERT INTO analysis.work_log_comments VALUES(51,4,'2026-08-30 09:00:00',15,'需跟进');
            PRAGMA query_only=ON;
        """)
        conn.row_factory = lambda cur, row: {col[0]: val for col, val in zip(cur.description, row, strict=True)}

    def execute(self, statement, params=None):
        if "total_matching" in statement:
            return run_sql(self.conn, statement, params)
        return super().execute(statement, params)

    @contextmanager
    def cursor(self, *, name):
        with super().cursor(name=name) as original:
            def execute(statement, params):
                if not params or "information_schema.columns" in statement:
                    original.execute(statement, params)
                    wrapper.description, wrapper.fetchmany = original.description, original.fetchmany
                else:
                    self.queries.append(statement)
                    cur = run_sql(self.conn, statement, params)
                    wrapper.description = [SimpleNamespace(name=c[0]) for c in cur.description]
                    wrapper.fetchmany = cur.fetchmany

            wrapper = SimpleNamespace(execute=execute)
            yield wrapper


@pytest.fixture
def lab(tmp_path, monkeypatch):
    key = tmp_path / "fixture.key"
    key.touch(mode=0o600)
    key.write_bytes(os.urandom(32))
    monkeypatch.setenv("AGENTBRIDGE_SESSION_KEY_FILE", str(key))
    service = authorized_service(home=tmp_path, base_url="http://127.0.0.1:8000")
    store = McpIdentityTokenStore(service.db_path)
    token = store.issue(user_subject=SUBJECT, expected_principal_ref=SUBJECT)["token_id"]
    service.set_task_plan_authority_resolver(lambda tok, scopes: store.resolve_client(tok, required_scopes=scopes))
    db = IndependentDatabase(tmp_path)
    configured_source(tmp_path, SID, name="合成日志库")
    state = dict(view=dict(prompt=PROMPT, groups=[]), route=dict(database=True, freeSql=True))
    row = dict(subject=SUBJECT)

    def invoke(key, args, *, preflight=False):
        if preflight:
            return tools.preflight(service, SUBJECT, token, row, state, key, args)
        return tools.execute(service, {}, token, row, state, key, args, "call")

    def run(cap, arguments, **kwargs):
        return invoke(EXECUTE, dict(capability=cap, arguments=arguments, **kwargs))

    def grant(*names, sid=SID):
        db.grants.set(SUBJECT, list(names), source_id=sid)

    with closing(sqlite3.connect(":memory:")) as conn:
        transport = _Logs(conn)
        monkeypatch.setattr("agentbridge.database.sources.connect", transport.connect)
        yield SimpleNamespace(grant=grant, db=db, state=state, run=run, call=invoke, sql=transport,
                              service=service, store=store, token=token, home=tmp_path,
                              definitions=lambda: tools.definitions(service, SUBJECT, token, state["route"]),
                              pin=lambda: tools.pin(service, SUBJECT, token, state["route"]))


def test_catalog_only_shows_enabled_grants_and_route(lab):
    lab.grant("database.report.export")
    assert not lab.definitions()
    lab.grant(FREE, STATS, "database.report.export")
    lab.state["route"]["freeSql"] = False
    catalog, execute = lab.definitions()
    for spec in (catalog, execute):
        assert spec["parameters"]["properties"]["capability"]["enum"] == [STATS]
    summary = lab.call(CATALOG, {})["result"]
    assert [c["name"] for c in summary["sources"][0]["capabilities"]] == [STATS]
    detail = lab.call(CATALOG, dict(source_id=SID, capability=STATS))["result"]
    assert "has_comments" not in detail["capability"]["input_schema"]["properties"]
    assert all(key not in json.dumps([summary, detail]) for key in ("analysis.", "localhost", "credential_ref", "notes"))
    assert lab.run(FREE, dict(sql=SQL))["code"] == "DATABASE_CAPABILITY_DENIED"
    assert lab.call(CATALOG, dict(source_id=SID, capability=SCHEMA))["code"] == "DATABASE_CAPABILITY_DENIED"
    lab.state["route"]["database"] = False
    assert not lab.definitions()
    with pytest.raises(PermissionError):
        lab.run(STATS, WINDOW)
    assert not lab.sql.queries and not lab.sql.previews


def test_catalog_explains_only_available_method_lookup_without_loading_it(lab):
    lab.grant(STATS)
    lab.state["route"]["autonomy"] = True
    lab.state["index"] = {"agentbridge_skill_catalog": {}}
    before = lab.call(CATALOG, {})["result"]
    assert "methodLookup" not in before
    lab.state["index"]["search_context"] = {}
    after = lab.call(CATALOG, {})["result"]
    assert "search_context" in after.pop("methodLookup") and after == before
    assert "methodLookup" not in lab.call(CATALOG, dict(source_id=SID, capability=STATS))["result"]


def test_catalog_counts_databases_not_their_individual_capabilities(lab):
    lab.grant(SCHEMA, DIRECTORY, FREE, STATS, CONTENT, COMMENT, QUERY)
    lab.state["limits"] = {"previewOnly": True}
    data = lab.call(CATALOG, {})["result"]
    assert len(data["sources"][0]["capabilities"]) == 7
    assert data["database_page"] == {"count": 1, "names": ["合成日志库"]}
    detail = lab.call(CATALOG, dict(source_id=SID, capability=SCHEMA))["result"]
    assert "database_page" not in detail
    assert not lab.sql.queries and not lab.sql.previews


def test_catalog_pages_skip_unavailable_sources_and_allow_explicit_selection(lab):
    lab.grant(SCHEMA)
    for index in range(12):
        sid = f"alpha_{index:02d}"
        configured_source(lab.home, sid, name="同名")
        lab.grant("database.report.export" if index == 2 else STATS, sid=sid)
    first = lab.call(CATALOG, {})["result"]
    assert first["selection_required"] and first["has_more"] and first["next_after_source_id"] == "alpha_10"
    second = lab.call(CATALOG, {"after_source_id": first["next_after_source_id"]})["result"]
    assert not second["has_more"] and [s["source_id"] for s in second["sources"]] == ["alpha_11", SID]
    assert first["database_page"] == {"count": 10, "names": ["同名"] * 10}
    assert second["database_page"] == {"count": 2, "names": ["同名", "合成日志库"]}
    selected = lab.call(CATALOG, {"source_id": SID})["result"]
    assert selected["database_page"] == {"count": 1, "names": ["合成日志库"]}
    empty = lab.call(CATALOG, {"after_source_id": SID})["result"]
    assert empty["database_page"] == {"count": 0, "names": []}
    assert "alpha_02" not in json.dumps(first)
    assert lab.run(SCHEMA, {})["code"] == "DATABASE_SOURCE_SELECTION_REQUIRED"
    lab.state["view"]["prompt"] = "查看数据库结构"
    lab.call(EXECUTE, dict(source_id=SID, capability=SCHEMA, arguments={}), preflight=True)
    lab.state["view"]["prompt"] = "查同名的数据库"
    lab.call(EXECUTE, dict(source_id="alpha_00", capability=STATS,
                           arguments=dict(**WINDOW, group_by="project_hours_top10")), preflight=True)
    with pytest.raises(ValueError):
        lab.call(EXECUTE, dict(source_id="alpha_01", capability=SCHEMA, arguments={}), preflight=True)
    assert not lab.sql.queries and "private" not in lab.state


def test_b12_synthetic_schema_preview_then_exact_read(lab):
    lab.grant(SCHEMA, FREE)
    configured_source(lab.home, "other")
    lab.grant(SCHEMA, FREE, sid="other")
    source, = [s for s in lab.call(CATALOG, {})["result"]["sources"] if s["name"] in PROMPT]
    sid = source["source_id"]
    item = lab.call(CATALOG, dict(source_id=sid, capability=FREE))["result"]
    assert "dry_run" in item["capability"]["input_schema"]["properties"]
    schema = lab.run(SCHEMA, {}, source_id=sid)["result"]
    assert any(row["column_name"] == "hours" for row in schema["rows"])
    preview = lab.run(FREE, dict(sql=SQL, dry_run=True), source_id=sid)["result"]
    assert preview["dry_run"] and not preview["rows"] and not lab.sql.queries
    assert "relations_scanned" not in preview["explain_summary"]
    assert "executed_sql" not in json.dumps([preview, schema, lab.state])
    assert SQL not in json.dumps(lab.state)
    changed = dict(source_id=sid, capability=FREE, arguments=dict(sql=SQL + " LIMIT 1"))
    lab.call(EXECUTE, changed, preflight=True)
    assert len(lab.call(EXECUTE, changed)["result"]["rows"]) == 1
    assert len(lab.sql.previews) == 2 and lab.sql.queries == lab.sql.previews[1:]
    with pytest.raises(PermissionError):
        lab.run(FREE, dict(sql=SQL), source_id="other")
    result = lab.run(FREE, dict(sql=SQL), source_id=sid)["result"]
    assert result["rows"] == [dict(name="运维", total=8), dict(name="研发", total=6.5)]
    assert lab.sql.queries == list(reversed(lab.sql.previews)) and len(lab.sql.queries) == 2
    assert lab.db.grants.audit_summary(source_id=sid)["stats"]["succeeded"] == 5


def test_auto_explain_preview_only_and_disallowed_queries(lab):
    lab.grant(FREE)
    assert lab.run(FREE, dict(sql="SELECT * FROM analysis.not_open"))["code"] == "DATABASE_RELATION_DENIED"
    assert lab.run(FREE, dict(sql="DELETE FROM analysis.users"))["code"] == "DATABASE_SELECT_ONLY"
    assert not lab.sql.previews and not lab.sql.queries
    assert lab.run(FREE, dict(sql=SQL))["result"]["rows"]
    assert lab.sql.previews == lab.sql.queries
    lab.state["view"]["prompt"] = "只预检自由 SQL，不要实际执行"
    assert lab.run(FREE, dict(sql=SQL, dry_run=True))["result"]["dry_run"]
    assert len(lab.sql.previews) == 2 and len(lab.sql.queries) == 1
    assert lab.run(FREE, dict(sql=SQL, dry_run=False))["result"]["rows"]
    assert len(lab.sql.previews) == len(lab.sql.queries) == 2


def test_unapproved_member_rejects_entire_group_before_read(lab):
    lab.grant(STATS)
    calls = [dict(key=EXECUTE, args=dict(capability=STATS, arguments=WINDOW)),
             dict(key=EXECUTE, args=dict(capability=QUERY, arguments=WINDOW))]
    with pytest.raises(ValueError):
        conversation_tool_catalog.preflight(lab.service, lab.token, dict(subject=SUBJECT), lab.state, calls)
    assert not lab.sql.queries and "private" not in lab.state


def test_redact_rows_and_keep_large_identifiers(lab):
    lab.grant(FREE)
    sql = ("SELECT 9007199254740993 AS project_id, 'fixture-value' AS api_key, "
           "'token=fixture-value' AS note, 'https://example.invalid/fixture-value' AS url")
    result = lab.run(FREE, dict(sql=sql))["result"]
    assert result["rows"][0]["project_id"] == "9007199254740993"
    assert "fixture-value" not in json.dumps(result)


def test_revocation_inside_automatic_explain_prevents_read(lab, monkeypatch):
    lab.grant(FREE)
    execute = IndependentDatabase.execute

    def revoke(self, *args, **kwargs):
        preview = execute(self, *args, **kwargs)
        assert preview["dry_run"]
        lab.store.revoke(lab.token)
        return preview

    monkeypatch.setattr(IndependentDatabase, "execute", revoke)
    with pytest.raises(PermissionError):
        lab.run(FREE, dict(sql=SQL))
    assert len(lab.sql.previews) == 1 and not lab.sql.queries


def test_q04_keep_coverage_and_resume_fields():
    for cap, fields in [(SCHEMA, {"total_columns": 278, "returned_columns": 200}),
                        (STATS, {"total_people": 307, "returned_people": 200, "top_n": None})]:
        raw = dict(**fields, truncated=True, offset=0, next_offset=200, coverage="page")
        result = tools._project(raw, cap, {}, {})
        assert all(result[k] == v for k, v in raw.items())


@pytest.mark.parametrize("event", ["regrant", "revoke", "source", "identity"])
def test_revision_and_live_authority_around_preview(lab, event):
    lab.grant(FREE)
    before = lab.pin()
    lab.run(FREE, dict(sql=SQL, dry_run=True))
    if event in ("regrant", "revoke"):
        lab.grant()
        if event == "regrant":
            lab.grant(FREE)
    elif event == "source":
        with closing(sqlite3.connect(Sources(lab.home).path)) as db, db:
            db.execute("UPDATE sources SET record=json_set(record, '$.revision', 2)")
    else:
        lab.service.set_task_plan_authority_resolver(lambda tok, scopes: {"user_subject": "other", "token_id": tok})
        assert not lab.definitions()
    if event != "identity":
        assert before != lab.pin()
    if event == "revoke":
        assert lab.run(FREE, dict(sql=SQL))["code"] == "DATABASE_CAPABILITY_DENIED"
    else:
        with pytest.raises(PermissionError):
            lab.run(FREE, dict(sql=SQL))
    assert len(lab.sql.previews) == 1 and not lab.sql.queries


def test_b11_statistics_only_no_user_or_sql(lab):
    lab.grant(STATS)
    lab.state["view"]["prompt"] = "按数据库统计上月项目登记工时前十"
    args = dict(**WINDOW, group_by="project_hours_top10")
    lab.call(EXECUTE, dict(capability=STATS, arguments=args), preflight=True)
    result = lab.run(STATS, args)["result"]
    assert result["coverage"] == "top_n" and result["limit"] == 10
    assert [(r["group_label"], r["registered_hours"]) for r in result["rows"]] == [("甲", 12.5), ("未关联项目", 2)]
    assert not lab.sql.previews and len(lab.sql.queries) == 1 and "executed_sql" not in result


@pytest.mark.parametrize("cap", [QUERY, CONTENT])
def test_b16_content_and_text_are_independent_of_comment_access(lab, cap):
    lab.grant(cap)
    lab.state["view"]["prompt"] = "查合成日志库中人员编号17在2026-08-30的工作日志"
    args = dict(**WINDOW, user_id="17", include_diagnostics=True)
    assert lab.run(COMMENT, WINDOW)["code"] == "DATABASE_CAPABILITY_DENIED"
    assert lab.run(cap, dict(**args, has_comments=False))["code"] == "DATABASE_CAPABILITY_DENIED"
    assert not lab.sql.queries
    alternate = lab.run(cap, dict(args, user_id="16"))["result"]["rows"]
    assert {r["user_id"] for r in alternate} == {16}
    result = lab.run(cap, args)["result"]
    item, = result["rows"]
    assert item["user_id"] == 17 and item["passages"][0]["text"] == "完成联调"
    assert result["analysis"]["status"] == "evidence_ready"
    assert "executed_sql" not in result and "work_log_comments" not in lab.sql.queries[0]


def test_q01_model_selects_person_by_id_without_prompt_matching(lab):
    lab.grant(DIRECTORY, QUERY)
    lab.state["view"]["prompt"] = "查我的日志"
    selected = lab.run(QUERY, dict(**WINDOW, user_id="17"))["result"]["rows"]
    assert {r["user_id"] for r in selected} == {17}
    lab.state["view"]["prompt"] = "查张工的日志"
    people = lab.run(DIRECTORY, dict(entity="users", keyword="张工"))["result"]["rows"]
    assert len(people) == 3
    selected = lab.run(QUERY, dict(**WINDOW, user_id=people[0]["id"]))["result"]["rows"]
    assert {str(r["user_id"]) for r in selected} == {people[0]["id"]}
    assert len(lab.sql.queries) == 3


def test_comments_resume_only_with_turn_private_receipt(lab):
    lab.grant(COMMENT)
    lab.state["view"]["prompt"] = "数据库里这天的评论"
    row, = lab.run(COMMENT, WINDOW)["result"]["rows"]
    ref = row["comment_scope"]
    assert ref != lab.state["private"]["database"]["comments"][ref]
    args = dict(**WINDOW, comment_id=row["id"], expected_revision=row["source_revision_hash"], text_offset=0)
    assert lab.run(COMMENT, dict(**args, comment_scope="0"*64))["code"] == "DATABASE_COMMENT_SCOPE_CHANGED"
    assert lab.run(COMMENT, dict(**args, comment_scope=ref))["result"]["rows"][0]["id"] == row["id"]


@pytest.mark.parametrize("args", [
    {"capability": "database.report.download", "arguments": {"report_id": "fake"}},
    {"capability": "database.report.export", "arguments": {}},
    {"capability": FREE, "arguments": {"sql": SQL, "dry_run": 1}},
    {"capability": FREE, "arguments": {"sql": SQL, "subject": "other"}},
    {"capability": QUERY, "arguments": dict(**WINDOW, user_id=True)},
    {"capability": STATS, "arguments": dict(**WINDOW, group_by="builtin")},
    {"capability": SCHEMA, "arguments": {}, "route": {"freeSql": True}},
])
def test_closed_argument_contract(args):
    with pytest.raises(ValueError):
        tools.validate(EXECUTE, args)


def test_personal_oa_does_not_select_a_database_subject(lab):
    lab.grant(STATS)
    lab.state["route"]["autonomy"] = True
    args = dict(**WINDOW, group_by="project_hours_top10")
    lab.state["view"]["prompt"] = "查我的 OA 待办，再统计团队工时"
    assert lab.run(STATS, args)["status"] == "succeeded"
    lab.state["view"]["prompt"] = "查 OA 待办，再统计我的工时"
    assert lab.run(STATS, args)["status"] == "succeeded"


def test_preview_is_scoped_and_changed_statement_gets_its_own_preflight(lab, monkeypatch):
    configured_source(lab.home, "second", name="项目乙库")
    for sid in [SID, "second"]:
        lab.grant(SCHEMA, FREE, sid=sid)
    lab.state["route"]["autonomy"] = True
    lab.state["view"]["prompt"] = "合成日志库只预检，项目乙库查工时"
    monkeypatch.setattr("agentbridge.database.sources.connect",
                        lambda _, config: lab.sql.connect(_, dict(config, source_id=SID)))
    assert lab.run(FREE, dict(sql=SQL, dry_run=True), source_id=SID)["result"]["dry_run"]
    assert not lab.sql.queries
    assert lab.run(FREE, dict(sql=SQL, dry_run=True), source_id="second")["result"]["dry_run"]
    revised = SQL.rstrip().removesuffix(";") + " LIMIT 1"
    assert lab.run(FREE, dict(sql=revised), source_id="second")["status"] == "succeeded"
    assert len(lab.sql.previews) == 3 and len(lab.sql.queries) == 1
    assert lab.sql.previews[-1] != lab.sql.previews[-2]
    assert lab.run(FREE, dict(sql=SQL, dry_run=True), source_id=SID)["result"]["dry_run"]
    assert len(lab.sql.queries) == 1
