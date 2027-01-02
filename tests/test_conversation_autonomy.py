"""Synthetic rollout and bounded offline analysis checks, with no downstream access."""
from itertools import product
import json

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_analysis as calc


def _routes():
    return [dict(host=host, instance="first", version="v", channel=channel, protocol="responses",
                 mode="nativeStep", model="test", oa=True, smartlight=True, navigation=True)
            for host, channel in product(("openclaw", "nanobot", "pi"), ("web", "telegram"))]


def _select(subject, r):
    host = {v: r[k] for k, v in catalog.MAPPING.items()}
    return catalog.select(dict(subject=subject, channel=r["channel"]), host, 1, {k: r[k] for k in catalog.ROUTE_KEYS})


def test_two_subjects_share_compatibility_not_identity(monkeypatch):
    rows = _routes()
    config = dict(version=2, subjects=["first", "second"], routes=rows)
    monkeypatch.setenv(catalog.ROUTES, json.dumps(config))
    for r in rows:
        a, b = (_select(subject, r) for subject in config["subjects"])
        assert a == dict(r, subject="first", autonomy=True)
        assert b == dict(r, subject="second", autonomy=True)
        assert not _select("third", r) and not _select("first", dict(r, version="obsolete"))
        previous = catalog.digest(dict(r, subject="first"))
        assert catalog.matches_prior_route(a, previous)
        assert not catalog.matches_prior_route(b, previous)
        assert not catalog.matches_prior_route({**a, "oa": False}, previous)
        assert not catalog.matches_prior_route(a, catalog.digest(b))
    monkeypatch.setenv(catalog.ROUTES, json.dumps(dict(config, subjects="registered")))
    assert _select("third", rows[0])["subject"] == "third"
    assert not _select("", rows[0])


@pytest.mark.parametrize("bad", [None, True, [], [1], ["first", "first"], "*", {"items": ["first"]}])
def test_invalid_rollout_never_widens(monkeypatch, bad):
    rows = _routes()
    config = dict(version=2, subjects=bad, routes=rows)
    monkeypatch.setenv(catalog.ROUTES, json.dumps(config))
    assert not _select("first", rows[0])


def test_shared_duplicate_malformed_and_mixed_rules(monkeypatch):
    routes = _routes()
    r = routes[0]
    for change in (r, dict(r, subject="other"), dict(r, unknown=True), dict(r, freeSql=True), dict(r, model=[])):
        monkeypatch.setenv(catalog.ROUTES, json.dumps(dict(version=2, subjects=["first"], routes=routes + [change])))
        assert not _select("first", r)
    other = dict(r, model="alternate", oa=False)
    monkeypatch.setenv(catalog.ROUTES, json.dumps(dict(version=2, subjects=["first"], routes=routes + [other])))
    assert _select("first", r)["oa"] and not _select("first", other)["oa"]


def _state(items, rows=(), **flags):
    return {"refs": {key: json.dumps(dict(status="succeeded", result=result))
                     for key, result in (("a", dict(items=items, **flags)), ("b", dict(rows=rows)))}}


def test_x16_many_to_many_nulls_unmatched_and_partial_inputs():
    state = _state([{"id": 7}, {"id": 7}, {"id": "7"}, {}, {"id": "z"}],
                   [{"key": 7} for _ in range(3)] + [{"key": None}, {"key": "y"}], truncated=True)
    args = dict(resultRef="a", rightRef="b", leftKey="id", rightKey="key", join="left")
    output = calc.execute(state, args)["result"]
    assert output["coverage"] == "partial" and len(output["rows"]) == 9
    assert output["counts"]["manyToManyKeys"] == 1
    assert output["counts"]["unmatchedLeft"] == 3 and output["counts"]["unmatchedRight"] == 2
    assert calc.execute(state, dict(args, join="unmatched"))["result"]["rows"] == [{"id": "7"}, {}, {"id": "z"}]
    assert calc.execute(state, dict(args, join="inner", distinct=["id"]))["result"]["rows"] == [
        {"id": 7, "right.key": 7}]


def test_local_rollups_projection_and_input_immutability():
    state = _state([dict(at="2026-12-12", n=8, h=60), dict(at="2026-12-15", n=9, h=15),
                    dict(at="2026-12-16", n=3, h=None), dict(at="2026-11-01", n=4, h=None)])
    before = json.dumps(state)
    result = calc.execute(state, dict(resultRef="a", field="h", scale=2, dateField="at", period="month",
                                      filterField="n", filterOp="gt", filterValue="3", groupBy=["period"],
                                      aggregate="sum", sortBy="period", descending=True,
                                      fields=["period", "sum", "nullCount"]))["result"]
    assert result["rows"] == [dict(period="2026-12", sum=150, nullCount=0),
                              dict(period="2026-11", sum=None, nullCount=1)]
    assert json.dumps(state) == before and result["coverage"] == "input_rows_only"
    assert calc.execute(_state([]), dict(resultRef="a", aggregate="count"))["result"]["rows"] == [{"count": 0}]


@pytest.mark.parametrize("args", [dict(rightRef="b"), dict(fields=["unknown"]), dict(resultRef="invalid"),
                                  dict(scale=True), dict(scale=2, field="no"), dict(aggregate="invented"),
                                  dict(collection="unknown"), dict(distinct=[{}]), dict(sortBy="nested"),
                                  dict(filterOp="contains"), dict(aggregate="sum", field="id")])
