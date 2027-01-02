"""Paired, synthetic OA. A scope request must never reach an ordinary model."""

import json

import pytest

from tests import test_conversation_task_choices as cases

lab, shared_oa, chats = cases.lab, cases.shared_oa, cases.chats
QUERY = "查看OA待办"
ALL = "处理上面的所有补签申请"


def seed(lab):
    lab.oa.data["affairs"].clear()
    for i, kind in enumerate(["leave"] + ["missed_punch"] * 3 + ["weekly_report"] * 4, 1):
        lab.oa.add_affair(f"synthetic-{i}", profile=kind)


def test_web_and_telegram_scope(lab, shared_oa, chats):
    seed(lab)
    _, first = shared_oa(QUERY)
    cases.displayed(lab)
    web = shared_oa(ALL + "单")[0]
    cases.displayed(lab)
    second = chats(QUERY)
    assert second.task and second.task != first
    tg = chats(ALL).text
    for answer in (web, tg):
        assert "清单" in answer and "粘贴" not in answer
    with lab.service.tasks._connect() as db:
        reasons = [
            json.loads(row[0])["decision"]["reason"]
            for row in db.execute("SELECT options FROM conversation_turn_contexts ORDER BY rowid")
        ]
        assert reasons[::2] == ["pending_list"] * 2
        assert all(reason.startswith("pending_") for reason in reasons[1::2])
        assert not db.execute("SELECT 1 FROM conversation_pending WHERE profile!='query'").fetchone()
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
    assert not lab.oa.writes


@pytest.mark.parametrize(
    "text",
    [
        "如何办理补签",
        "不要办理补签",
        "帮我处理一下这段文字",
        "解释“处理全部补签”",
        "除了第1 2条其他都办",
        "处理所有补签并提交",
        "处理全部补签？",
        "办理产品",
        "办理产品审批单并直接同意",
    ],
)
def test_not_scope(text):
    from agentbridge.core.conversation_oa_selection import scope_request

    assert scope_request(text) is None


def test_scope_without_query(lab, shared_oa):
    assert "查询" in shared_oa(ALL)[0]
    assert not lab.oa.writes


@pytest.mark.parametrize("profile,query,title", [
    ("product_initiation", "产品审批单", "产品立项审批单"),
    ("research_project", "研发项目立项书", "研发项目立项书"),
    ("config_library", "配置库申请单", "配置库申请单"),
])
def test_workflow_previews_only_the_matching_rows_and_requires_selection(lab, shared_oa, profile, query, title):
    lab.oa.data["affairs"].clear()
    for n, kind in enumerate((profile, "leave", profile), 1):
        lab.oa.add_affair(f"synthetic-{n}", profile=kind)
    shared_oa(QUERY)
    cases.displayed(lab)
    preview, _ = shared_oa(f"办理待办里的{query}")
    assert "匹配 2 项" in preview and "第 1、3 项待办" in preview
    assert title in preview and "请假" not in preview
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_pending WHERE profile!='query'").fetchone()
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
    assert not lab.oa.writes


def confirm_text(lab, answer):
    import re

    prefix = cases.cases.view(lab)["messages"][-1]["oaRows"]["prefix"]
    assert re.fullmatch("办理候选 [a-f0-9]{16}", prefix) and prefix not in answer
    match = re.search(r"「办理候选( 第 .+? 项待办)」", answer)
    assert match, answer
    return prefix + match[1]


@pytest.mark.parametrize("direction", ["web", "tg"])
def test_scope_verified_selection(lab, shared_oa, chats, direction):
    seed(lab)
    _, task = shared_oa(QUERY)
    cases.displayed(lab)
    first = shared_oa(ALL)[0]
    assert "匹配 3 项" in first
    old = confirm_text(lab, first)
    cases.displayed(lab)
    newer = chats(QUERY)
    preview = chats(ALL + "单")
    assert "匹配 3 项" in preview.text
    command = confirm_text(lab, preview.text)
    assert "2、3、4" in command
    assert shared_oa(old)[1] is None
    assert shared_oa(command.replace("2、3、4", "1、2"))[1] is None
    cases.displayed(lab)
    shortened = command.replace("2、3、4", "2、4")
    if direction == "tg":
        r = chats(shortened)
        answer, batch = r.text, r.task
    else:
        answer, batch = shared_oa(shortened)
    assert batch and batch != task, answer
    created = lab.service.tasks.get_task(batch, user_subject=cases.OWNER)
    assert created["status"] == "waiting_user"
    assert created["summary"]["command"]["sourceTaskId"] == newer.task
    assert created["summary"]["command"]["affairIds"] == ["synthetic-2", "synthetic-4"]
    cases.displayed(lab)
    chats(shortened)
    with lab.service.tasks._connect() as db:
        assert (
            db.execute("SELECT COUNT(*) FROM conversation_pending WHERE profile!='query'").fetchone()[0] == 1
        )
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
    assert not lab.oa.writes


