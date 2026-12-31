"""Q03/Q04. Run generated queries on isolated rows, including both sides of each page boundary."""

from contextlib import closing, contextmanager, nullcontext
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentbridge.database.independent import DatabaseRejected
from agentbridge.database.postgres_policy import ROLE_SQL
from tests.database_fixtures import configured_source
from tests.test_database_project_hours import run_sql
from tests.test_native_database_tools import (
    COMMENT, CONTENT, QUERY, SCHEMA, SID, STATS, SUBJECT, WINDOW, lab,
)


BASELINE = dict(baseline_start_date="2026-08-20", baseline_end_date_exclusive="2026-08-21")
COVERAGE = dict(WINDOW, group_by="person_coverage", department_id=10)


def _populate(conn):
    """205 allowed columns, 202 people in scope, 201 comments on one log."""
    conn.executescript("""
        ATTACH ':memory:' AS analysis;
        CREATE TABLE analysis.users(id INTEGER, username TEXT, fullname TEXT, dept_id INTEGER, status INTEGER);
        CREATE TABLE analysis.departments(id INTEGER, name TEXT, parent_id INTEGER);
        CREATE TABLE analysis.projects(id INTEGER, name TEXT);
        CREATE TABLE analysis.work_log_comments(id INTEGER, work_log_id INTEGER, user_id INTEGER,
                                                created_at TEXT, content TEXT);
        CREATE TABLE analysis.work_logs(id INTEGER, user_id INTEGER, log_date TEXT, hours NUMERIC,
                                        project_id INTEGER, content TEXT, status INTEGER, type_code TEXT);
        CREATE TABLE analysis.excluded(private_field TEXT);
        INSERT INTO analysis.departments VALUES (10,'研发',0),(11,'运维',0),(12,'管理',0);
        INSERT INTO analysis.users VALUES (203,'u203','甲',11,1),(204,'u204','乙',12,1);
        INSERT INTO analysis.projects VALUES (2,'项目甲'),(3,'项目乙');
        INSERT INTO analysis.work_logs VALUES
            (1,17,'2026-08-30',6.5,NULL,'验收',1,'DAILY'),
            (2,203,'2026-08-30',8,2,'巡检',1,'DAILY'),
            (3,204,'2026-08-20',5,3,'计划',1,'DAILY'),
            (4,17,'2026-08-20',2,NULL,'联调',1,'DAILY'),
            (5,17,'2026-08-31',12,2,'窗口之外',1,'DAILY'),
            (6,17,'2026-08-21',12,3,'窗口之外',1,'DAILY');
        INSERT INTO analysis.work_log_comments VALUES (202,2,203,'2026-08-30','另一份日志');
    """)
    conn.executemany("INSERT INTO analysis.users VALUES (?,?,?,10,1)",
                     [(i, f"u{i}", f"人员{i}") for i in range(1, 203)])
    # Equal timestamps across the page boundary require the id tie-breaker.
    conn.executemany("INSERT INTO analysis.work_log_comments VALUES (?,1,17,'2026-08-30',?)",
                     [(i, f"评论{i}") for i in range(201, 0, -1)])
    for number in range(1, 183):
        conn.execute(f"ALTER TABLE analysis.work_logs ADD COLUMN extra{number} TEXT")
    conn.executescript("""
        ATTACH ':memory:' AS information_schema;
        ATTACH ':memory:' AS pg_catalog;
        CREATE TABLE information_schema.columns AS
            SELECT 'analysis' AS table_schema, t.name AS table_name, c.name AS column_name,
                   c.type AS data_type, c.cid+1 AS ordinal_position
            FROM analysis.sqlite_schema t, pragma_table_info(t.name,'analysis') c WHERE t.type='table';
        CREATE TABLE pg_catalog.pg_namespace(oid, nspname);
        CREATE TABLE pg_catalog.pg_class(oid, relnamespace, relname);
        CREATE TABLE pg_catalog.pg_attribute(attrelid, attname, attisdropped, attnum);
        CREATE TABLE pg_catalog.pg_description(objoid, objsubid, description);
        PRAGMA query_only=ON;
    """)
    conn.row_factory = lambda cursor, row: dict(zip((c[0] for c in cursor.description), row, strict=True))


