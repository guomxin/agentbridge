"""Displayed selections across native OA turns with isolated synthetic OA and real central receipts."""
import json
import os
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from tests.support.native_display import direct

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_prepare as forms
from agentbridge.core import conversation_tool_store as store
from agentbridge.core import conversation_workflow_lists as lists, conversations as conv
from tests.support.business_view_acceptance import HTTP_ORIGIN, SeeyonCentralAdapter
from tests.support.full_business_acceptance import FullOaTransport, FullOaWorker
from tests.support.native_tool_scenarios import OWNER
from tests.test_native_actions import _group
from tests.test_native_cross_endpoint import _checked, _hash, _step, conversation  # noqa: F401
from tests.test_native_cross_files import _end

BATCH = forms.KEYS[forms.BATCH]
FIRST, LAST = "nanobot-web", "openclaw-web"


@pytest.fixture
def setup(conversation, tmp_path, monkeypatch):
    service, start, _ = conversation
    rules = [dict(r, autonomy=True, links=True, trustedPrepare=True, trustedCards=True, oa=True)
             for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref=OWNER)
    sid = session["session_id"]
    service.sessions.activate(sid, observed_principal_ref=OWNER)
    service.session_states.save(sid, {"cookies": []})
    oa = FullOaTransport(tmp_path / "synthetic.json")
    service.adapter = service._adapters_by_system["oa"] = SeeyonCentralAdapter(base_url=f"{HTTP_ORIGIN}/seeyon/")
    service._worker_factories_by_system["oa"] = lambda *_: FullOaWorker(oa)
    with service.tasks._connect() as db:
        routes = conv.endpoints(db, OWNER)
    # These two members also start an owner-bound query task.
    for name in (FIRST, LAST):
        route = routes[name]
        with patch("agentbridge.core.tasks.uuid4", return_value=name):
            service.tasks.ensure_endpoint(user_subject=OWNER, token_id=route["credential"],
                agent_host=route["hostType"], endpoint_key=route["key"], client_type="web",
                external_subject=OWNER, conversation_ref="synthetic")
    return SimpleNamespace(service=service, start=start, oa=oa, sid=sid)


def _seed(setup, n=7, *, same=False, long=False):
    for i in range(n):
        uid = f"synthetic-private-{i}"
        setup.oa.add_affair(uid)
        case = setup.oa.data["affairs"][uid]
        if not same:
            case["source"]["title"] += ("长标题" * 10 if long else "") + f"-单据{i}"
        case["detail"]["title"] = case["source"]["title"]
    setup.oa.persist()


def _answer(items):
    return "\n".join(f"{i}. {item['title']} {item['date']}" for i, item in enumerate(items, 1))


def _query(setup, *, limit=7, select=None, shown=True):
    op, view = setup.start(FIRST, "请列出我的 OA 待办")
    view, (out,) = _group(op, view, (lists.PENDING, dict(limit=limit)))
    ref = out.get("resultRef")
    if "text" in out:
        chunks = [out["text"]]
        while out.get("nextOffset"):
            view, (out,) = _group(op, view, ("read_result", dict(resultRef=out["resultRef"], offset=out["nextOffset"])))
            chunks.append(out["text"])
        out = json.loads("".join(chunks))
    source = out["result"]
    items = source["items"] if select is None else [source["items"][i] for i in select]
    if items and len({i["title"] for i in items}) == len(items):
        positions = [i+1 for i in select] if select else list(range(1, len(items)+1))
        direct(setup, op, view, "read_result", dict(resultRef=ref, positions=positions), shown)
    else:
        _end(setup.service, FIRST, op, view, _answer(items) if items else "只显示总数。", shown)
    return source


def _hint(view):
    text = view["toolSession"]["system"]
    assert "synthetic-private" not in text
    if "已展示的 OA 清单" in text:
        hint, = json.loads(text.split("已展示的 OA 清单")[1].splitlines()[1])
        return hint
    return {}


