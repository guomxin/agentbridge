"""Database scope follows every generation that saw a protected result."""
from contextlib import closing
import json
import os
import sqlite3

import pytest

from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core.store_transactions import store_transaction
from tests.database_fixtures import configured_source
from tests.support.native_tool_scenarios import OWNER
from tests.test_native_cross_endpoint import _checked, _finish, _step, conversation  # noqa: F401
from tests.test_native_database_exploration import CATALOG, EXECUTE, FREE, PROMPT, SCHEMA
from tests.test_native_database_tools import SID, STATS, WINDOW, _Logs
from tests.test_native_read_routes import _setup_sql, _sql
from tests.test_native_six_endpoints import _hash


@pytest.fixture
def history(conversation, monkeypatch):
    service, start, visible = conversation
    db = _setup_sql(service, monkeypatch)
    db.grants.set(OWNER, [SCHEMA, FREE, STATS], source_id=SID)
    with closing(sqlite3.connect(":memory:")) as connection:
        fixture = _Logs(connection)
        monkeypatch.setattr("agentbridge.database.sources.connect", fixture.connect)
        yield db, start, visible


def _disable_sql(monkeypatch):
    routes = json.loads(os.environ[catalog.ROUTES])
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(r, freeSql=False) for r in routes]))


def test_catalog_scope_includes_sources_only_visible_through_free_sql(history, monkeypatch):
    db, start, visible = history
    label = "蓝桉分析库"
    configured_source(db.home, "free_only", name=label)
    db.grants.set(OWNER, [FREE], source_id="free_only")
    op, reply = start("openclaw-web", "列出授权数据库")
    reply, listing = _step(op, reply, CATALOG, {})
    assert label in {s["name"] for s in listing["sources"]}
    _finish(op, reply, label)
    _disable_sql(monkeypatch)
    assert label in visible()
    new, opened = start("pi-telegram", "继续列出数据库")
    assert opened["toolSession"]["history"] == []
    opened, restricted = _step(new, opened, CATALOG, {})
    assert [s["source_id"] for s in restricted["sources"]] == [SID]
    _finish(new, opened, "当前可查合成日志库。")
    db.grants.set(OWNER, [], source_id="free_only")
    assert label not in visible()
    assert not op("deliver", answerHash=_hash(label)).get("allowed")


def test_late_listing_cannot_bind_newer_grants(history, monkeypatch):
    db, start, visible = history
    configured_source(db.home, "free_only", name="蓝桉分析库")
    db.grants.set(OWNER, [FREE], source_id="free_only")
    op, opened = start("openclaw-web", "列出授权数据库")
    execute = catalog.execute
    received = []

    def revoke_after_read(*args, **kwargs):
        result = execute(*args, **kwargs)
        received.extend(s["source_id"] for s in result["result"]["sources"])
        # The other source still provides the same overall function names and schema.
        db.grants.set(OWNER, [], source_id="free_only")
        return result

    monkeypatch.setattr(catalog, "execute", revoke_after_read)
    call = dict(key=CATALOG, args={}, callId="listing", nativeId="listing")
    reply = op("toolStep", **_checked(op, opened), batchId="catalog", calls=[call])
    assert set(received) == {"free_only", SID}
    assert reply["mode"] == "stop" and "toolSession" not in reply
    assert "蓝桉分析库" not in str(visible())


@pytest.mark.parametrize("lookup", ["template", "source"])
def test_disabling_free_sql_keeps_independent_template_results(history, monkeypatch, lookup):
    db, start, visible = history
    if lookup == "source":
        db.grants.set(OWNER, [STATS], source_id=SID)
        configured_source(db.home, "free_only", name="蓝桉分析库")
        db.grants.set(OWNER, [FREE], source_id="free_only")
    op, reply = start("nanobot-web", "查合成日志库项目工时前十")
    args = dict(source_id=SID, capability=STATS)
    if lookup == "template":
        reply, detail = _step(op, reply, CATALOG, args)
        assert detail["capability"]["name"] == STATS
    else:
        reply, detail = _step(op, reply, CATALOG, dict(source_id=SID))
        source, = detail["sources"]
        assert [cap["name"] for cap in source["capabilities"]] == [STATS]
    reply, result = _step(op, reply, EXECUTE, dict(args, arguments=dict(**WINDOW, group_by="project_hours_top10")))
    assert result["rows"][0]["registered_hours"] == 12.5
    answer = "项目甲登记 12.5 小时。"
    _finish(op, reply, answer)
    _disable_sql(monkeypatch)
    new, opened = start("pi-web", "前一个项目的工时是多少？")
    assert opened["toolSession"]["history"][-1]["answer"] == answer
    _finish(new, opened, "甲为 12.5 小时。")
    assert answer in visible()


