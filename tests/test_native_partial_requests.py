"""Unresolvable actions should not remove unrelated, authorized reads."""
import json
import os
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core import conversation_tools as tools
from tests.support.native_tool_scenarios import OWNER
from tests.test_native_cross_endpoint import ENDS, _checked, _step, _finish, conversation


@pytest.mark.parametrize("end", ENDS)
def test_ambiguous_task_can_still_read_unrelated_data(conversation, monkeypatch, end):
    service, start, _ = conversation
    routes = json.loads(os.environ[catalog.ROUTES])
    for r in routes:
        assert r.pop("subject") == OWNER
        r.update(oa=True, smartlight=True, links=True, trustedPrepare=True, files=True)
    monkeypatch.setenv(catalog.ROUTES, json.dumps(dict(version=2, subjects=[OWNER], routes=routes)))
    calls = []

    def invoke(**request):
        calls.append(request["capability_name"])
        return dict(status="succeeded", result=dict(total=1, items=[dict(id=1, device="南区")]))
    monkeypatch.setattr(service, "invoke", invoke)
    prompt = "办理第2条待办，同时查一下智慧照明告警"
    op, opened = start(end, prompt, capture_open=True)
    view = opened["toolSession"]
    assert view["history"] == [] and view["prompt"] == prompt
    names = {t["name"] for t in view["tools"]}
    assert {"smartlight_alarm_list", "oa_workflow_detail_get", "search_context"} <= names
    assert any("prepare" in k for k in names)
    opened, result = _step(op, opened, "smartlight_alarm_list", {})
    assert len(result["items"]) == 1
    _finish(op, opened, "告警一条。未办理，请明确原清单。")
    assert calls == ["smartlight.alarm.list"]


def test_large_catalog_keeps_navigation_and_bounds_first_message():
    functions = [catalog._tool(k, "读取") for k in sorted(catalog.NAVIGATION)]
    functions += [catalog._tool(f"helper_{n}", "资料") for n in range(145)]
    view = dict(tools=functions, history=[], system="", prompt="查看资料")
    tools._initial_catalog(view, 88000)
    assert len(view["tools"]) == 128
    assert catalog.NAVIGATION <= {t["name"] for t in view["tools"]}
    assert "discover" in view["system"] and len(functions) == 148
    assert "helper_144" in view["system"]


@pytest.mark.parametrize("budget", [64000, 88000, 120000])
def test_catalog_paging_counts_notice_and_optional_index_against_headroom(budget):
    functions = [catalog._tool(k, "读取") for k in sorted(catalog.NAVIGATION)]
    functions += [catalog._tool(f"extra_lookup_{n}", "读取记录" * 40) for n in range(175)]
    view = dict(tools=functions, history=[], groups=[], system="工作说明" * 180, prompt="查一条记录")
    tools._initial_catalog(view, budget)
    assert catalog.NAVIGATION <= {t["name"] for t in view["tools"]}
    assert "discover" in view["system"]
    assert len(catalog.encode(view)) + tools.WORK_RESERVE <= budget
    if budget == 120000:
        assert "extra_lookup_174" in view["system"]


