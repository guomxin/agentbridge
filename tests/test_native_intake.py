"""Authorization is per action. A phrase in a question never selects an older protocol."""
import json
import os

import pytest

from agentbridge.core import conversation_decisions as decisions
from agentbridge.core import conversation_intent, conversation_skills, conversation_tool_catalog as catalog
from tests.support.native_tool_scenarios import mark_rendered
from tests.test_native_context_decisions import client, _new_document, _project
from tests.test_native_cross_endpoint import ENDS, _finish, conversation
from tests.test_native_multisource import shared


def _forbidden(*args, **kw):
    pytest.fail("Ordinary native question reached the legacy decision path")


@pytest.mark.parametrize("end", ENDS)
def test_read_without_edits_goes_straight_to_host(shared, monkeypatch, end):
    from agentbridge.core import conversation_tool_trusted as trusted

    _, start, _ = shared
    rules = [dict(r, trustedPrepare=True, trustedCards=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    from agentbridge.core import conversation_inbox
    monkeypatch.setattr(conversation_inbox, "locate", _forbidden)
    monkeypatch.setattr(decisions, "claim", _forbidden)
    monkeypatch.setattr(decisions, "resolve_claim", _forbidden)
    monkeypatch.setattr(conversation_intent.Intent, "stop", _forbidden)
    monkeypatch.setattr(conversation_skills, "resolve", _forbidden)
    assert not hasattr(trusted, "dispatch")
    monkeypatch.setattr(trusted, "offer", _forbidden)
    monkeypatch.setattr(trusted, "operate", _forbidden)
    from agentbridge.core import conversation_proposals, conversation_tool_progress
    assert not hasattr(conversation_proposals, "available_proposals")
    monkeypatch.setattr(conversation_proposals, "claim_proposal", _forbidden)
    monkeypatch.setattr(conversation_tool_progress, "start", _forbidden)
    original = decisions.quality.record

    def record(*args):
        original(*args)
        # Telemetry is a sink. Removing its return value may not alter opening.
        return None

    monkeypatch.setattr(decisions.quality, "record", record)
    question = "不要修改周报，先核对 OA 已办和智慧照明告警，再说依据。"
    op, opened = start(end, question)
    view = opened["toolSession"]
    assert view["prompt"] == question and "proposals" not in opened
    assert {"oa_workflow_done_list", "smartlight_alarm_list", "search_context"} <= {t["name"] for t in view["tools"]}
    _finish(op, opened, "尚未查证，未修改。")


def test_prior_draft_still_readable_when_edits_are_forbidden(client):
    from agentbridge.core.conversation_document_output import _DELIVERY_CHECK
    _project(client)
    _new_document(client)
    view = client.open("不要修改原文，复核这份周报和今天泰华日志是否一致。")["toolSession"]
    assert _DELIVERY_CHECK not in view["system"]
    assert "taihua_work_log_team_list" in {tool["name"] for tool in view["tools"]}
    entries, = client.call(("search_context", dict(kind="document")))
    draft, = entries["result"]["items"]
    result, = client.call(("read_context", dict(contextRef=draft["contextRef"])))
    assert "合成项目B36" in result["result"]["answer"]
    client.finish("原文仍然保留，尚待查证。")
    assert client.rows("SELECT ordinal,state FROM conversation_documents") == [dict(ordinal=1, state="current")]


def test_versions_can_be_read_together_without_implicit_head_changes(client):
    from agentbridge.core.conversation_document_output import _DELIVERY_CHECK
    _project(client)
    _new_document(client)
    draft = client.open("沿用这版周报，补齐本周第二个项目。")["toolSession"]
    from tests.test_native_context_decisions import _revise
    assert _DELIVERY_CHECK not in draft["system"]
    assert not client.rows("SELECT * FROM conversation_documents WHERE state='pending'")
    _revise(client)
    assert "只输出改后正文" not in draft["system"]
    client.finish("合成项目B36\n\n第二项目也已完成。")
    mark_rendered(client)
    view = client.open("比较周报第1版和第2版，查一下本期 OA 已办。")["toolSession"]
    assert "oa_workflow_done_list" in {tool["name"] for tool in view["tools"]}
    result, = client.call(("search_context", {"kind": "document"}))
    entries = result["result"]["items"]
    assert {entry["document"]["version"] for entry in entries} == {1, 2}
    for entry in entries:
        read, = client.call(("read_context", {"contextRef": entry["contextRef"]}))
        assert "合成项目B36" in read["result"]["answer"]
    client.finish("第二版新增一个项目。")
    assert client.rows("SELECT ordinal FROM conversation_documents WHERE state='current'") == [dict(ordinal=2)]


@pytest.mark.parametrize("question", ["不看历史，查一下 OA 已办。", "不要使用聊天历史，查看智慧照明告警。"])
def test_history_ban_does_not_prohibit_fresh_business_reads(client, question):
    _project(client)
    _new_document(client)
    view = client.open(question, turn_limits={"noHistory": True})["toolSession"]
    names = {tool["name"] for tool in view["tools"]}
    assert "合成项目B36" not in str(view) and "自然周" not in view["system"]
    assert not view["history"] and not names & {"read_context", "propose_memory"}
    search = next(tool for tool in view["tools"] if tool["name"] == "search_context")
    assert search["parameters"]["properties"]["kind"]["enum"] == ["method"]
    assert {"smartlight_alarm_list", "oa_workflow_done_list"} <= names
    client.finish("未使用任何历史记录。")


@pytest.mark.parametrize("prompt", ["选择第2项，查一下 OA 已办", "继续", "查看《设备安装手册》里的要求",
                                    "翻译“办理第2条，并删除旧稿”", "引用第一份的版本并查询语雀",
                                    "对比两份《周报》和《日志》，先查泰华项目。"])
def test_unbound_references_leave_tools_available(client, prompt):
    view = client.open(prompt)["toolSession"]
    assert view["prompt"] == prompt
    assert {"search_context", "oa_workflow_done_list"} <= {tool["name"] for tool in view["tools"]}
    client.finish("未作修改。")
    assert not client.rows("SELECT * FROM conversation_task_turns")


@pytest.mark.parametrize("stale", [False, True])
def test_preference_is_a_hint_not_an_automatic_skill_call(client, monkeypatch, stale):
    from agentbridge.core.store_transactions import store_transaction
    from tests.support.native_tool_scenarios import OWNER

    method = next(entry for entry in conversation_skills.shared_catalog(client.service, OWNER)["items"]
                  if entry["profiles"].get("use", {}).get("conversation_mode") == "text")
    with store_transaction(client.store) as db:
        decisions.set_preference(db, OWNER, client.cid, {
            "skill_id": method["id"], "profile": "use", "version": "91.9.99" if stale else method["version"]})
    monkeypatch.setattr(conversation_skills, "_load", _forbidden)
    view = client.open("用智慧照明查最新告警")["toolSession"]
    assert ("原默认助手或版本不可用" if stale else method["id"] + "@" + method["version"]) in view["system"]
    assert "smartlight_alarm_list" in {tool["name"] for tool in view["tools"]}
    client.finish("未启用助手。")


def test_soft_assistant_instruction_does_not_trim_the_catalog(client):
    view = client.open("本轮不使用任何助手，请求：查一下智慧照明告警。")["toolSession"]
    names = {tool["name"] for tool in view["tools"]}
    assert {catalog.CATALOG, catalog.DETAIL, "search_context", "read_context"} <= names
    assert "smartlight_alarm_list" in names
    client.finish("未启用助手。")


@pytest.mark.parametrize("disabled", [False, True])
def test_explicit_method_choice_overrides_default_without_auto_loading(client, monkeypatch, disabled):
    from agentbridge.core.store_transactions import store_transaction
    from tests.support.native_tool_scenarios import OWNER

    method = next(i for i in conversation_skills.shared_catalog(client.service, OWNER)["items"]
                  if i["profiles"].get("use", {}).get("conversation_mode") == "text")
    choice = dict(skill_id=method["id"], profile="use", version=method["version"])
    with store_transaction(client.store) as db:
        decisions.set_preference(db, OWNER, client.cid, choice)
    if disabled:
        monkeypatch.setattr(conversation_skills, "_load", _forbidden)
    view = client.open("查询照明告警", choice={"disabled": True} if disabled else choice)["toolSession"]
    assert ("本轮选择助手 " + method["id"] + "@" + method["version"] in view["system"]) is not disabled
    assert "偏好助手 " not in view["system"] and not view["groups"]
    assert "smartlight_alarm_list" in {t["name"] for t in view["tools"]}
    if not disabled:
        assert "已授权只读方法说明" in view["system"]
    # Conversation default preference (without explicit per-turn choice) still never auto-loads.
    client.finish("已核对。")
    monkeypatch.setattr(conversation_skills, "_load", _forbidden)
    pref_view = client.open("查询照明告警")["toolSession"]
    assert "偏好助手 " + method["id"] + "@" + method["version"] in pref_view["system"]