def test_no_silent_unknown_columns_or_invalid_parameters(args):
    with pytest.raises(ValueError):
        calc.execute(_state([{"id": "unknown", "nested": []}]), {"resultRef": "a", **args})


def test_local_join_limited_before_constructing_large_output():
    rows = [dict(id="x")] * 50
    with pytest.raises(ValueError):
        calc.execute(_state(rows, rows), dict(resultRef="a", rightRef="b", leftKey="id", rightKey="id", join="inner"))


def test_compiler_preview_without_creation(tmp_path, monkeypatch):
    from agentbridge.core import conversation_tool_plans as plans
    from tests.test_native_tool_protocol import Host
    from tests.support.skill_three_host_scenarios import DAY
    from tests.support.native_tool_scenarios import workspace
    from agentbridge.core.conversation_worklog import proposal_for
    with workspace(tmp_path) as lab:
        c = Host(lab, monkeypatch)
        c.rule.update(autonomy=True, oa=True, plans=True)
        monkeypatch.setenv(catalog.ROUTES, json.dumps([c.rule]))
        c.open("帮我拟个汇总已办的任务计划，先不要启动")
        keys = {t["name"] for t in c.reply["toolSession"]["tools"]}
        assert plans.PREPARE not in keys
        if plans.PREVIEW not in keys:
            c.call(("describe", {"keys": [plans.PREVIEW, plans.CATALOG]}))
        summary, = c.call((plans.CATALOG, {}))
        if "text" in summary:
            summary = json.loads(summary["text"])
        proposal = proposal_for(dict(profile="preview", collections=["done"], log_date=DAY))
        proposal["expected_revision"] = summary["result"]["catalogRevision"]
        proposal["schema_version"] = proposal.pop("schemaVersion")
        preview, = c.call((plans.PREVIEW, proposal))
        assert preview["result"]["compiled"] and not preview["result"]["started"]
        c.finish("本轮只预览。")
        events = json.loads(c.rows("SELECT json_extract(options,'$.toolChoices') AS choices "
                                   "FROM conversation_turn_contexts WHERE json_type(options,'$.toolChoices') IS NOT NULL")[0]["choices"])
        assert events[-2]["chosen"] == [plans.PREVIEW] and events[-2]["authority"] == "model_choice"
        assert events[-1]["answer"] == "model" and events[-1]["chosen"] == []
        assert "只预览" not in json.dumps(events, ensure_ascii=False)
        assert not c.rows("SELECT * FROM task_plans")
        assert not c.rows("SELECT * FROM operations")


def test_actions_only_chain_the_exact_authorized_revision(tmp_path, monkeypatch):
    from agentbridge.core import conversation_tool_authoring as author
    from agentbridge.workspace.stores import WorkspaceConflictError
    from tests.support.native_tool_scenarios import workspace, OWNER
    from tests.support.web_items import present, post
    from tests.test_native_authoring import PROPOSAL, seed
    from tests.test_native_tool_protocol import Host

    with workspace(tmp_path, grants=[]) as lab:
        client = Host(lab, monkeypatch)
        client.rule.update(autonomy=True, authoring=True, authoringManage=True)
        monkeypatch.setenv(catalog.ROUTES, json.dumps([client.rule]))
        draft = seed(client)
        monkeypatch.setattr(client.service.skill_authoring.workbench, "_bound_completion",
                            lambda *_: pytest.fail("stale action must never execute"))
        client.open("请试用助手草稿“汇总演练”，再进行评测")
        sample = dict(profile="use", prompt="合成输入")
        trial, = client.call((author.SAMPLE, dict(draft, **sample)))
        evaluation, = client.call((author.EVALUATE, dict(draft, cases=[dict(sample, contains=["合成"])])))
        assert trial["status"] == evaluation["status"] == "confirmation_required"
        client.finish("两项操作需要分别确认。")
        (_, first), (_, second) = present(client.service, OWNER)
        client.service.skill_authoring.save(OWNER, **draft, request_key="fixture:update",
                                            proposal=dict(PROPOSAL, instructions="改为仅汇总已核验数字。"))
        for body in (first, second):
            with pytest.raises(WorkspaceConflictError):
                post(client.service, OWNER, body, decision="confirm")
        assert not client.rows("SELECT * FROM conversation_effects")
        assert not client.rows("SELECT * FROM skill_jobs")


def test_watch_ordinals_follow_presented_order_not_retrieval_order():
    from agentbridge.core import conversation_tool_resume as resume, conversation_tool_watches as watch

    rows = {"ref1": {"title": "现场核验", "watch_id": "a"}, "ref2": {"title": "现场核验", "watch_id": "b"}}
    state = dict(private=dict(resume=dict(oa=dict(watches=rows))), route={"autonomy": True})
    receipt = dict(positions=[2, 1], rowRefs=["ref2", "ref1"])
    assert resume._positions(receipt, rows) == {"ref2": 1, "ref1": 2}
    summaries = [watch.summary(state, dict(watchRef=ref, action="stop")) for ref in rows]
    assert summaries[0]["关注核对码"] != summaries[1]["关注核对码"]
    for refs in (["ref1", "ref1"], ["ref1"], ["ref1", "other"]):
        assert not resume._positions(dict(receipt, rowRefs=refs), rows)
    assert not resume._positions(dict(answer="1. 《现场核验》"), rows)
