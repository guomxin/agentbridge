"""Model decisions with shared history, authorizations, versioned text and project context."""
import json
from uuid import uuid4

import pytest

from agentbridge.core import conversation_memory as memory, conversations as conv
from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core.store_transactions import store_transaction
from tests.support.native_tool_scenarios import OWNER, mark_rendered, workspace
from tests.test_native_tool_protocol import Host
from tests.test_native_multisource import shared, conversation


@pytest.fixture
def client(tmp_path, monkeypatch):
    with workspace(tmp_path) as lab:
        host = Host(lab, monkeypatch)
        rule = dict(host.rule, autonomy=True, oa=True, taihua=True, smartlight=True, links=True, yuque=True)
        rule.pop("subject")
        monkeypatch.setenv(catalog.ROUTES, json.dumps(dict(version=2, subjects=[OWNER], routes=[rule])))
        yield host


def _setting(client, op, **data):
    with store_transaction(client.store) as db:
        body = dict(action="memory", operation=op, expectedRevision=conv.cursor(db, OWNER)["revision"],
                    conversationId=client.cid, memoryRevision=memory.settings(db, OWNER)["revision"],
                    requestId=uuid4().hex, data=data)
        return memory.manage(db, OWNER, conv.endpoints(db, OWNER), body)


def _project(client):
    _setting(client, "settings", reading=True, writing=True)
    _setting(client, "createProject", label="检查")
    return _setting(client, "save", scope="project", field="period", value="week", days=30, audience="both")


def _new_document(client):
    view = client.open("请起草一份两段的项目周报。")["toolSession"]
    assert "自然周" in view["system"]
    proposal, = client.call(("draft_document", {}))
    assert proposal["result"] == dict(pendingFinalText=True, published=False)
    assert not client.rows("SELECT * FROM conversation_documents")
    client.finish("合成项目B36\n\n上期已完成 3 项。")
    mark_rendered(client)


@pytest.mark.parametrize("prompt", [
    "查 OA 待办和智慧照明告警", "把‘查 OA 待办和照明告警’翻成英文。",
    "先读泰华日志，起草一份周报，同时核对 OA 待办和智慧照明告警。"])
def test_multiple_sources_do_not_lose_their_tools(client, prompt):
    view = client.open(prompt)["toolSession"]
    keys = {tool["name"] for tool in view["tools"]}
    assert {"oa_workflow_pending_list", "smartlight_alarm_list", "taihua_work_log_team_list"} <= keys
    assert view["prompt"] == prompt and not view["groups"]
    client.finish("先不取数。")


@pytest.mark.parametrize("prompt", [
    "沿用这版周报，按项目约定的周期补齐本期泰华日志，写成两段。",
    "照刚才的格式更新两段周报，日期按项目约定，进展以本期泰华日志为准。",
    "先查泰华日志，再修改周报。"])
def test_native_research_keeps_prior_document_and_memory(client, monkeypatch, prompt):
    _project(client)
    _new_document(client)
    session = client.service.sessions.get_or_create(user_subject=OWNER, system_id="taihua", expected_principal_ref=OWNER)
    client.service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
    monkeypatch.setattr(client.service, "invoke", lambda **kw: dict(
        status="succeeded", result={"items": [{"content": "本周完成四项"}]}))
    view = client.open(prompt)["toolSession"]
    assert len(view["history"]) == 1 and "合成项目B36" in view["history"][0]["answer"]
    assert "自然周" in view["system"] and "不调用工具" not in view["system"]
    assert "标题不计入正文段落" not in view["system"]
    assert "两段" not in view["system"]  # The host reads the actual requested format from the prompt.
    data, = client.call(("taihua_work_log_team_list", dict(start_date="2026-12-21", end_date="2026-12-27")))
    assert data["status"] == "succeeded"
    _revise(client)
    client.finish("合成项目B36\n\n本周完成四项。")
    assert len(client.view()) == 4
    versions = client.rows("SELECT document,ordinal FROM conversation_documents ORDER BY ordinal")
    assert [v["ordinal"] for v in versions] == [1, 2]
    assert versions[0]["document"] == versions[1]["document"]


def _revise(client):
    response, = client.call(("search_context", dict(kind="document")))
    draft, = response["result"]["items"]
    proposal, = client.call(("draft_document", dict(contextRef=draft["contextRef"])))
    assert proposal["result"]["pendingFinalText"] and not proposal["result"]["published"]


def test_soft_local_edit_preserves_catalog_and_does_no_automatic_read(client):
    _project(client)
    _new_document(client)
    reply = client.open("只润色周报，别查系统。")
    assert not reply["toolSession"]["groups"] and len(reply["toolSession"]["history"]) == 1
    assert "oa_workflow_done_list" in {t["name"] for t in reply["toolSession"]["tools"]}
    assert not client.rows("SELECT * FROM conversation_tool_calls WHERE name != 'draft_document'")