@pytest.fixture
def windows(lab, monkeypatch):
    lab.grant(SCHEMA, STATS, QUERY, COMMENT)
    with window_source(lab, monkeypatch):
        yield lab


@contextmanager
def window_source(lab, monkeypatch):
    """Use the same real SQL fixture with either a native host or the isolated adapter."""
    with closing(sqlite3.connect(":memory:")) as conn:
        _populate(conn)

        def execute(sql, params=None):
            if sql == ROLE_SQL or sql.startswith("SET TRANSACTION "):
                return lab.sql.execute(sql, params)
            # Keep the join, grouping, ranking, window counts and filters intact.
            # SQLite requires LIMIT before OFFSET and has no PostgreSQL row JSON.
            sql = sql.replace("=ANY(", " = ANY(").replace("to_jsonb(l)->>'updated_at'", "NULL")
            sql = sql.replace("DISTINCT (fl.user_id,fl.log_date)", "DISTINCT json_array(fl.user_id,fl.log_date)")
            if sql.endswith(" OFFSET %s") and " LIMIT " not in sql:
                sql = sql.removesuffix(" OFFSET %s") + " LIMIT -1 OFFSET %s"
            return run_sql(conn, sql, params or ())

        @contextmanager
        def cursor(*, name):
            assert name == "database_read"

            def start(sql, params):
                result = execute(sql, params)
                wrapper.description = [SimpleNamespace(name=c[0]) for c in result.description]
                wrapper.fetchmany = result.fetchmany

            wrapper = SimpleNamespace(execute=start)
            yield wrapper

        transport = SimpleNamespace(execute=execute, cursor=cursor, rollback=conn.rollback)
        lab.connect = Mock(side_effect=lambda *_: nullcontext(transport))
        monkeypatch.setattr("agentbridge.database.sources.connect", lab.connect)
        yield lab


@pytest.mark.parametrize(("group", "both", "current", "baseline"), [
    ("person", 17, 203, 204), ("department", 10, 11, 12), ("project", None, 2, 3),
])
def test_q03_grouped_comparison_includes_unassigned_and_one_sided_groups(windows, group, both, current, baseline):
    result = windows.run(STATS, dict(WINDOW, **BASELINE, group_by=group))["result"]
    rows = result["rows"]
    assert result["truncated"] is False
    assert [(r["group_id"], r["baseline_registered_hours"], r["current_registered_hours"], r["hours_delta"])
            for r in rows] == [(current, 0, 8, 8), (both, 2, 6.5, 4.5), (baseline, 5, 0, -5)]
    assert [r["hours_change_percent"] for r in rows] == [None, 225, -100]
    assert [r["log_count_delta"] for r in rows] == [1, 0, -1]
    assert [r["person_days_delta"] for r in rows] == [1, 0, -1]
    assert sum(r["baseline_registered_hours"] for r in rows) == 7
    assert sum(r["current_registered_hours"] for r in rows) == 14.5


def test_q04_schema_last_column_is_reachable_without_revealing_other_tables(windows):
    first = windows.run(SCHEMA, {})["result"]
    assert first["total_columns"] == 205 and first["returned_columns"] == first["next_offset"] == 200
    assert first["truncated"] and first["offset"] == 0
    last = windows.run(SCHEMA, {"offset": first["next_offset"]})["result"]
    assert last["total_columns"] == 205 and last["returned_columns"] == 5 and last["offset"] == 200
    assert not last["truncated"] and last["next_offset"] is None
    rows = first["rows"] + last["rows"]
    assert len(rows) == len({(r["table_name"], r["column_name"]) for r in rows}) == 205
    assert "total_columns" not in first["columns"]
    assert all("total_columns" not in row and row["table_name"] != "excluded" for row in rows)
    assert rows[-1]["column_name"] == "extra182"