def test_full_native_catalog_roundtrips_through_openclaw(conversation, monkeypatch):
    """One malformed schema can prevent the host from starting even an unrelated task."""
    from pathlib import Path
    import shutil
    import subprocess
    from tests.test_native_parity import (
        _bind_tasks, base, grant_permissions, PERMISSIONS, IndependentDatabase, CAPABILITIES,
    )
    node = shutil.which("node")
    if not node:
        pytest.skip("OpenClaw projection needs Node.js")
    service, start, _ = conversation
    routes = json.loads(os.environ[catalog.ROUTES])
    for r in routes:
        assert r.pop("subject") == OWNER
        r.update(dict.fromkeys(catalog.SWITCHES, True))
    monkeypatch.setenv(catalog.ROUTES, json.dumps(dict(version=2, subjects=[OWNER], routes=routes)))
    with base.scenario(service, OWNER, expanded=True) as lab:
        lab.select({})
        grant_permissions(service.user_grants, OWNER, PERMISSIONS)
        IndependentDatabase(service.home).grants.set(OWNER, list(CAPABILITIES), source_id=base.SOURCE)
        _bind_tasks(service, monkeypatch)
        op, opened = start("openclaw-web", "分别查一下 OA 通讯录和智慧照明 RTU 状态", capture_open=True)
        first = opened["toolSession"]
        names = {t["name"] for t in first["tools"]}
        assert len(names) <= 128 and catalog.NAVIGATION <= names
        assert {"oa_meeting_create_prepare", "smartlight_rtu_status_list"} <= names
        assert any("hours" in t["parameters"]["properties"] for t in first["tools"])
        def navigate(previous, key, args):
            call = dict(key=key, args=args, callId=uuid4().hex, nativeId=uuid4().hex)
            current = op("toolStep", **_checked(op, previous), batchId=uuid4().hex, calls=[call])
            result, = current["toolSession"]["groups"][-1]["results"]
            return current, json.loads(result["content"])

        opened, found = navigate(opened, "discover", {"domain": "authoring"})
        if "text" in found:
            text = found["text"]
            while found.get("nextOffset"):
                opened, found = navigate(opened, "read_result", {
                    "resultRef": found["resultRef"], "offset": found["nextOffset"]})
                text += found["text"]
            found = json.loads(text)
        keys = [item["name"] for item in found["items"] if item["name"] not in names]
        assert keys
        opened, _ = navigate(opened, "describe", {"keys": keys})
        last = opened["toolSession"]
        assert set(keys) <= {t["name"] for t in last["tools"]}
        program = """
            import { nativeRequest } from './integrations/openclaw-agentbridge/lib/conversation-native.js';
            import { readFileSync } from 'node:fs';
            for (const view of JSON.parse(readFileSync(0, 'utf8'))) {
                const projected = nativeRequest(view, view.prompt, 'test', 'responses');
                console.log(projected.proof.payloadDigest);
            }
        """
        digests = subprocess.check_output([node, "--input-type=module", "-e", program],
            cwd=Path(__file__).resolve().parents[1], input=catalog.encode([first, last]))
        assert digests.decode().splitlines() == [catalog.digest(first), catalog.digest(last)]


@pytest.mark.parametrize("end", ENDS)
def test_listing_only_request_has_full_catalog_and_only_calls_selected_lists(conversation, monkeypatch, end):
    from tests.test_native_multisource import _group
    service, start, _ = conversation
    routes = json.loads(os.environ[catalog.ROUTES])
    for r in routes:
        assert r.pop("subject") == OWNER
        r.update(dict.fromkeys(catalog.SWITCHES, True))
    monkeypatch.setenv(catalog.ROUTES, json.dumps(dict(version=2, subjects=[OWNER], routes=routes)))
    calls = []

    def invoke(**kw):
        key = kw["capability_name"]
        calls.append(key)
        if key == "oa.addressbook.organization.tree":
            rows = [dict(department_id="1", name="合成", has_children=True)]
        else:
            assert key == "smartlight.rtu.status.list"
            rows = [dict(id=15, name="灯具")]
        return dict(status="succeeded", result=dict(items=rows, total=len(rows)))

    monkeypatch.setattr(service, "invoke", invoke)
    op, opened = start(end, "分别查 OA 通讯录组织树，以及智慧照明 RTU 状态列表的本页数量。只答关系和数量，不读详情，不办理。",
                       capture_open=True)
    session = opened["toolSession"]
    names = {s["name"] for s in session["tools"]}
    assert not session["history"]
    assert {"oa_workflow_detail_get", "smartlight_asset_detail", "yuque_document_search"} <= names
    assert "agentbridge_task_plan_get" in names
    assert "database_capabilities" not in names  # No configured source in this fixture.
    view, rows = _group(op, opened, ("oa_addressbook_organization_tree", {}),
                        ("smartlight_rtu_status_list", dict(page=1, size=3)))
    assert all(r["status"] == "succeeded" for r in rows)
    _finish(op, view, "有下级，本页一条。")
    assert sorted(calls) == ["oa.addressbook.organization.tree", "smartlight.rtu.status.list"]