def _only_queries(setup, count):
    with setup.service.tasks._connect() as db:
        assert [r[0] for r in db.execute("SELECT capability_name FROM operations")] == ["oa.workflow.pending.list"] * count
        assert not db.execute("SELECT 1 FROM conversation_actions WHERE kind='card'").fetchone()


@pytest.mark.parametrize("case", ["unparsed", "wrong_basis", "empty", "incomplete", "failed"])
def test_date_filtered_zero_rows_keep_exact_coverage_and_never_widen(setup, case):
    from agentbridge.adapters.seeyon_central import SeeyonReadContractMismatch
    rows = [dict(affair_id=f"private-{i}", title=f"结算单{i}", date="2026-12-29",
                 date_basis="collection_display_date") for i in range(8)]
    if case == "unparsed":
        rows[0]["date"] = "今天 08:30"
    if case == "wrong_basis":
        rows[0].update(date="2026-12-30", date_basis="unknown")
    parsed = dict(items=rows, total=9 if case == "incomplete" else 8, page=0)
    op, view = setup.start(FIRST, "核对 12 月 30 日的结算单")
    args = dict(start_date="2026-12-30", end_date="2026-12-30", keyword="结算单")
    with patch.object(setup.service.adapter, "_fetch_workflow_collection", return_value=parsed) as fetch:
        if case == "failed":
            fetch.side_effect = SeeyonReadContractMismatch("Unverified source")
        view, (out,) = _group(op, view, (lists.PENDING, args))
        fetch.assert_called_once()
        assert str(fetch.call_args.kwargs["start_date"]) == str(fetch.call_args.kwargs["end_date"]) == "2026-12-30"
    if case == "failed":
        assert out["status"] == "unavailable" and "result" not in out
        return
    result = out["result"]
    scope = result["scope"]
    assert result["items"] == [] and "listRef" not in result
    assert scope["requestedRange"] == dict(start="2026-12-30", end="2026-12-30")
    assert scope["complete"] is (case == "empty")
    assert "missing" not in scope
    if case in ("unparsed", "wrong_basis"):
        assert "日期" in scope["notice"] and "不能据此断言" in scope["notice"]
        assert scope["unparsedDateCount"] == int(case == "unparsed")
        assert scope["dateBasisProven"] is (case == "unparsed")
    if case == "incomplete":
        assert "来源未取全" in scope["notice"] and result["coverage"]["hasMore"]
    _only_queries(setup, 1)


