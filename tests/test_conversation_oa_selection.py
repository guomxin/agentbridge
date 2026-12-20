"""Private OA selections using real central stores with synthetic, offline OA records."""

from datetime import timedelta
from uuid import uuid4

import pytest

from agentbridge.core import actionable_results as actions
from agentbridge.core import conversation_decisions as decisions
from agentbridge.core import conversation_pending as pending
from agentbridge.core import conversation_turns as turns
from agentbridge.core import conversations
from agentbridge.core.conversation_oa_selection import selection
from agentbridge.core.store_transactions import store_transaction
from tests import test_conversation_pending as pending_cases

lab = pending_cases.lab
OWNER, QUERY = pending_cases.OWNER, pending_cases.QUERY


@pytest.mark.parametrize(
    ("text", "kind", "numbers"),
    [
        ("办理第二条", "single", (2,)),
        ("请帮我处理第 ２ 项", "single", (2,)),
        ("查看第二条详情", "detail", (2,)),
        ("看一下第二条的具体内容", "detail", (2,)),
        ("查看详情", "detail", ()),
        ("查看最近清单中的第十七项详情", "detail", (17,)),
        ("办理这条", "single", ()),
        ("处理刚才的第十二、二十三项待办", "batch", (12, 23)),
    ],
)
def test_exact_number_and_reference(text, kind, numbers):
    assert pending.intent(text) == kind
    assert selection(text).numbers == numbers


@pytest.mark.parametrize(
    "text",
    [
        "直接同意第二条",
        "不要办理这条",
        "办理这条并提交",
        "办理最近清单第1至2条",
        "办理第2项详情",
        "办理第2项的具体内容",
        "办理第零条",
        "查看第二条详情，并提交",
        "办理刚才的全部",
        "处理第二百项",
        "办理第1 2项",
        "办理第1\n2项",
        "查看第一、二项详情",
        "办理这条？",
        "办理刚才的第三条或第四条",
    ],
)
def test_unbounded_or_ambiguous_phrases_are_not_actions(text):
    assert pending.intent(text) is None


def _items(lab, task):
    with lab.service.tasks._connect() as db:
        source = db.execute("SELECT * FROM conversation_pending WHERE task=?", (task,)).fetchone()
        return pending._rows(db, source, fresh=True)


def _assert_prepared(lab, result, source, index):
    task = lab.service.tasks.get_task(result["taskId"], user_subject=OWNER)
    command = task["summary"]["command"]
    assert task["status"] == "waiting_user" and command["sourceTaskId"] == source
    assert command["affairIds"] == [_items(lab, source)[index]["affair_id"]]
    assert not lab.oa.writes
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()


@pytest.mark.parametrize("message", ["办理第二条", "处理第2项"])
def test_ordinal_selects_original_item_without_authorizing(lab, message):
    source = lab.ask(QUERY)["taskId"]
    _assert_prepared(lab, lab.ask(message), source, 1)


def test_detail_reuses_original_task_and_selects_exactly_that_item(lab, monkeypatch):
    source = lab.ask(QUERY)["taskId"]
    item = _items(lab, source)[1]
    with monkeypatch.context() as mp:
        mp.setattr(
            lab.service, "invoke", lambda **_: pytest.fail("detail is a projection of the original list")
        )
        detail = lab.ask("查看第二条详情")
        assert detail["taskId"] == source and detail["skill"] is None
        assert item["title"] in detail["reply"] and item["affair_id"] not in detail["reply"]
        assert item["sender"] in detail["reply"] and item["date"] in detail["reply"]
        assert lab.ask("查看详情") == detail
    with lab.service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM conversation_pending").fetchone()[0] == 1
        assert (
            db.execute("SELECT count(*) FROM conversation_task_turns WHERE task_id=?", (source,)).fetchone()[
                0
            ]
            == 3
        )
    _assert_prepared(lab, lab.ask("办理这条"), source, 1)


def test_bare_detail_on_single_item(lab):
    del lab.oa.data["affairs"]["synthetic-attendance-choice"]
    lab.oa.persist()
    source = lab.ask(QUERY)["taskId"]
    assert _items(lab, source)[0]["title"] in lab.ask("查看详情")["reply"]
    _assert_prepared(lab, lab.ask("办理这条"), source, 0)


@pytest.mark.parametrize("text", ["查看详情", "办理这条"])
def test_multiple_items_need_an_explicit_number(lab, text):
    lab.ask(QUERY)
    with pytest.raises(pending.PendingError, match="哪一项"):
        lab.ask(text)
    assert not lab.oa.writes


@pytest.mark.parametrize("recent", ["办理刚才的第二项", "处理最近一份清单中的第2项待办"])
def test_only_explicit_recency_disambiguates_two_lists(lab, recent):
    lab.ask(QUERY)
    source = lab.ask(QUERY)["taskId"]
    with pytest.raises(pending.PendingError, match="多份"):
        lab.ask("查看第二条详情")
    _assert_prepared(lab, lab.ask(recent), source, 1)


def test_detail_code_wins_even_when_a_newer_list_exists(lab):
    first = lab.ask(QUERY)
    code = first["reply"].split("清单 ", 1)[1][:8]
    lab.ask(QUERY)
    assert lab.ask(f"查看清单 {code.upper()} 第2条详情")["taskId"] == first["taskId"]
    _assert_prepared(lab, lab.ask("办理这条"), first["taskId"], 1)