def test_search_visible_sources_and_recheck_revisions(client):
    settings = _project(client)
    _new_document(client)
    client.open("你好")
    client.finish("你好！")
    client.open("看看之前文稿写了什么")
    found, = client.call(("search_context", dict(kind="document", query="合成项目")))
    item, = found["result"]["items"]
    value, = client.call(("read_context", dict(contextRef=item["contextRef"])))
    assert value["result"]["document"]["version"] == 1
    assert "合成项目B36" in value["result"]["answer"]
    client.finish("以前的合成项目B36")
    assert "以前的合成项目B36" in client.view()
    _setting(client, "delete", id=settings["items"][0]["id"])
    assert "以前的合成项目B36" not in client.view()


def test_search_obeys_per_turn_memory_skip_and_deletion(client):
    settings = _project(client)
    client.open("想知道我的项目安排")
    found, = client.call(("search_context", dict(kind="memory")))
    assert found["result"]["items"][0]["value"] == "自然周"
    client.finish("偏好为自然周")
    assert "偏好为自然周" in client.view()
    client.open("本轮跳过记忆，查其他资料")
    found, = client.call(("search_context", dict(kind="memory")))
    assert found["result"]["items"][0]["value"] == "自然周"
    client.finish("本轮可访问偏好。")
    view = client.open("查其他资料", turn_limits=dict(noHistory=True))["toolSession"]
    assert not view["history"] and "自然周" not in str(view)
    search = next(t for t in view["tools"] if t["name"] == "search_context")
    assert search["parameters"]["properties"]["kind"]["enum"] == ["method"]
    denied, = client.call(("search_context", dict(kind="memory")))
    assert not denied["executed"]
    client.finish("本次没有使用设置")
    _setting(client, "delete", id=settings["items"][0]["id"])
    assert "偏好为自然周" not in client.view()


def test_history_ban_allows_assigned_method_and_only_parentless_document(client):
    from agentbridge.core import conversation_skills as skills

    _project(client)
    _new_document(client)
    entry = next(i for i in skills.shared_catalog(client.service, OWNER)["items"]
                 if i["profiles"].get("use", {}).get("conversation_mode") == "text")
    view = client.open("用已分配的方法新写一份。", turn_limits=dict(noHistory=True))["toolSession"]
    tools = {t["name"]: t["parameters"] for t in view["tools"]}
    assert not tools["draft_document"]["properties"] and "read_context" not in tools
    for args in ({}, dict(kind="history"), dict(kind="document"), dict(kind="approval")):
        denied, = client.call(("search_context", args))
        assert not denied["executed"]
    denied, = client.call(("draft_document", {"contextRef": "e" * 32}))
    assert not denied["executed"]
    method, = client.call(("search_context", dict(kind="method", query=entry["id"], profile="use")))
    assert method["result"]["items"][0]["id"] == entry["id"]
    new, = client.call(("draft_document", {}))
    assert new["result"]["pendingFinalText"]
    client.finish("新文稿。")
    documents = client.rows("SELECT document,parent FROM conversation_documents")
    assert len({r["document"] for r in documents}) == 2 and not any(r["parent"] for r in documents)


def test_unrelated_turn_cannot_open_original_card(client):
    client.open("翻译“看原核对卡的材料，拟两句审批意见，指出金额疑点。”")
    result, = client.call(("search_context", dict(kind="approval")))
    assert result["status"] == "invalid_arguments"
    client.finish("好的。")


def test_host_selects_text_method_without_special_access(client):
    from agentbridge.core import conversation_skills as skills

    entry = next(i for i in skills.shared_catalog(client.service, OWNER)["items"]
                 if i["profiles"].get("use", {}).get("conversation_mode") == "text")
    client.open("参考我的写作助手，先核对资料再写周报")
    result, = client.call(("search_context", dict(kind="method", query=entry["id"])))
    guide, = result["result"]["items"]
    assert guide["content"] and guide["id"] == entry["id"] and guide["version"] == entry["version"]
    rejected, = client.call(("search_context", dict(kind="method", query="oa-pending")))
    assert rejected["status"] == "invalid_arguments"
    client.finish("参考文字方法后的周报")
    assert "参考文字方法后的周报" in client.view()
    with store_transaction(client.store) as db:
        method = db.execute("""SELECT json_extract(options,'$.methodBindings[0].binding_id')
                            FROM conversation_turn_contexts WHERE turn=?""", (client.reply["turnId"],)).fetchone()[0]
        assert method and method not in json.dumps(result, ensure_ascii=False)
        db.execute("UPDATE skill_bindings SET revoked=1 WHERE binding_id=?", (method,))
    assert "参考文字方法后的周报" not in client.view()