@pytest.mark.parametrize("complete", [False, True])
def test_reorder_after_summary_then_cross_host_preview(setup, complete, monkeypatch):
    _seed(setup)
    project = setup.service.adapter._workflow_list_result
    def observed(*args):
        result = project(*args)
        for item in result["items"]:
            item["read"] = False
        if complete:
            result["items"][0].pop("read")
        elif len(result["items"]) > 5:
            next(r for r in result["items"] if r["affair_id"] == "synthetic-private-3")["read"] = True
        return result

    monkeypatch.setattr(setup.service.adapter, "_workflow_list_result", observed)
    source = _query(setup, limit=7 if complete else 5)
    original = source["items"]
    subset = [original[3], original[1]]
    op, view = setup.start("nanobot-telegram", "只核对刚才的已读情况")
    shown = _hint(view)["items"]
    assert [r.get("read") for r in shown] == [r.get("read") for r in original]
    assert _hint(view)["scope"]["fetchedReadStatus"] == dict(
        read=0, unread=6 if complete else 5, unknown=int(complete))
    _end(setup.service, "nanobot-telegram", op, view, "已核对原清单。")
    op, view = setup.start("pi-web", "按原第 4、第 2 项排序")
    assert [r["displayPosition"] for r in _hint(view)["items"]] == list(range(1, len(original)+1))
    direct(setup, op, view, "read_result", dict(resultRef=_hint(view)["resultRef"], positions=[4, 2]))
    op, view = setup.start(LAST, "只用已有结果预览上面两项", turn_limits={"noFetch": True})
    hint = _hint(view)
    assert [(r["sourcePosition"], r["displayPosition"]) for r in hint["items"]] == [(4, 1), (2, 2)]
    assert hint["scope"]["displayed"] == 2
    assert "recheckRef" not in hint and lists.PENDING not in {tool["name"] for tool in view["toolSession"]["tools"]}
    if complete:
        view, preview = _step(op, view, BATCH, dict(mode="preview", listRef=hint["listRef"]))
        assert [r["title"] for r in preview["items"]] == [r["title"] for r in subset]
        _only_queries(setup, 1)
        return
    assert "listRef" not in source and "listRef" not in hint
    assert (hint["scope"]["fetched"], hint["scope"]["total"], hint["scope"]["missing"]) == (5, 7, 2)
    _only_queries(setup, 1)
    _end(setup.service, LAST, op, view, "原清单只取了五条，还有两条未覆盖，需允许补查。")
    setup.oa.add_affair("inserted")
    setup.oa.data["affairs"] = dict(reversed(list(setup.oa.data["affairs"].items())))
    op, view = setup.start(LAST, "可以查全，但只预览那两项")
    ref = _hint(view)["recheckRef"]
    view, fresh = _step(op, view, lists.PENDING, dict(recheckRef=ref))
    assert fresh["scope"]["reordered"] and fresh["scope"]["fetched"] == 8
    assert [r["originalPosition"] for r in fresh["items"]] == [4, 2]
    assert fresh["items"][0]["readStatusChanged"]
    view, preview = _step(op, view, BATCH, dict(mode="preview", listRef=fresh["listRef"]))
    assert [r["title"] for r in preview["items"]] == [r["title"] for r in subset]
    _only_queries(setup, 2)


@pytest.mark.parametrize("mode", ["preview", "prepare"])
@pytest.mark.parametrize("fault", ["duplicate", "hidden", "partial"])
def test_selection_is_atomic_and_does_not_acquire_unseen_items(setup, mode, fault):
    _seed(setup)
    source = _query(setup, select=[2, 0], limit=5 if fault == "partial" else 7)
    op, view = setup.start(LAST, "核对刚才的选择")
    hint = _hint(view)
    refs = [r["rowRef"] for r in hint["items"]]
    if fault == "hidden":
        refs.append(source["items"][1]["rowRef"])
    elif fault == "duplicate":
        refs.append(refs[-1])
    args = dict(mode=mode, listRef=hint.get("listRef", hint["recheckRef"]), rowRefs=refs)
    view, (result,) = _group(op, view, (BATCH, args))
    assert result["status"] == "invalid_arguments" and not result["executed"]
    _only_queries(setup, 1)


@pytest.mark.parametrize("footer", [
    "接下来可以：\n1. 看详情\n2. 办理",
    "后续步骤：\n4. 查看详情\n5. 批量预览",
    "### **下一步建议**\n\n**1.** 查看材料\n**2.** 准备核对卡",
])
def test_numbered_next_steps_preserve_only_the_displayed_workflows(setup, footer):
    _seed(setup, n=5)
    op, view = setup.start(FIRST, "列出我的待办")
    view, (out,) = _group(op, view, (lists.PENDING, dict(limit=7)))
    selected = [out["result"]["items"][i] for i in (3, 0, 2)]
    direct(setup, op, view, "read_result", dict(resultRef=out["resultRef"], positions=[4, 1, 3]))
    op, view = setup.start(FIRST, "补充说明")
    _end(setup.service, FIRST, op, view, _answer(selected) + "\n" + footer)
    op, view = setup.start(LAST, "按显示的顺序预览上面三项，不建卡")
    hint = _hint(view)
    assert "recheckRef" in hint
    assert [r["sourcePosition"] for r in hint["items"]] == [4, 1, 3]
    view, result = _step(op, view, BATCH, dict(mode="preview", listRef=hint["listRef"]))
    assert [r["title"] for r in result["items"]] == [r["title"] for r in selected]
    assert result["preview"] and not result["submitted"]
    _only_queries(setup, 1)