@pytest.mark.parametrize("end", ENDS)
def test_full_route_exposes_authorized_short_reads_before_discovery(conversation, monkeypatch, end):
    from tests.test_native_direct_delivery import _fixtures
    service, start, _ = conversation
    _fixtures(service, monkeypatch, "T106")
    rules = [dict(r, **dict.fromkeys(catalog.SWITCHES, True)) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    _, opened = start(end, "把这句话翻译成英文。", capture_open=True)
    names = {tool["name"] for tool in opened["toolSession"]["tools"]}
    assert {"oa_workflow_pending_list", "smartlight_alarm_list", "taihua_work_log_my_list",
            "oa_addressbook_person_search", "oa_workflow_sent_list", "oa_workflow_done_list",
            "oa_workflow_history_query", "agentbridge_business_watch_list",
            "yuque_document_search", "database_capabilities", "agentbridge_task_plan_get",
            "agentbridge_skill_catalog", "smartlight_alarm_remark_get"} <= names


@pytest.mark.parametrize("text", ["不要访问任何系统，查询 OA 列表，不查详情。", "不查详情。", "翻译“查询 OA”，不读详情。"])
def test_no_detail_is_not_a_new_grant(conversation, monkeypatch, text):
    _, start, _ = conversation
    routes = [dict(r, autonomy=True, links=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    _, opened = start("pi-web", text, capture_open=True)
    names = {t["name"] for t in opened["toolSession"]["tools"]}
    assert not any(k.startswith("oa_") for k in names)


@pytest.mark.parametrize("end", ENDS)
def test_no_fetch_keeps_local_oa_observation_and_never_invokes_a_service(conversation, monkeypatch, end):
    from agentbridge.core import conversation_tool_authoring as authoring, conversation_tool_plans as plans
    from agentbridge.core import conversation_tool_proposal as proposal, conversation_tool_watches as watches
    from tests.test_native_multisource import _group

    service, start, _ = conversation
    routes = [dict(r, autonomy=True, **dict.fromkeys(catalog.SWITCHES, True))
              for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))

    def unexpected(*args, **kwargs):
        pytest.fail("A local-only turn reached a downstream adapter")

    for method in ("invoke", "session_status", "prepare_task_plan"):
        monkeypatch.setattr(service, method, unexpected)
    monkeypatch.setattr("agentbridge.database.sources.connect", unexpected)
    op, view = start(end, "查 OA 优化观察进度。", turn_limits={"noFetch": True})
    tools = {t["name"]: t["parameters"] for t in view["toolSession"]["tools"]}
    assert {"oa_observation_progress", "read_result", "list_results", "search_context"} <= tools.keys()
    denied = catalog.FILE_KEYS | authoring.SINGLE_ONLY | plans.SINGLE_ONLY
    assert tools.keys().isdisjoint(denied)
    # noFetch permits a local preview or stopping a watch. It must never
    # grant creation, a background refresh, or permission to resume polling.
    if watches.CREATE in tools:
        assert "preview" in tools[watches.CREATE]["required"]
        assert "proposal" not in tools[watches.CREATE]["properties"]
    if watches.UPDATE in tools:
        assert tools[watches.UPDATE]["properties"]["action"]["enum"] == ["pause", "stop"]
    for key, params in tools.items():
        if key in proposal.KEYS:
            assert params["properties"]["mode"]["enum"] == ["preview"]
        elif catalog.domain(key) in {"oa", "yuque", "taihua", "smartlight", "database"}:
            assert key in {watches.LIST, watches.GET, watches.CREATE, watches.UPDATE, "oa_observation_progress"}
    view, (page,) = _group(op, view, ("oa_observation_progress", {}))
    view, (summary,) = _group(op, view, ("read_result", {"resultRef": page["resultRef"], "fields": ["total"]}))
    assert json.loads(summary["text"])["total"] == page["returnedItemCount"] > 0
    _finish(op, view, "已核对本地观察进度。")

    op, view = start(end, "刷新 OA 待办。", turn_limits={"noFetch": True})
    call = dict(nativeId=uuid4().hex, callId=uuid4().hex, key="oa_workflow_pending_list", args={"refresh": True})
    denied = op("toolStep", **_checked(op, view), batchId=uuid4().hex, calls=[call])
    assert denied["mode"] == "stop"
