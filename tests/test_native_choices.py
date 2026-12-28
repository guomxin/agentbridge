"""Presented, numbered, cross-host selections with a real central queue and fake downstream."""
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core import conversation_tool_links as links
from agentbridge.core.store_transactions import store_transaction
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.native_tool_scenarios import OWNER, mark_rendered
from tests.test_native_cross_endpoint import ENDS, _checked, _finish, _hash, _step, conversation
from tests.test_native_links import LINK, PROJECT, PROMPT

DEVICE = "查智慧照明 RTU 状态列表第 1 页 3 条，列出候选设备供我选择。"
SEARCH = "按第 2 个候选设备的型号检索语雀公共知识库，列出候选文档。"
READ = "读第二份文档，概括要点。"
TOOLS = "smartlight_rtu_status_list"


@pytest.fixture
def scenario(conversation, monkeypatch):
    service, start, visible = conversation
    from tests.test_native_multisource import _activate_lighting
    _activate_lighting(service)
    routes = [dict(r, autonomy=True, taihua=True, smartlight=True, links=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    events = []

    def invoke(**kw):
        name, params = kw["capability_name"], kw["arguments"]
        events.append((name, params, kw["origin_endpoint_id"]))
        if name == "smartlight.rtu.status.list":
            result = dict(items=[dict(id=70, model="MX-41"), dict(id=1, model="GX-50")])
        elif name == "taihua.project.search":
            result = dict(items=[dict(id=10, name="清风")])
        elif name == "yuque.document.search":
            result = dict(items=[dict(id=61, title="安装手册", book=dict(name="北区")),
                                 dict(id=13, title="安装手册", book=dict(name="南区"))])
        else:
            assert name == "yuque.document.read"
            result = dict(document=dict(id=13, title="安装手册"), content="预留 39 厘米")
        return dict(status="succeeded", result=result)
    monkeypatch.setattr(service, "invoke", invoke)
    return SimpleNamespace(service=service, start=start, visible=visible, events=events)


def _list(case, endpoint, op, reply, key, args, *, present=True):
    proof = _checked(op, reply)
    calls = [dict(key=key, args=args, nativeId=uuid4().hex, callId=uuid4().hex)]
    request = dict(**proof, batchId=uuid4().hex, calls=calls)
    result = op("toolStep", **request)
    assert result["mode"] == "continue", result
    assert result == op("toolStatus", **request)
    raw = json.loads(result["toolSession"]["groups"][-1]["results"][0]["content"])
    assert raw["status"] == "succeeded"
    page = raw["result"]
    if key == TOOLS:
        models = [r["model"] for r in page["items"] if r.get("id") and r.get("model")]
        answer = "；".join(f"{i}. {m}" for i, m in enumerate(models, 1))
    elif key == PROJECT:
        answer = page["items"][0]["name"]
    elif key == "yuque_document_search":
        entries = page["items"]
        answer = ("有候选" if entries else "无候选") if "只回复" in reply["toolSession"]["prompt"] else "；".join(
            f"{i}. {doc['title']}（{doc['book']['name']}）编号{doc['id']}" for i, doc in enumerate(entries, 1))
    else:
        assert page["content"] == "预留 39 厘米"
        answer = "读取成功"
    _finish(op, result, answer)
    if present:
        if endpoint.endswith("web"):
            mark_rendered(SimpleNamespace(store=case.service.workspace, reply=reply))
        else:
            assert op("present", answerHash=_hash(answer), messageIds=[case.start.next_message()],
                      complete=True, presentationVersion=2, partCount=1)["allowed"]
    return answer


def _choice(reply, value):
    session = reply["toolSession"]
    names = {t["name"] for t in session["tools"]}
    assert {TOOLS, "yuque_document_search", "yuque_document_read"} <= names and LINK not in names
    assert value in str(session["history"])
    return {"query": value}


@pytest.mark.parametrize("source", ENDS)
@pytest.mark.parametrize("destination", ENDS)
def test_choose_across_hosts(scenario, source, destination):
    case = scenario
    first, opened = case.start(source, DEVICE)
    answer = _list(case, source, first, opened, TOOLS, {})
    assert answer.index("MX-41") < answer.index("GX-50")
    second, follow = case.start(destination, SEARCH)
    text = _list(case, destination, second, follow, "yuque_document_search", _choice(follow, "GX-50"))
    assert text.index("北区") < text.index("南区") and text.count("安装手册") == 2
    last, opened = case.start(source, READ)
    _choice(opened, "南区")
    reply, doc = _step(last, opened, "yuque_document_read", {"document": "13"})
    assert doc["content"] == "预留 39 厘米"
    assert TOOLS in {t["name"] for t in reply["toolSession"]["tools"]}
    _finish(last, reply, doc["content"])
    assert case.events[1:] == [("yuque.document.search", {"query": "GX-50"}, destination),
                                ("yuque.document.read", {"document": "13"}, source)]
    assert len(case.visible()) == 6
    grant_permissions(case.service.user_grants, OWNER, set(PERMISSIONS) - {"yuque.content.read"})
    assert doc["content"] not in case.visible()


@pytest.mark.parametrize("failure", ["missing", "expired", "past", "wrong_kind", "wrong_index", "revoked"])
def test_no_fallback_from_unavailable_list(scenario, failure):
    case = scenario
    first, opened = case.start(ENDS[0], DEVICE)
    _list(case, ENDS[0], first, opened, TOOLS, {}, present=failure != "missing")
    if failure == "expired":
        with store_transaction(case.service.workspace) as db:
            db.execute("UPDATE conversation_result_versions SET expires=expires-86400,created=created-86400")
    if failure == "past":
        other, view = case.start(ENDS[2], "说一个简短的笑话")
        _finish(other, view, "笑话")
    if failure == "revoked":
        grant_permissions(case.service.user_grants, OWNER, set(PERMISSIONS) - {"yuque.content.read"})
    question = {"wrong_kind": READ, "wrong_index": SEARCH.replace("2", "9")}.get(failure, SEARCH)
    _, after = case.start(ENDS[-1], question)
    tools = {t["name"] for t in after["toolSession"]["tools"]}
    assert LINK not in tools and "read_result" in tools and len(case.events) == 1
    assert "chosenLink" not in str(after)
    if failure == "revoked":
        assert "yuque_document_read" not in tools


def test_same_title_needs_a_decision(scenario):
    first, view = scenario.start(ENDS[0], PROMPT)
    view, projects = _step(first, view, PROJECT, {"keyword": "清风"})
    text = _list(scenario, ENDS[0], first, view, "yuque_document_search", dict(query=projects["items"][0]["name"]))
    assert text.count("安装手册") == 2 and len(scenario.events) == 2
    follow, opened = scenario.start(ENDS[-1], "读第二份")
    arg = dict(_choice(opened, "安装手册"), fromRef=uuid4().hex)
    call = dict(key=LINK, args=arg, nativeId=uuid4().hex, callId=uuid4().hex)
    assert not follow("toolStep", **_checked(follow, opened), batchId=uuid4().hex, calls=[call])["allowed"]
    assert len(scenario.events) == 2


@pytest.mark.parametrize("text", ["不要读第二份", "读第二份再读第一份", "翻译：读第二份", "假设读第二份",
                                  "选第二个", "读第0份", "按第一个设备的项目名称检索语雀", "读第二份并发送"])
def test_no_implicit_choice(text, scenario):
    _, reply = scenario.start(ENDS[0], text)
    assert len(reply["toolSession"]["tools"]) > 1 and not scenario.events


@pytest.mark.parametrize("bad", [None, False, True, "", "A" * 65, "机号", "x/y", "1\n2"])
def test_reject_non_identifiers(bad):
    for kind in ("deviceCode", "projectCode"):
        assert links.safe_value(kind, bad) is None
    assert links.safe_value("document", "device-42") is None


def test_partial_candidates_number_only_displayed_entries(scenario, monkeypatch):
    original = scenario.service.invoke
    def invoke(**kw):
        if kw["capability_name"] != "smartlight.rtu.status.list":
            return original(**kw)
        return dict(status="succeeded", result=dict(items=[
            dict(id="ab-1"), dict(id="X1_", model="GX-50"), dict(id=None, model="MX-44"),
            dict(id="1fdcf7f7-7c45-4ae4-8e6c-d8659cfa34ee", model="MX-41")]))
    monkeypatch.setattr(scenario.service, "invoke", invoke)
    op, view = scenario.start(ENDS[0], DEVICE)
    answer = _list(scenario, ENDS[0], op, view, TOOLS, {})
    assert "1. GX-50" in answer and "2. MX-41" in answer
    assert "MX-44" not in answer and "15 分钟" not in answer
    second, follow = scenario.start(ENDS[-1], SEARCH)
    _list(scenario, ENDS[-1], second, follow, "yuque_document_search", _choice(follow, "MX-41"))
    assert scenario.events == [("yuque.document.search", {"query": "MX-41"}, ENDS[-1])]


@pytest.mark.parametrize("count", [0, 1])
def test_status_only_link_releases_no_document_fields(scenario, monkeypatch, count):
    original = scenario.service.invoke
    def invoke(**kw):
        result = original(**kw)
        if kw["capability_name"] == "yuque.document.search":
            result["result"]["items"] = result["result"]["items"][:count]
        return result
    monkeypatch.setattr(scenario.service, "invoke", invoke)
    op, first = scenario.start(ENDS[0], DEVICE)
    _list(scenario, ENDS[0], op, first, TOOLS, {})
    follow, opened = scenario.start(ENDS[-1], "按第1个设备的型号检索语雀公共知识库，只回复有候选或无候选。")
    text = _list(scenario, ENDS[-1], follow, opened, "yuque_document_search", _choice(opened, "MX-41"))
    assert text == ("有候选" if count else "无候选")
    assert "安装手册" not in str(scenario.visible())
    assert scenario.events[-1][1] == {"query": "MX-41"}


def test_project_then_document_then_read_on_three_hosts(scenario):
    op, opened = scenario.start("nanobot-telegram", "检索泰华的清风项目，列出候选项目供我选择。")
    _list(scenario, "nanobot-telegram", op, opened, PROJECT, {"keyword": "清风"})
    step, view = scenario.start("pi-web", "按第一个项目的项目名检索语雀，列出候选文档。")
    _list(scenario, "pi-web", step, view, "yuque_document_search", _choice(view, "清风"))
    read, view = scenario.start("openclaw-telegram", "读第二份文档，只回复是否读取成功。")
    text = _list(scenario, "openclaw-telegram", read, view, "yuque_document_read", dict(document="13"))
    assert text == "读取成功" and "预留" not in str(scenario.visible())
    assert scenario.events == [
        ("taihua.project.search", {"keyword": "清风"}, "nanobot-telegram"),
        ("yuque.document.search", {"query": "清风"}, "pi-web"),
        ("yuque.document.read", {"document": "13"}, "openclaw-telegram"),
    ]


def test_source_route_removed_in_flight(scenario, monkeypatch):
    op, first = scenario.start(ENDS[0], DEVICE)
    _list(scenario, ENDS[0], op, first, TOOLS, {})
    next_op, follow = scenario.start(ENDS[-1], SEARCH)
    proof = _checked(next_op, follow)
    call = dict(key="yuque_document_search", args=_choice(follow, "GX-50"), nativeId=uuid4().hex, callId=uuid4().hex)
    routes = json.loads(os.environ[catalog.ROUTES])
    monkeypatch.setenv(catalog.ROUTES, json.dumps([r for r in routes if r["host"] != ENDS[0].split("-")[0]]))
    denied = next_op("toolStep", **proof, calls=[call], batchId=uuid4().hex)
    assert denied.get("mode") == "stop" or denied.get("allowed") is False
    assert len(scenario.events) == 1