@pytest.mark.parametrize("footer", [
    "接下来可以：\n1. 看详情\n2. {other}",
    "后续步骤：\n4. 查看详情\n5. 未核实的事项",
    "1. 看详情\n2. 办理",
    "第二组待办：\n1. {other}\n2. 办理",
])
def test_ambiguous_second_list_cannot_authorize_a_group_preview(setup, footer):
    _seed(setup, n=4)
    op, view = setup.start(FIRST, "列出我的待办")
    view, result = _step(op, view, lists.PENDING, dict(limit=7))
    text = _answer(result["items"][:3]) + "\n" + footer.format(other=result["items"][3]["title"])
    _end(setup.service, FIRST, op, view, text)
    op, view = setup.start(LAST, "按刚才的清单整组预览")
    hint = _hint(view)
    assert "recheckRef" not in hint
    if "listRef" in hint:
        view, (result,) = _group(op, view, (BATCH, dict(mode="preview", listRef=hint["listRef"])))
        assert result["status"] == "invalid_arguments" and not result["executed"]
    _only_queries(setup, 1)


def test_recheck_after_bulleted_explanation_and_repeated_limit(setup):
    _seed(setup)
    source = _query(setup, select=[3, 1], limit=5)
    op, view = setup.start(LAST, "不重查，能预览吗？", turn_limits={"noFetch": True, "previewOnly": True})
    shown = [item["title"] for item in _hint(view)["items"]]
    assert shown == [source["items"][n]["title"] for n in (3, 1)]
    _end(setup.service, LAST, op, view, "还缺 2 项。原候选如下。\n" + "\n".join("- " + title for title in shown))
    op, view = setup.start(LAST, "允许查全，只预览短名单。", turn_limits={"previewOnly": True})
    ref = _hint(view)["recheckRef"]
    assert "只传该清单的 recheckRef" in view["toolSession"]["system"]
    view, (refused,) = _group(op, view, (lists.PENDING, dict(recheckRef=ref, keyword="新条件")))
    assert not refused["executed"] and "只传" in refused["constraint"]
    _only_queries(setup, 1)
    view, fresh = _step(op, view, lists.PENDING, dict(recheckRef=ref, limit=100))
    view, preview = _step(op, view, BATCH, dict(mode="preview", listRef=fresh["listRef"]))
    assert [r["title"] for r in preview["items"]] == shown
    _only_queries(setup, 2)


@pytest.mark.parametrize("change", ["removed", "changed", "still_partial"])
def test_recheck_never_substitutes_a_different_target(setup, change):
    _seed(setup)
    _query(setup, select=[3, 1], limit=5)
    case = setup.oa.data["affairs"]["synthetic-private-1"]
    if change == "removed":
        case["processed"] = True
    elif change == "changed":
        case["source"]["sender"] = "更改后的发送人"
    else:
        setup.oa.data["fault"] = "pending_partial"
    op, view = setup.start(LAST, "只刷新原两项")
    view, result = _step(op, view, lists.PENDING, dict(recheckRef=_hint(view)["recheckRef"]))
    assert "listRef" not in result and result["scope"]["notice"]
    if change != "still_partial":
        assert result["scope"]["changes"][0]["sourcePosition"] == 2
    _only_queries(setup, 2)