@pytest.mark.parametrize("change", ["route", "grant", "lost_provenance", "lost_both"])
def test_free_sql_derivations_require_all_original_receipts(history, conversation, monkeypatch, change):
    db, start, visible = history
    first, original = start("openclaw-web", PROMPT)
    original, result = _step(first, original, EXECUTE, _sql())
    assert sum(r["total"] for r in result["rows"]) == 14.5
    answer = "研发 6.5 小时，运维 8 小时。"
    _finish(first, original, answer)
    second, derived = start("nanobot-telegram", "请相加")
    assert derived["toolSession"]["history"][-1]["answer"] == answer
    total = "登记合计 14.5 小时。"
    _finish(second, derived, total)
    third, summary = start("pi-web", "再改短些")
    assert summary["toolSession"]["history"][-1]["answer"] == total
    short = "共 14.5 小时。"
    _finish(third, summary, short)
    assert {answer, total, short} <= set(visible())

    if change == "grant":
        db.grants.set(OWNER, [SCHEMA, STATS], source_id=SID)
        assert visible() == []
        db.grants.set(OWNER, [SCHEMA, FREE, STATS], source_id=SID)
        assert visible() == []
    else:
        _disable_sql(monkeypatch)
        if change == "route":
            # A rollout switch limits new model inputs, not the owner's authorized history.
            assert {answer, total, short} <= set(visible())
        else:
            with store_transaction(conversation[0].workspace) as conn:
                pair = (derived["turnId"], original["turnId"])
                conn.execute("DELETE FROM conversation_provenance WHERE turn=? AND source=?", pair)
                if change == "lost_both":
                    conn.execute("DELETE FROM conversation_dependencies WHERE turn=? AND source=?", pair)
            assert answer in visible() and total not in visible() and short not in visible()
    if change != "route":
        for op, text in ((second, total), (third, short)):
            assert not op("deliver", answerHash=_hash(text)).get("allowed")
    new, opened = start("pi-telegram", "继续数据库分析")
    assert opened["toolSession"]["history"] == []
    _finish(new, opened, "请明确新的查询条件。")


def test_native_empty_day_then_change_person_and_request_comments(history, monkeypatch):
    from agentbridge.core import conversation_skills as skills
    from tests.test_native_database_tools import QUERY, COMMENT

    db, start, _ = history
    db.grants.set(OWNER, [QUERY, COMMENT], source_id=SID)
    rules = json.loads(os.environ[catalog.ROUTES])
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(r, autonomy=True) for r in rules]))

    def forbidden(*args, **kwargs):
        pytest.fail("shared log query entered the old skill dispatcher")

    monkeypatch.setattr(skills, "resolve", forbidden)
    monkeypatch.setattr(skills.log_followups, "resolve", forbidden)
    monkeypatch.setattr(skills, "read_logs", forbidden)
    op, view = start("pi-web", "找 16 号 8 月 31 日的日志，空的往前看一天。")
    query = dict(source_id=SID, capability=QUERY)
    empty = dict(start_date="2026-08-31", end_date_exclusive="2026-09-01", user_id="16")
    view, first = _step(op, view, EXECUTE, dict(query, arguments=empty))
    assert not first["rows"]
    view, earlier = _step(op, view, EXECUTE, dict(query, arguments=dict(WINDOW, user_id="16")))
    assert {item["user_id"] for item in earlier["rows"]} == {16}
    _finish(op, view, "31 日没有记录，30 日有。")
    op, view = start("nanobot-telegram", "换成 17 号的，还是 30 日，加上当天的评论。")
    assert view["toolSession"]["history"][-1]["answer"] == "31 日没有记录，30 日有。"
    view, changed = _step(op, view, EXECUTE, dict(query, arguments=dict(WINDOW, user_id="17")))
    assert {item["user_id"] for item in changed["rows"]} == {17}
    assert "需跟进" not in str(changed)
    view, comments = _step(op, view, EXECUTE, dict(source_id=SID, capability=COMMENT, arguments=WINDOW))
    assert comments["rows"][0]["id"] == 51 and "需跟进" in str(comments)
    _finish(op, view, "30 日有记录，当天评论中有“需跟进”。")
