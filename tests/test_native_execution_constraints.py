"""Metamorphic checks on accepted turns and the actual outbound argument sets."""
from datetime import datetime

import pytest

from agentbridge.core import conversation_tool_oa as oa
from tests.test_native_context_decisions import client


@pytest.mark.parametrize("prompt", [
    "查 OA 已办，不看详情。查语雀安装手册正文。",
    "查语雀安装手册正文；查 OA 已办，不看详情。",
    "查 OA 已办，不读详情。另查语雀《安装手册》正文。",
])
def test_soft_listing_requests_keep_the_authorized_catalog(client, prompt):
    names = {t["name"] for t in client.open(prompt)["toolSession"]["tools"]}
    assert {"oa_workflow_done_list", "yuque_document_read"} <= names
    assert {"oa_workflow_detail_get", "smartlight_alarm_list", "search_context"} <= names


@pytest.mark.parametrize("restriction", ["不读正文", "不查详情", "不看全文"])
def test_an_unrelated_body_restriction_does_not_override_the_argument(client, monkeypatch, restriction):
    sent = []

    def invoke(**kw):
        sent.append((kw["capability_name"], kw["arguments"]))
        return dict(status="succeeded", result=dict(document=dict(id=29), content="核对结果"))

    monkeypatch.setattr(client.service, "invoke", invoke)
    session = client.open(f"查 OA 已办，{restriction}。查语雀文档 29 正文。")["toolSession"]
    assert "oa_workflow_detail_get" in {t["name"] for t in session["tools"]}
    actual, = client.call(("yuque_document_read", {"document": "29"}))
    assert actual["result"]["content"] == "核对结果"
    assert sent == [("yuque.document.read", {"document": "29"})]


@pytest.mark.parametrize("title", ["安装手册", "《安装手册》", "《安装手册，不查照明，查 OA》"])
def test_title_is_not_a_request_or_veto(client, title):
    prompt = "不要查 OA，查智慧照明告警，查语雀" + title
    names = {t["name"] for t in client.open(prompt)["toolSession"]["tools"]}
    assert {"smartlight_alarm_list", "yuque_document_search", "oa_workflow_detail_get"} <= names
    assert "resolve_object" not in names


@pytest.mark.parametrize("extra", ["", "，不查 OA", "。不要查询泰华。"])
def test_natural_search_parameters_survive_unrelated_opt_out(client, monkeypatch, extra):
    sent = []

    def invoke(**kw):
        name, args = kw["capability_name"], kw["arguments"]
        sent.append((name, args))
        if name == "smartlight.rtu.status.list":
            result = dict(page=1, size=1, items=[dict(id=17, model="MX17", code="RT17")])
        else:
            assert name == "yuque.document.search"
            result = dict(items=[])
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(client.service, "invoke", invoke)
    client.open("查智慧照明 RTU 型号，按型号去语雀设备库查安装要求" + extra)
    source, = client.call(("smartlight_rtu_status_list", {}))
    model = source["result"]["items"][0]["model"]
    key = "yuque_document_search"
    args = dict(query=f"{model} 安装", book="设备库", document_type="doc", page=2)
    good, bad, override, derived = client.call(
        (key, args), (key, dict(args, terms="未提供的词")), (key, dict(args, options={"query": "替换"})),
        (key, dict(query="未提供的词", book=model)))
    assert good["status"] == derived["status"] == "succeeded"
    assert not bad["executed"] and not override["executed"]
    assert sent == [("smartlight.rtu.status.list", {}),
                    ("yuque.document.search", args), ("yuque.document.search", dict(query="未提供的词", book="MX17"))]


@pytest.mark.parametrize("before", ["", "查上月泰华日志，另", "只查上月泰华日志。", "查语雀《只查昨天已办》。"])
def test_oa_empty_args_never_inherit_a_different_period(before):
    row = dict(prompt=before + "查 OA 已办，不限日期", created=datetime.fromisoformat(
        "2026-12-27T09:00:00+08:00").timestamp())
    assert oa._arguments(row, {"route": {"autonomy": True}}, "oa_workflow_done_list", {}) == {}