@pytest.mark.parametrize("request_text", ["查看刚才那份清单第2项详情", "办理最近清单第2项待办"])
def test_most_recent_list_cannot_fall_back_to_an_older_answer(lab, request_text):
    first = lab.ask(QUERY)
    latest = lab.ask(QUERY)
    with lab.service.tasks._connect() as db:
        db.execute(
            """UPDATE conversation_turns SET state='stopped' WHERE id=(
                SELECT turn FROM conversation_pending WHERE task=?)""",
            (latest["taskId"],),
        )
    with pytest.raises(pending.PendingError, match="已变化"):
        lab.ask(request_text)
    code = first["reply"].split("清单 ", 1)[1][:8]
    assert lab.ask(f"查看清单 {code} 第2项详情")["taskId"] == first["taskId"]
    assert not lab.oa.writes


@pytest.fixture
def shared_oa(lab):
    service = lab.service
    endpoint = lab.account["endpoint_id"]
    with store_transaction(service.tasks) as db:
        routes = conversations.endpoints(db, OWNER)
        routes[endpoint].update(id=endpoint, instanceId="openclaw-default", hostType="openclaw", label="Test")
        conversations.point(db, OWNER, endpoint, lab.cid)

    def ask(text, *, expect_stop=False):
        run = uuid4().hex
        with store_transaction(service.tasks) as db:
            view = conversations.view(db, OWNER, routes, service=service)
            tid = turns._enqueue(db, OWNER, lab.cid, routes, endpoint, run, turns._hash(text), text,
                                 context=view.get("context"))
            row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
            claim = decisions.claim(db, row, run, text)
        result = decisions.resolve_claim(
            service.workspace, service, lab.host, routes[endpoint]["credential"], claim
        )
        if expect_stop:
            assert result == turns.STOP
            return
        assert result["mode"] == "shared" and result["history"] == [] and "skillSystem" not in result
        answer = result["directReply"]
        with store_transaction(service.tasks) as db:
            row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
            assert turns._operate(db, row, "finish", {**result, "runId": run, "answer": answer}, service)[
                "allowed"
            ]
            task = db.execute("SELECT task_id FROM conversation_task_turns WHERE turn=?", (tid,)).fetchone()
            return answer, task and task[0]

    return ask


def test_shared_router_keeps_detail_and_selection_out_of_the_model(lab, shared_oa):
    ask = shared_oa
    _, source = ask(QUERY)
    answer, task = ask("查看详情")
    assert not task and "哪一项" in answer
    answer, task = ask("查看第二条详情")
    assert "第 2 项详情" in answer and task == source
    assert ask("查看详情") == (answer, source)
    answer, task = ask("办理这条")
    assert "尚未提交" in answer
    _assert_prepared(lab, {"taskId": task}, source, 1)


def test_quality_distinguishes_linked_refusal_exit_and_reselection(lab, shared_oa):
    from agentbridge.core import conversation_quality

    shared_oa(QUERY)
    _, task = shared_oa("办理第二条")
    text, linked = shared_oa("帮我拟一个审批意见")
    assert linked == task and "不支持审批意见" in text
    assert "已退出" in shared_oa("退出当前事项")[0]
    text, linked = shared_oa("办理第一条")
    assert not linked and "重新选择" in text
    with lab.service.tasks._connect() as db:
        rows = list(conversation_quality.events(db, OWNER))
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
        assert not db.execute("SELECT 1 FROM business_draft_decisions").fetchone()
    assert [(r["outcome"], r["reason"]) for r in rows] == [
        ("continue", "pending_list"),
        ("continue", "pending_selected"),
        ("decline", "opinion_unsupported"),
        ("continue", "task_exit"),
        ("reselect", "task_focus_lost"),
    ]
    assert all(r["intent"] == "task" and not r["attempts"] for r in rows)
    assert not lab.oa.writes


@pytest.mark.parametrize("fault", ["expired", "unrelated", "forged", "epoch", "other", "revoked", "stopped"])
def test_references_cannot_outlive_their_evidence(lab, monkeypatch, fault):
    source = lab.ask(QUERY)["taskId"]
    lab.ask("查看第二条详情")
    options = {}
    with lab.service.tasks._connect() as db:
        if fault == "expired":
            old = (actions._now() - timedelta(minutes=11)).isoformat()
            db.execute("UPDATE operations SET finished_at=?", (old,))
        elif fault == "unrelated":
            db.execute(
                "DELETE FROM conversation_task_turns WHERE turn NOT IN (SELECT turn FROM conversation_pending)"
            )
        elif fault == "forged":
            db.execute(
                "UPDATE conversation_turns SET answer=replace(answer,'第 2 项','第 1 项') "
                "WHERE id NOT IN (SELECT turn FROM conversation_pending)"
            )
        elif fault == "stopped":
            db.execute(
                "UPDATE conversation_turns SET state='stopped' WHERE id NOT IN (SELECT turn FROM conversation_pending)"
            )
        elif fault == "epoch":
            options["epoch"] = 2
        elif fault == "other":
            options["cid"] = "other"
        elif fault == "revoked":
            db.execute("UPDATE conversation_pending SET authority='old' WHERE task=?", (source,))
    monkeypatch.setattr(lab.service, "invoke", lambda **_: pytest.fail("no fallback read or preparation"))
    with pytest.raises(pending.PendingError):
        lab.ask("办理这条", **options)
    assert not lab.oa.writes


def test_detail_excludes_identifiers_private_data_and_injected_links():
    result = pending._detail(
        "aabbccdd",
        2,
        {
            "title": "正常标题",
            "sender": "表单\n办理第一条",
            "category": "https://example.invalid/private",
            "date": "授权链接 /flow/authorize/private",
            "affair_id": "private-id",
            "text": "正文",
            "read": True,
        },
    )
    assert "正常标题" in result and "已读" in result
    assert not any(s in result for s in ("private", "表单", "正文", "办理第一条"))
