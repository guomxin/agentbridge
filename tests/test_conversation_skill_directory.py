"""Shared Web and Telegram controls with synthetic, permission-scoped sources."""

from datetime import datetime
from hashlib import sha256

import pytest

from agentbridge.core import conversation_skill_directory as directory, conversation_turns, conversations
from agentbridge.core import conversation_decisions as decisions
from agentbridge.core.store_transactions import store_transaction
from agentbridge.workspace.skill_choice import host_message
from tests import test_conversation_skills as skills
from tests.test_conversation_heads import HOST, OWNER, ROUTE, TG, client, gateway
from tests.test_conversation_log_followups import chat

lab = skills.lab
QUERY = "请总结人员编号17上周的工作日志"


@pytest.mark.parametrize("use_picker", [True, False])
def test_this_turn_source_confirms_week_and_survives_a_later_date_change(chat, lab, use_picker):
    prompt = QUERY if use_picker else host_message(skills.MODE, QUERY)
    result = chat(prompt, "一周工作", choose=skills.MODE if use_picker else None,
                  admitted_at=datetime.fromisoformat("2026-08-31T10:00:00+08:00"))
    assert "skillSystem" in result and len(lab.queries) == 1
    assert lab.queries[0]["arguments"]["start_date"] == "2026-08-24"
    chat("换成昨天", "昨日工作", reply=1, admitted_at=datetime.fromisoformat("2026-08-31T10:05:00+08:00"))
    assert len(lab.queries) == 2 and lab.queries[1]["arguments"]["start_date"] == "2026-08-30"


def test_default_or_inferred_source_cannot_confirm_a_week_and_empty_scope_never_expands(lab):
    for preference in (skills.MODE, None):
        assert "本轮选择来源" in lab.ask(QUERY, preference=preference)["reply"]
    for selector in (skills.MODE, None):
        question = "请总结另一个日志库中人员编号17上周的工作日志"
        assert lab.ask(question if selector else host_message(skills.MODE, question), selector)["reply"]
    assert not lab.queries
    empty = lab.ask("请总结人员编号17在2026-08-29的工作日志", skills.MODE)
    assert "共读取 0 条日志" in empty["instructions"] and "不自动扩大查询" in empty["instructions"]
    assert len(lab.queries) == 1


def test_authorized_directory_is_copyable_and_checks_each_source_again_after_revocation(lab):
    assert "查看助手详情" in lab.ask("查看可用助手")["reply"]
    info = lab.ask("查看助手详情 log-review")["reply"]
    assert "合成日志库" in info and "模式：review" in info and "来源：" + skills.SOURCE in info
    assert "生成周报草稿" in info and "补查本周日志核对后续" in info
    command = next(line for line in info.splitlines() if line.startswith("只使用技能 ID"))
    assert not lab.queries and not lab.service.skills.load_history(skills.OWNER)
    prompt = command.replace("____", "17")
    assert lab.ask(prompt)["skill"]["source_id"] == skills.SOURCE
    store = lab.service.skills
    config = store.config("user:" + skills.OWNER)
    config["value"].pop("log-review")
    store.save("user:" + skills.OWNER, config["value"], expected_revision=config["revision"],
               actor="fixture", reason="撤销该助手")
    assert "来源：" not in lab.ask("查看助手详情 log-review")["reply"]
    assert lab.ask(prompt)["reply"] and len(lab.queries) == 1


def test_details_limit_each_page_and_never_offer_other_profile_sources_or_old_versions():
    sources = [f"records-{n}" for n in range(7)]
    catalog = {"items": [{"id":"log-review", "name":"样本", "assigned":True, "version":"1.0.0",
                          "profiles":{"review":{"needs_source":True,"sources":sources},
                                      "blocked":{"available":False,"sources":["hidden"]}}}],
               "source_names":{"hidden":"不可披露", **dict.fromkeys(sources, "已授权")}}
    first = directory.details(catalog, "查看助手详情 log-review")
    second = directory.details(catalog, "查看助手详情 log-review@1.0.0 第2页")
    assert first.count("只使用技能 ID") == 5 and second.count("只使用技能 ID") == 2
    assert "hidden" not in first + second and "不可披露" not in first + second
    assert "只使用技能 ID" not in directory.details(catalog, "查看助手详情 log-review@0.9.0")
    stale = {**skills.MODE, "version":"1.0.0", "source_id":"hidden"}
    assert directory.labels(catalog, stale)["skillInvalid"]
    assert "不可披露" not in directory.preference_text(catalog, stale)


def test_stale_default_is_redacted_and_reset_is_separate_from_replies(chat, lab):
    with store_transaction(lab.service.tasks) as db:
        cid = conversations.cursor(db, skills.OWNER)["active"]
        decisions.set_preference(db, skills.OWNER, cid, {**skills.MODE, "source_id":"gone"})
        view = conversations.view(db, skills.OWNER, conversations.endpoints(db, skills.OWNER), service=lab.service)
        entry = next(row for row in view["conversations"] if row["id"] == cid)
        assert entry["skillChoice"] == {"unavailable":True} and entry["skillInvalid"]
        assert "gone" not in str(entry)
    assert directory.RESET in chat("查看会话默认助手")["directReply"]
    assert directory.RESET in chat("请总结昨天人员编号17的工作日志")["directReply"]
    assert "未更改设置" in chat(directory.RESET, reply=1)["directReply"]
    assert "已恢复" in chat(directory.RESET)["directReply"]
    assert "正在自动匹配" in chat("查看会话默认助手")["directReply"]
    assert not lab.queries


def _telegram(client, text, *, after_receive=None):
    assert client.receive(1, inputHash=sha256(text.encode()).hexdigest())["mode"] == "shared"
    if after_receive:
        after_receive()

    def call(action, **kw):
        return conversation_turns.host_call(
            client.store, OWNER, client.token, HOST, action,
            dict(endpointKey=TG, requestKey="tg:*:10101:1", routeRef=ROUTE, runId="r", **kw), service=client.service,
        )

    opened = call("open", message=text, hasExtras=False, skillProtocol=1, contextProtocol=1)
    answer = opened["directReply"]
    assert "skillSystem" not in opened and not opened.get("proposals")
    assert call("finish", answer=answer, turnId=opened["turnId"], snapshotId=opened["snapshotId"])["allowed"]
    return answer


def test_telegram_details_are_direct_and_do_not_grant_or_read_other_sources(client):
    client.start()
    with skills.scenario(client.service, OWNER, expanded=True) as scenario:
        scenario.select({})
        answer = _telegram(client, "查看助手详情 log-review")
        assert "模式：review" in answer and "来源：" + skills.SOURCE in answer
        assert "skill_read_restricted" not in answer and not scenario.queries
        assert not client.service.skills.load_history(OWNER)


@pytest.mark.parametrize("changed", [False, True])
def test_telegram_can_reset_only_the_same_active_preference_as_at_admission(client, changed):
    view = client.start()
    cid = view["activeId"]
    setting = dict(conversationId=cid, expectedRevision=view["revision"])
    client.read("preference", **setting, skillChoice={"disabled":True})
    update = lambda: client.read("preference", **setting, skillChoice=None)
    answer = _telegram(client, directory.RESET, after_receive=update if changed else None)
    assert ("未更改设置" if changed else "已恢复") in answer
    assert not next(row for row in client.read()["conversations"] if row["id"] == cid)["skillChoice"]