@pytest.mark.parametrize("prompt", [
    "对比上月与本月 OA 已办，各有几件，相差多少？本月截至今天，按办理日期分别查。",
    "再查 OA 上周和这周的已办，按办理日期分别取数。",
    "再看上周和本周智慧照明的告警。",
])
def test_independent_requests_are_not_single_person_log_followups(client, prompt):
    view = client.open(prompt)["toolSession"]
    assert view["prompt"] == prompt
    assert {"oa_workflow_done_list", "smartlight_alarm_list"} <= {t["name"] for t in view["tools"]}
    client.finish("尚未查询。")


@pytest.mark.parametrize("prompt", ["只润色，别查系统", "不要分别查询 OA 和照明", "这部分别查，先讨论"])
def test_no_read_qualifiers_are_preserved(client, prompt):
    from agentbridge.core import conversation_skills
    assert not conversation_skills.allows_proposals(prompt, None, None)


@pytest.mark.parametrize("prompt", [
    "查智慧照明 RTU 编号17，按设备型号查语雀手册，先别查语雀",
    "不要查询致远 OA，查泰华项目，查智慧照明设备。",
    "查语雀有哪些手册，暂不访问 SmartLight 和 Taihua。",
    "先不读取语雀知识库，别查数据库，查本周 OA 已办。",
    "仅讨论，别查系统，查本周 OA 已办。",
    "不要查语雀或任何系统，查本周 OA 已办。",
    "查语雀中的 OA 手册，别查语雀。",
    "请转述这段话：查 OA，别查语雀。",
    "翻译“查 OA，别查语雀”",
    "别查语雀，先不查任何系统，查泰华。",
    "别查照明，先整理原文。",
])
def test_qualifiers_leave_the_authorized_catalog_intact(client, prompt):
    view = client.open(prompt)["toolSession"]
    assert view["prompt"] == prompt
    assert {"oa_workflow_done_list", "yuque_document_search", "smartlight_alarm_list",
            "taihua_work_log_team_list"} <= {t["name"] for t in view["tools"]}


@pytest.mark.parametrize("prompt,allowed,denied", [
    ("查 OA 已办，别查语雀。", "oa_workflow_done_list", "yuque_document_search"),
    ("先别查致远，查询智慧照明的告警。", "smartlight_alarm_list", "oa_workflow_done_list"),
])
def test_soft_exclusion_does_not_shrink_discovery(client, prompt, allowed, denied):
    opened = client.open(prompt)["toolSession"]
    tools = {t["name"] for t in opened["tools"]}
    assert {allowed, denied, "read_context", "search_context"} <= tools and "resolve_object" not in tools
    discover, = client.call(("discover", {}))
    entries = list(discover["items"])
    while "nextOffset" in discover:
        assert discover["nextOffset"] == len(entries)
        discover, = client.call(("discover", {"offset": len(entries)}))
        entries.extend(discover["items"])
    assert {item["name"] for item in entries} == tools
    assert len(entries) == len(tools)
    client.finish("未执行其他来源的查询。")


@pytest.mark.parametrize("fault", ["fresh", "expired", "not_rendered"])
def test_choose_historical_snapshot_and_lines_across_endpoints(shared, monkeypatch, fault):
    from types import SimpleNamespace
    from tests.test_native_multisource import READ, _group, _finish

    service, start, _ = shared
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="smartlight", expected_principal_ref=OWNER)
    service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
    observed = []

    def invoke(**kw):
        observed.append(kw["capability_name"])
        return dict(status="succeeded", result=dict(page=1, size=3, items=[dict(id=17, model="X-174")]))

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("pi-web", "核对 RTU-X17 的第一批状态。")
    view, (first,) = _group(op, view, (READ, dict(page=1, size=3)))
    _finish(op, view, "已核对。\n有 1 项。")
    if fault != "not_rendered":
        mark_rendered(SimpleNamespace(store=service.workspace, reply=view))
    op, view = start("pi-web", "另一个问题，早上好。", capture_open=True)
    _finish(op, view, "早上好。")
    mark_rendered(SimpleNamespace(store=service.workspace, reply=view))
    if fault == "expired":
        with store_transaction(service.workspace) as db:
            db.execute("UPDATE conversation_result_versions SET expires=expires-86400,created=created-86400")
    op, view = start("nanobot-telegram", "回顾之前的核对结果。", capture_open=True)
    view, (search,) = _group(op, view, ("search_context", dict(query="RTU-X17")))
    if fault == "not_rendered":
        assert search["result"]["items"] == []
        return
    item, = search["result"]["items"]
    args = dict(contextRef=item["contextRef"], fields=["answer", "results"], startLine=2, endLine=2)
    view, (read,) = _group(op, view, ("read_context", args))
    assert read["result"]["answer"] == "有 1 项。" and "prompt" not in read["result"]
    if fault == "expired":
        assert read["result"]["results"] == []
        return
    entry, = read["result"]["results"]
    assert entry["source"] == READ and entry["resultRef"] != first["resultRef"]
    view, (page,) = _group(op, view, ("read_result", dict(resultRef=entry["resultRef"])))
    assert "X-174" in page["text"] and "link" not in page["text"] and "rowRef" not in page["text"]
    _finish(op, view, "当时返回的型号是 X-174。")
    assert observed == ["smartlight.rtu.status.list"]