def test_changed_and_read_only(lab, shared_oa, chats):
    seed(lab)
    shared_oa(QUERY)
    cases.displayed(lab)
    assert "办理候选" not in chats("只看补签申请").text
    lab.oa.add_affair("different", profile="missed_punch")
    chats(QUERY)
    assert "多份" in chats(ALL).text
    assert not lab.oa.writes


def test_scopes_require_every_receipt_and_exact_objects():
    from itertools import product
    from tests.support.conversation_matrix_scopes import verify

    labels = list("abcdef")
    rows = [
        dict(source=a, target=b, positions=[2, 3, 4], expected=[2, 3, 4], sameTask=True, complete=True)
        for a, b in product(labels, repeat=2)
    ]
    verify(rows, labels)
    for broken in (
        rows[:-1],
        rows[:-1] + rows[:1],
        *[
            rows[:-1] + [dict(rows[-1], **mutation)]
            for mutation in (dict(complete=False), dict(positions=[1, 2, 3]), dict(sameTask=False))
        ],
    ):
        with pytest.raises(ValueError):
            verify(broken, labels)


def test_saved_range_revision_has_no_prepare(lab, shared_oa, chats):
    seed(lab)
    listing, task = shared_oa(QUERY)
    cases.displayed(lab)
    code = lab.list_code(dict(taskId=task, reply=listing))
    saved = chats(f"同步清单 {code} 第 2、3、4 项待办")
    first = confirm_text(lab, saved.text)
    second = confirm_text(lab, shared_oa(first.replace("办理", "同步").replace("2、3、4", "2、4"))[0])
    assert second != first and "2、4" in second
    cases.displayed(lab)
    assert not chats(first).task
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_pending WHERE profile!='query'").fetchone()
        assert db.execute("SELECT COUNT(*) FROM conversation_candidates").fetchone()[0] == 2


pair, editor = cases.pair, cases.editor


@pytest.mark.parametrize("gap", [98, 99, 100, 101])
def test_quoted_list_cannot_become_latest_by_leaving_window(lab, shared_oa, gap):
    from tests import test_conversation_presentation as web

    page, old, first, _, _ = web._lists(lab, shared_oa, gap)
    active = web._render(lab, page, 1)
    historic = web._render(lab, old, 2, visible=[first])
    ctx = dict(active, quotation=historic, reply=first)
    before = len(lab.service.tasks.list_tasks(user_subject=cases.OWNER))
    answer, task = web.cases.run(lab, web.cases.queued(lab, "办理最近清单第二条", context=ctx))
    assert not task and "最近清单不同" in answer
    assert len(lab.service.tasks.list_tasks(user_subject=cases.OWNER)) == before


def test_other_page_selection_during_review_cannot_change_either_card(lab, pair, monkeypatch):
    from tests import test_conversation_presentation as web
    from agentbridge.core import conversation_lifecycle as lifecycle

    app, a, sid, b, sid_b = pair
    view = web.cases.view(lab)
    view["context"] = web._render(lab, view, 1, page="0")
    event = web._focus(view, 0, a)
    assert web._workspace(lab, **event)["recorded"]
    request = web.cases.queued(lab, "帮我拟意见", context=event["context"])
    read = lifecycle._oa_fields
    changes = []

    def concurrent(*args):
        fields = read(*args)
        current = web.cases.view(lab)
        changes.append(web._workspace(lab, **web._focus(current, 1, b))["recorded"])
        return fields

    monkeypatch.setattr(lifecycle, "_oa_fields", concurrent)
    before = [app.open(i)["state"] for i in (sid, sid_b)]
    answer, _ = web.cases.run(lab, request)
    assert changes == [True] and "未覆盖" in answer
    for key in ("revision", "values"):
        assert [app.open(i)["state"][key] for i in (sid, sid_b)] == [state[key] for state in before]


def test_reply_to_preview_by_row_numbers_only(lab, shared_oa, chats):
    seed(lab)
    chats(QUERY)
    preview = chats(ALL)
    assert "办理候选 第 2、3、4 项待办" in preview.text
    selected = chats("办理候选 第 2、4 项待办", reply=preview.mid)
    assert selected.task and "原清单第 2 项" in selected.text
    assert not lab.oa.writes
