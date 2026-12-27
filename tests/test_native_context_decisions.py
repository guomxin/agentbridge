"""Model decisions with shared history, authorizations, versioned text and project context."""
import json
from uuid import uuid4

import pytest

from agentbridge.core import conversation_memory as memory, conversations as conv
from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core.store_transactions import store_transaction
from tests.support.native_tool_scenarios import OWNER, mark_rendered, workspace
from tests.test_native_tool_protocol import Host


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
    data, = client.call(("taihua_work_log_team_list", dict(start_date="2026-12-21", end_date="2026-12-27")))
    assert data["status"] == "succeeded"
    client.finish("合成项目B36\n\n本周完成四项。")
    assert len(client.view()) == 4
    versions = client.rows("SELECT document,ordinal FROM conversation_documents ORDER BY ordinal")
    assert [v["ordinal"] for v in versions] == [1, 2]
    assert versions[0]["document"] == versions[1]["document"]


def test_local_only_edit_keeps_tools_out(client):
    _project(client)
    _new_document(client)
    reply = client.open("只润色周报，别查系统。")
    assert "toolSession" not in reply and "不调用工具" in reply["skillSystem"]
    assert len(reply["history"]) == 1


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
    assert not found["result"]["items"]
    client.finish("本次没有使用设置")
    _setting(client, "delete", id=settings["items"][0]["id"])
    assert "偏好为自然周" not in client.view()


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