@pytest.mark.parametrize("n", [45, 100, 101])
def test_displayed_index_uses_real_paging_and_ordinary_snapshots_omit_handles(setup, n):
    _seed(setup, n, long=True)
    original = _query(setup, limit=100)
    op, view = setup.start(LAST, "核对末项")
    hint = _hint(view)
    assert "resultRef" in hint and "items" not in hint
    view, directory = _step(op, view, "list_results", {})
    displayed, = [r for r in directory["items"] if r.get("displayedRows")]
    snapshot, = [r for r in directory["items"] if not r.get("displayedRows")]
    assert displayed["resultRef"] == hint["resultRef"]
    view, (page,) = _group(op, view, ("read_result", dict(resultRef=snapshot["resultRef"])))
    assert not {"rowRef", "listRef"}.intersection(page["availableFields"])
    offset, chunks = 0, []
    while offset is not None:
        args = dict(resultRef=hint["resultRef"], offset=offset, fields=["rowRef", "displayPosition"])
        view, (page,) = _group(op, view, ("read_result", args))
        chunks.append(page["text"])
        offset = page["nextOffset"]
    last = json.loads("".join(chunks))["items"][-1]
    assert last == dict(rowRef=original["items"][-1]["rowRef"], displayPosition=min(n, 100))
    if n > 100:
        assert "listRef" not in hint and "listRef" not in original
    else:
        view, preview = _step(op, view, BATCH, dict(mode="preview", listRef=hint["listRef"], rowRefs=[last["rowRef"]]))
        assert preview["items"][0]["title"] == original["items"][-1]["title"]
    _only_queries(setup, 1)


@pytest.mark.parametrize("fault", ["same_title_date", "count", "unseen", "login", "no_history"])
def test_no_authority_from_ambiguous_absent_or_expired_displays(setup, fault):
    _seed(setup, 2, same=fault == "same_title_date")
    source = _query(setup, select=[] if fault == "count" else None, shown=fault != "unseen")
    if fault == "login":
        setup.service.sessions.mark_expired(setup.sid)
        setup.service.sessions.activate(setup.sid, observed_principal_ref=OWNER)
    op, view = setup.start(LAST, "办理第二条", turn_limits={"noHistory": True} if fault == "no_history" else None)
    assert not _hint(view) and source["listRef"] not in view["toolSession"]["system"]
    _only_queries(setup, 1)


@pytest.mark.parametrize("limit", ["previewOnly", "noFetch"])
def test_mark_read_limits_hold_for_valid_original_row_even_with_explicit_words(setup, limit):
    _seed(setup, 2)
    source = _query(setup)
    ref = source["items"][1]["rowRef"]
    op, view = setup.start(LAST, "查看第二项全文和意见，我同意标为已读", turn_limits={limit: True})
    names = {entry["name"] for entry in view["toolSession"]["tools"]}
    assert not names.intersection({"oa_workflow_detail_get", "oa_workflow_opinions_list", "oa_workflow_state_get"})
    if limit == "noFetch":
        assert not names.intersection({"oa_workflow_history_query", "oa_workflow_history_next"})
    else:
        query = next(t for t in view["toolSession"]["tools"] if t["name"] == "oa_workflow_history_query")
        assert "list_only" in query["parameters"]["required"]
        assert query["parameters"]["properties"]["list_only"]["enum"] == [True]
    with patch.object(setup.service, "invoke") as downstream:
        calls = [dict(key=key, nativeId=uuid4().hex, callId=uuid4().hex, args=args) for key, args in (
            ("oa_workflow_detail_get", dict(rowRef=ref, readThrough=True)),
            ("oa_workflow_opinions_list", dict(rowRef=ref)))]
        reply = op("toolStep", **_checked(op, view), batchId=uuid4().hex, calls=calls)
        assert reply["mode"] == "stop" and not reply["allowed"]
        downstream.assert_not_called()
    _only_queries(setup, 1)