def test_q04_people_coverage_pages_and_top_one_have_different_semantics(windows):
    first = windows.run(STATS, COVERAGE)["result"]
    assert first["coverage"] == "page" and first["truncated"]
    assert first["total_people"] == 202 and first["returned_people"] == first["next_offset"] == 200
    assert first["resolved_department_scope"]["root_ids"] == ["10"]
    last = windows.run(STATS, dict(COVERAGE, offset=first["next_offset"]))["result"]
    assert last["coverage"] == "page" and not last["truncated"] and last["next_offset"] is None
    assert last["total_people"] == 202 and last["returned_people"] == 2 and last["offset"] == 200
    rows = first["rows"] + last["rows"]
    assert sorted(r["group_id"] for r in rows) == list(range(1, 203))
    assert sum(r["log_count"] == 0 for r in rows) == 201
    ranked = windows.run(STATS, dict(COVERAGE, top_n=1, sort_by="registered_hours"))["result"]
    assert ranked["coverage"] == "top_n" and ranked["top_n"] == ranked["returned_people"] == 1
    assert ranked["total_people"] == 202 and ranked["next_offset"] is None and not ranked["truncated"]
    assert [r["group_id"] for r in ranked["rows"]] == [17]


def test_q04_original_comments_reach_last_item_in_stable_order(windows):
    first = windows.db.read_original(SUBJECT, SID, "1")
    assert first["comments_visible"] and len(first["comments"]) == first["next_comment_offset"] == 200
    last = windows.db.read_original(SUBJECT, SID, "1", comment_offset=first["next_comment_offset"])
    assert last["revision"] == first["revision"] and last["next_comment_offset"] is None
    assert [row["text"] for row in last["comments"]] == ["评论201"]
    assert [r["id"] for r in first["comments"] + last["comments"]] == [str(i) for i in range(1, 202)]
    windows.grant(QUERY)
    hidden = windows.db.read_original(SUBJECT, SID, "1")
    assert not hidden["comments_visible"] and hidden["comments"] == [] and hidden["next_comment_offset"] is None


def test_invalid_offsets_are_rejected_before_connecting(windows):
    for offset in (-1, 2**31, 0.5, "1", True, None):
        for cap, args in ((SCHEMA, {}), (STATS, COVERAGE)):
            with pytest.raises(DatabaseRejected, match="INVALID_DATABASE_ARGUMENTS"):
                windows.db.execute(SUBJECT, cap, dict(args, offset=offset), SID)
        with pytest.raises(DatabaseRejected, match="INVALID_DATABASE_ARGUMENTS"):
            windows.db.read_original(SUBJECT, SID, "1", comment_offset=offset)
    for args in (dict(COVERAGE, top_n=1), dict(WINDOW, group_by="person"), dict(WINDOW, **BASELINE, group_by="project")):
        with pytest.raises(DatabaseRejected, match="INVALID_DATABASE_ARGUMENTS"):
            windows.db.execute(SUBJECT, STATS, dict(args, offset=0), SID)
    windows.connect.assert_not_called()


def test_comment_presence_and_absence_require_source_specific_permission_before_connecting(windows):
    configured_source(windows.home, "other", name="另一日志库")
    windows.grant(COMMENT, sid="other")
    windows.grant(QUERY, STATS, CONTENT)
    for cap in (QUERY, STATS, CONTENT):
        for flag in (True, False):
            args = dict(WINDOW, has_comments=flag)
            with pytest.raises(DatabaseRejected, match="DATABASE_CAPABILITY_DENIED"):
                windows.db.execute(SUBJECT, cap, args, SID)
            assert windows.run(cap, args, source_id=SID)["code"] == "DATABASE_CAPABILITY_DENIED"
    windows.connect.assert_not_called()