def test_refresh_is_per_call_and_not_sent_downstream(client, monkeypatch):
    calls = []

    def invoke(**kw):
        calls.append(kw["arguments"])
        return dict(status="succeeded", result=dict(items=[dict(deviceCode=f"D{len(calls)}")]))

    monkeypatch.setattr(client.service, "invoke", invoke)
    key = "smartlight_alarm_list"
    client.open("再查智慧照明告警，并刷新其中一项")
    first, = client.call((key, {}))
    reuse, update, invalid = client.call((key, {}), (key, dict(refresh=True)), (key, dict(refresh="true")))
    assert reuse["resultRef"] == first["resultRef"] != update["resultRef"]
    assert invalid["executed"] is False and calls == [{}, {}]
    assert client.reply["toolSession"]["groups"][-1]["calls"][1]["args"] == dict(refresh=True)
    again, = client.call((key, {}))
    assert again["resultRef"] == update["resultRef"] and len(calls) == 2


@pytest.mark.parametrize("refresh_first", [False, True])
def test_identical_refresh_does_not_rebind_an_existing_version(client, monkeypatch, refresh_first):
    from tests.support.native_tool_scenarios import OWNER

    sessions = client.service.sessions
    active = sessions.get_or_create(user_subject=OWNER, system_id="smartlight", expected_principal_ref=OWNER)
    sessions.activate(active["session_id"], observed_principal_ref=OWNER)
    calls = []

    def invoke(**kw):
        calls.append(kw["arguments"])
        return dict(status="succeeded", result=dict(items=[dict(deviceCode="D1")]))

    monkeypatch.setattr(client.service, "invoke", invoke)
    client.open("核实告警，再刷新并对照。")
    key = "smartlight_alarm_list"
    first, = client.call((key, {}))
    batch = [(key, dict(refresh=True)), (key, {})]
    pair = client.call(*(batch if refresh_first else reversed(batch)))
    fresh, cached = pair if refresh_first else reversed(pair)
    assert cached["resultRef"] == first["resultRef"] != fresh["resultRef"]
    again, = client.call((key, {}))
    assert again["resultRef"] == fresh["resultRef"] and calls == [{}, {}]
    index, = client.call(("list_results", {}))
    assert [(i["resultRef"], i["version"]) for i in index["result"]["items"]] == [
        (first["resultRef"], 1), (fresh["resultRef"], 2)]
    assert len(client.rows("SELECT version FROM conversation_result_versions")) == 2


def test_local_join_can_keep_three_sources():
    import json
    from agentbridge.core import conversation_tool_analysis as analysis
    state = {"refs": {i: json.dumps({"rows": [{"id": "shared", "name": i}]}) for i in "abc"}}
    args = dict(resultRef="a", rightRef="b", leftKey="id", rightKey="id", join="inner")
    state["refs"]["ab"] = json.dumps(analysis.execute(state, args))
    output = analysis.execute(state, dict(args, resultRef="ab", leftKey="right.id", rightRef="c"))["result"]
    assert output["counts"]["rightPrefix"] == "right2."
    row, = output["rows"]
    assert (row["name"], row["right.name"], row["right2.name"]) == ("a", "b", "c")


def test_discovery_paging_is_stable_and_measured_in_bytes(client):
    from agentbridge.core.conversation_tool_catalog import encode
    client.open("有哪些可以用来查证的工具")
    next_args, entries = {}, []
    while True:
        page, = client.call(("discover", next_args))
        assert len(encode(page)) <= 4096
        entries.extend(item["name"] for item in page["items"])
        if "nextOffset" not in page:
            break
        assert page["nextOffset"] == len(entries)
        next_args = dict(offset=page["nextOffset"])
    assert entries == sorted(set(entries))
    assert len(entries) > 30 and "yuque_document_search" in entries


def test_exact_continuation_never_advertises_cache_controls():
    from agentbridge.core import conversation_tool_catalog as catalog
    from agentbridge.core.conversation_tool_scope import refresh_schema
    key = "smartlight_alarm_list"
    state = dict(index={key: refresh_schema(catalog._tool(key, "告警"))},
                 route=dict(autonomy=True), analysisTools=[key], private={})
    assert "refresh" not in catalog.visible(state)[key]["parameters"]["properties"]
    assert "refresh" in state["index"][key]["parameters"]["properties"]
