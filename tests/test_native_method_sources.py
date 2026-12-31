"""Authenticated source selection with signed display order, real DB policy and in-memory data."""
from contextlib import closing
import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

from agentbridge.core import conversation_skills as skills, conversation_tool_catalog as catalog
from agentbridge.database.independent import IndependentDatabase
from tests.database_fixtures import configured_source
from tests.support.native_display import direct
from tests.support.native_tool_scenarios import OWNER
from tests.test_native_cross_endpoint import conversation, _checked, _finish, _step
from tests.test_native_database_tools import _Logs, WINDOW, QUERY, DIRECTORY, COMMENT, SID
from tests.test_native_multisource import _group

MODES = [("log-review", "review"), ("issue-tracking", "track"), ("similar-cases", "search")]
QUESTION = "分析 2026-08-30 人员编号 17 的联调日志，先让我选择来源。"


@pytest.fixture
def sources(conversation, monkeypatch):
    service, start, _ = conversation
    config = "user:" + OWNER
    service.skills.save(config, {key: dict(profiles=[mode]) for key, mode in MODES},
                        expected_revision=service.skills.config(config)["revision"], actor=OWNER, reason="合成联查")
    grants = IndependentDatabase(service.home).grants
    for sid, name in (("alpha", "甲库"), (SID, "乙库")):
        configured_source(service.home, sid, name=name)
        grants.set(OWNER, [DIRECTORY, QUERY, COMMENT], source_id=sid)
    routes = [dict(r, autonomy=True, links=True, database=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    with closing(sqlite3.connect(":memory:")) as db:
        logs = _Logs(db)
        monkeypatch.setattr("agentbridge.database.sources.connect", logs.connect)
        yield SimpleNamespace(service=service, start=start, grants=grants, sql=logs)


@pytest.mark.parametrize("sid,profile", MODES)
def test_method_source_choice_then_query_same_question(sources, sid, profile):
    op, view = sources.start("pi-web", QUESTION)
    lookup = dict(kind="method", query=sid, profile=profile)
    view, (need,) = _group(op, view, ("search_context", lookup))
    assert need["status"] == "needs_source", need
    answer = direct(sources, op, view, catalog.DETAIL, dict(skill_id=sid, profile=profile))
    assert answer.index("甲库") < answer.index("乙库") and not sources.sql.queries
    op, view = sources.start("nanobot-web", "选第二个，继续。")
    assert QUESTION in str(view["toolSession"]["history"])
    view, result = _step(op, view, "search_context", dict(kind="method", displayPosition=2))
    method, = result["items"]
    assert method["source_id"] == SID and method["id"] == sid and method["profile"] == profile
    assert method["content"] and QUERY in method["read_paths"] and not sources.sql.queries
    assert "不提供当前账号到库内人员的本人映射" in method["scope"]
    catalog_tool = next(t for t in view["toolSession"]["tools"] if t["name"] == "database_capabilities")
    assert "本人映射" in catalog_tool["description"]
    args = dict(source_id=method["source_id"], capability=QUERY, arguments=dict(WINDOW, user_id=17))
    view, result = _step(op, view, "database_execute", args)
    assert "完成联调" in str(result) and "需跟进" not in str(result)
    _finish(op, view, "完成联调。")


@pytest.mark.parametrize("sid,profile", MODES)
def test_order_from_display_wins_and_a_previous_grant_never_revives(sources, sid, profile):
    op, view = sources.start("pi-web", QUESTION)
    view, (result,) = _group(op, view, (catalog.DETAIL, dict(skill_id=sid, profile=profile)))
    answer = direct(sources, op, view, "read_result", dict(resultRef=result["resultRef"], positions=[2, 1]))
    assert answer.index("乙库") < answer.index("甲库")
    op, view = sources.start("nanobot-web", "还是第二个。")
    view, result = _step(op, view, "search_context", dict(kind="method", displayPosition=2))
    assert result["items"][0]["source_id"] == "alpha"
    lookup = dict(kind="method", query=sid, profile=profile, source_id=SID)
    view, result = _step(op, view, "search_context", lookup)
    assert result["items"][0]["source_id"] == SID
    proof = _checked(op, view)
    sources.grants.set(OWNER, [], source_id=SID)
    with pytest.raises(ValueError):
        skills.method_reference(sources.service, OWNER, "pi", "turn", sid, profile=profile, source_id=SID)
    sources.grants.set(OWNER, [DIRECTORY, QUERY, COMMENT], source_id=SID)
    assert op("check", **dict(proof, attempt=proof["attempt"] + 1))["mode"] == "stop"
    assert not sources.sql.queries


@pytest.mark.parametrize("sid,profile", MODES)
def test_configured_source_is_pinned_and_comments_need_a_separate_call(sources, sid, profile):
    store = sources.service.skills
    config = "user:" + OWNER
    store.save(config, {sid: dict(profiles=[profile], source_id=SID)},
               expected_revision=store.config(config)["revision"], actor=OWNER, reason="合成默认库")
    op, view = sources.start("pi-web", "核对这天的日志和评论")
    view, (found,) = _group(op, view, (catalog.CATALOG, dict(source_id=SID)))
    assert [s["source_id"] for s in found["items"][0]["sources"]] == [SID]
    view, result = _step(op, view, "search_context", dict(kind="method", query=sid, profile=profile))
    assert result["items"][0]["source_id"] == SID and not sources.sql.queries
    for wrong in [dict(source_id="alpha"), dict(version="wrong")]:
        with pytest.raises(ValueError):
            skills.method_reference(sources.service, OWNER, "pi", "turn", sid, profile=profile, **wrong)
    view, result = _step(op, view, "database_execute", dict(source_id=SID, capability=COMMENT, arguments=WINDOW))
    assert "需跟进" in str(result)
    _finish(op, view, "需跟进。")


@pytest.mark.parametrize("sid,profile", [("oa-pending", "single"), ("oa-pending", "batch"),
                                         ("oa-work-log", "preview"), ("oa-work-log", "fill")])
def test_reviewed_task_method_is_guidance_only(sources, sid, profile):
    store = sources.service.skills
    config = "user:" + OWNER
    store.save(config, {sid: dict(profiles=[profile])},
               expected_revision=store.config(config)["revision"], actor=OWNER, reason="合成只读方法")
    op, view = sources.start("pi-web", "仅了解助手的工作方式，随后继续普通提问。")
    view, result = _step(op, view, "search_context", dict(kind="method", query=sid, profile=profile))
    method, = result["items"]
    assert method["profile"] == profile and method["id"] == sid and method["content"]
    assert "本人映射" not in method["scope"]
    _finish(op, view, "已说明方法。")
    with sources.service.workspace._connect() as db:
        assert not db.execute("SELECT 1 FROM operations").fetchall()


@pytest.mark.parametrize("shown,extra", [(False, {}), (True, dict(source_id="alpha")),
                                          (True, dict(version="changed"))])
def test_cannot_pick_an_unseen_row_or_swap_its_identity(sources, shown, extra):
    sid, profile = MODES[0]
    op, view = sources.start("pi-web", QUESTION)
    direct(sources, op, view, catalog.DETAIL, dict(skill_id=sid, profile=profile), shown=shown)
    op, view = sources.start("nanobot-web", "选第二个")
    view, (result,) = _group(op, view, ("search_context", dict(kind="method", displayPosition=2, **extra)))
    assert result["status"] != "succeeded" and not sources.sql.queries


def test_choose_method_and_version_by_previous_display_order(sources):
    op, view = sources.start("pi-web", "列出已分配的方法。")
    view, (listed,) = _group(op, view, (catalog.CATALOG, {}))
    first = listed["items"][0]
    direct(sources, op, view, "read_result", dict(resultRef=listed["resultRef"], positions=[3, 1]))
    op, view = sources.start("nanobot-web", "用第二个，选择乙库。")
    view, result = _step(op, view, "search_context", dict(kind="method", displayPosition=2, source_id=SID))
    method, = result["items"]
    assert method["id"] == first["id"] and method["version"] == first["version"] and method["source_id"] == SID
    assert not sources.sql.queries
    _finish(op, view, "已核对方法。")


def test_resolved_method_does_not_scan_every_publication(sources, monkeypatch):
    sid, profile = MODES[0]
    monkeypatch.setattr(sources.service.skills, "all_items", lambda: pytest.fail("queried complete directory"))
    proof, method = skills.method_reference(sources.service, OWNER, "pi", "turn", sid, profile=profile, source_id=SID)
    assert method["source_id"] == SID and method["content"]
    with sources.service.skills._connect() as db:
        assert skills.revalidate(sources.service, OWNER, proof, db=db)