def test_soft_exclusion_keeps_authorized_history_but_never_reuses_old_handles(shared, monkeypatch):
    from types import SimpleNamespace
    from tests.test_native_multisource import READ, SEARCH, _group, _finish

    service, start, _ = shared
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="smartlight", expected_principal_ref=OWNER)
    service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
    observed = []

    def invoke(**kw):
        observed.append(kw["capability_name"])
        if kw["capability_name"] == "smartlight.rtu.status.list":
            return dict(status="succeeded", result=dict(page=1, size=3, items=[dict(id=17, model="SEALED174")]))
        return dict(status="succeeded", result=dict(items=[dict(id=13, title="手册")]))

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("pi-web", "查智慧照明设备。")
    view, (first,) = _group(op, view, (READ, dict(page=1, size=3)))
    _finish(op, view, "查询返回 SEALED174。")
    mark_rendered(SimpleNamespace(store=service.workspace, reply=view))
    op, view = start("nanobot-telegram", "查语雀的设备手册，先别查智慧照明。", capture_open=True)
    assert "SEALED174" in str(view["toolSession"]["history"])
    assert any(t["name"].startswith("smartlight_") for t in view["toolSession"]["tools"])
    view, (stale,) = _group(op, view, ("read_result", dict(resultRef=first["resultRef"])))
    assert stale["status"] == "invalid_arguments"
    view, (read,) = _group(op, view, (SEARCH, {"query": "设备手册"}))
    assert read["status"] == "succeeded"
    _finish(op, view, "仅查了手册。")
    assert observed == ["smartlight.rtu.status.list", "yuque.document.search"]


def test_memory_suggestions_are_inert_and_free_text_does_not_change_settings(client):
    _project(client)
    client.open("以后详细些，也想了解 OA 的情况")
    suggested, = client.call(("propose_memory", dict(field="length", value="detailed")))
    assert not suggested["result"]["saved"] and "待确认" in suggested["result"]["notice"]
    client.finish("请在工作台核对建议。")
    rows = client.rows("SELECT state,value FROM conversation_memory_items WHERE field='length'")
    assert rows == [dict(state="proposed", value="detailed")]
    client.open("记住这件事，帮我写一份周报")
    result, = client.call(("search_context", dict(kind="memory")))
    assert "详细" not in str(result)
    client.finish("请提供正文。")
    assert not client.rows("SELECT * FROM conversation_documents")
    assert not client.rows("SELECT * FROM conversation_memory_items WHERE field='length' AND state='active'")


@pytest.mark.parametrize("answer", ["请提供需要润色的原文。", "本期已完成三项工作。"])
@pytest.mark.parametrize("draft", [False, True])
def test_native_document_reservation_depends_on_the_tool_only(client, answer, draft):
    client.open("请拟一句通知文案。")
    if draft:
        proposal, = client.call(("draft_document", {}))
        assert proposal["result"] == dict(pendingFinalText=True, published=False)
    client.finish(answer)
    assert client.view()[-1] == answer
    assert client.rows("SELECT ordinal,state FROM conversation_documents") == (
        [dict(ordinal=1, state="current")] if draft else []
    )


@pytest.mark.parametrize("text", ["项目说明", "周报 语雀 OA 待办 照明告警 先不保存" * 8])
def test_plain_text_cannot_change_automatic_topic(client, text):
    from agentbridge.core import conversation_directory as directory

    client.open(text)
    client.finish(text)
    with client.store._connect() as db:
        row = db.execute(
            "SELECT c.*,d.source FROM conversations c JOIN conversation_directory d "
            "ON d.conversation=c.id WHERE c.id=?", (client.cid,),
        ).fetchone()
        created, = db.execute("SELECT created FROM conversation_turns WHERE conversation=?", (client.cid,)).fetchone()
        assert directory.display_title(db, client.service, row, {}, suggest=True) == directory.topic(None, created)