@pytest.mark.parametrize("key", ["oa_workflow_detail_get", "oa_workflow_opinions_list"])
def test_prior_display_restores_exact_reference_for_direct_read(setup, key):
    _seed(setup)
    source = _query(setup, select=[3, 1])
    op, view = setup.start("pi-telegram", "查看第二条")
    row_ref = _hint(view)["items"][1]["rowRef"]
    assert row_ref == source["items"][1]["rowRef"]
    with patch.object(setup.service, "invoke", wraps=setup.service.invoke) as read:
        view, (result,) = _group(op, view, (key, dict(rowRef=row_ref)))
        read.assert_called_once()
        assert read.call_args.kwargs["arguments"]["affair_id"] == "synthetic-private-1"
    assert result["status"] == "succeeded" and result["result"]["rowRef"] == row_ref
    assert result["result"]["mayMarkRead"] is True
    answer = "已查看原第二项。"
    assert op("finish", **_checked(op, view), answer=answer)["allowed"]
    proof = dict(answerHash=_hash(answer), presentationVersion=3)
    receipt = op("deliver", **proof)
    assert receipt["allowed"]
    assert op("present", **proof, displayHash=receipt["displayHash"], messageIds=[setup.start.next_message()],
              complete=True, partCount=1)["allowed"]
    with setup.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_actions").fetchone()
        assert [r[0] for r in db.execute("SELECT capability_name FROM operations")] == [
            "oa.workflow.pending.list", key.replace("_", ".")]


@pytest.mark.parametrize("second", [599, 600, 899, 900, 901])
def test_operation_deadline_is_independent_of_display_lifetime(setup, monkeypatch, second):
    _seed(setup, 3)
    original = _query(setup, select=[2, 0])
    with setup.service.tasks._connect() as db:
        rec, = db.execute("SELECT * FROM conversation_tool_resume")
        saved = store.unseal(setup.service, dict(turn="resume/" + rec["turn"], sealed=rec["sealed"]))
        view, = saved["workflowLists"].values()
    instant = view["until"] + second - 600 if second < 899 else view["expires"] + second - 900
    monkeypatch.setattr(lists, "time", SimpleNamespace(time=lambda: instant))
    op, opened = setup.start(LAST, "核对上轮清单")
    hint = _hint(opened)
    assert bool(hint) == (second < 900)
    assert ("listRef" in hint) == (second < 600)
    if 600 <= second < 900:
        assert "超过" in hint["scope"]["notice"] and hint["recheckRef"] != original["listRef"]
        opened, (refused,) = _group(op, opened, (BATCH, dict(listRef=original["listRef"], mode="preview")))
        assert refused["status"] == "invalid_arguments"
    _only_queries(setup, 1)


def test_explicit_older_display_can_be_read_without_merging_the_new_order(setup):
    _seed(setup, 3)
    original = _query(setup, select=[2, 0])
    op, view = setup.start(LAST, "现在只看其中第一条")
    direct(setup, op, view, "read_result", dict(resultRef=_hint(view)["resultRef"], positions=[1]))
    op, view = setup.start(LAST, "单独核对第一份清单")
    latest = _hint(view)
    assert len(latest["items"]) == 1
    view, lookup = _step(op, view, "search_context", dict(query="请列出我的 OA 待办"))
    item, = lookup["items"]
    view, history = _step(op, view, "read_context", dict(contextRef=item["contextRef"], fields=["results"]))
    prior, = history["displayedTargets"]
    assert prior["listRef"] != latest["listRef"]
    assert [r["sourcePosition"] for r in prior["items"]] == [3, 1]
    for hint in [prior, latest]:
        view, preview = _step(op, view, BATCH, dict(mode="preview", listRef=hint["listRef"]))
        assert [r["title"] for r in preview["items"]] == [r["title"] for r in hint["items"]]
    _only_queries(setup, 1)


def test_read_only_scope_retains_detail_refs_without_preparation(setup, monkeypatch):
    rules = [dict(r, trustedPrepare=False) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    _seed(setup, 2)
    source = _query(setup)
    op, view = setup.start(LAST, "查看原第二项意见")
    hint = _hint(view)
    assert "listRef" not in source and "listRef" not in hint
    assert BATCH not in {t["name"] for t in view["toolSession"]["tools"]}
    view, (result,) = _group(op, view, ("oa_workflow_opinions_list", dict(rowRef=hint["items"][1]["rowRef"])))
    assert result["status"] == "succeeded" and result["result"]["mayMarkRead"]
    with setup.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_actions").fetchone()
        assert [r[0] for r in db.execute("SELECT capability_name FROM operations")] == [
            "oa.workflow.pending.list", "oa.workflow.opinions.list"]
