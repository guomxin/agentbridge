"""The native call, source and actual end-point receipt jointly prove list order."""

import pytest

from agentbridge.core import conversation_tool_display as display
from tests.support.native_display import direct as _direct
from tests.test_native_cross_endpoint import _checked
from tests.test_native_workflow_lists import (
    setup, conversation, _seed, _hint, _group, _only_queries, lists, BATCH, FIRST, LAST,
)


@pytest.mark.parametrize("prompt", ["列清单", "把标题用分隔符连起来，最后附上一句说明"])
def test_format_is_a_host_decision_and_ordinary_reads_return_to_the_model(setup, prompt):
    _seed(setup, 2)
    op, view = setup.start(FIRST, prompt)
    session = view["toolSession"]
    tool = next(tool for tool in session["tools"] if tool["name"] == lists.PENDING)
    assert "固定表格" in tool["parameters"]["properties"]["display"]["description"]
    assert "定制勿传" in tool["parameters"]["properties"]["display"]["description"]
    assert "省略 display" in session["system"]
    assert "普通清单查询默认传 display=list" in session["system"]
    view, (result,) = _group(op, view, (lists.PENDING, dict(limit=10)))
    assert view["mode"] == "continue" and len(result["result"]["items"]) == 2
    answer = " / ".join(item["title"] for item in result["result"]["items"])
    assert op("finish", **_checked(op, view), answer=answer)["allowed"]
    _only_queries(setup, 1)


@pytest.mark.parametrize("endpoint", ["openclaw-web", "openclaw-telegram", "nanobot-web",
                                      "nanobot-telegram", "pi-web", "pi-telegram"])
@pytest.mark.parametrize("reverse", [False, True])
def test_grouped_list_requests_return_both_results_and_cannot_finish_with_one(
        conversation, monkeypatch, endpoint, reverse):
    from tests.test_native_direct_delivery import CASES, _fixtures
    from tests.test_native_cross_files import _end
    service, start, _ = conversation
    skill, _, _, _, names = _fixtures(service, monkeypatch, "T101")
    db = CASES["T108"][0]
    op, view = start(endpoint, "列出可用的助手和数据库")
    calls = [(skill, {"display": "list"}), (db, {"display": "list"})]
    if reverse:
        calls.reverse()
    view, results = _group(op, view, *calls)
    methods, databases = results[::-1] if reverse else results
    source = databases["result"]["sources"][0]["name"]
    assert databases["result"]["database_page"] == dict(count=1, names=[source])
    assert methods["items"][0]["name"] == names[0] and source == "合成日志库"
    assert "未直接展示" in view["toolSession"]["system"]
    view, _ = _group(op, view, calls[0])
    view, (invalid,) = _group(op, view, ("read_result", dict(
        resultRef=methods["resultRef"], display="list", positions=[1])))
    assert invalid["reason"] == "invalid_display" and not invalid["executed"]
    view, _ = _group(op, view, ("read_result", dict(resultRef=methods["resultRef"], display="list")))
    answer = names[0] + " / " + source
    _end(service, endpoint, op, view, answer, True)
    _, followup = start(endpoint, "按刚才的顺序")
    assert "原端已展示的目录或计划" not in followup["toolSession"]["system"]


@pytest.mark.parametrize("endpoint", ["openclaw-web", "openclaw-telegram", "nanobot-web",
                                      "nanobot-telegram", "pi-web", "pi-telegram"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("first_list", [False, True])
def test_serial_direct_list_cannot_silently_drop_the_first_directory(
        conversation, monkeypatch, endpoint, reverse, first_list):
    from tests.test_native_direct_delivery import CASES, _fixtures
    from tests.test_native_cross_files import _end
    service, start, _ = conversation
    skill, _, _, _, names = _fixtures(service, monkeypatch, "T101")
    db = CASES["T108"][0]
    first, second = (db, skill) if reverse else (skill, db)
    op, view = start(endpoint, "请分别列出业务助手和数据库")
    # Production OpenClaw selected list on its very first call. A format
    # preference alone must leave room for the second query on all hosts.
    first_args = dict(display="list") if first_list else ({} if reverse else dict(display="data"))
    view, (a,) = _group(op, view, (first, first_args))
    assert view["mode"] == "continue"
    view, (b,) = _group(op, view, (second, dict(display="list", onlyResult=True)))
    methods, sources = (b, a) if reverse else (a, b)
    assert methods["items"][0]["name"] == names[0]
    assert sources["result"]["database_page"] == dict(count=1, names=["合成日志库"])
    assert sources["result"]["sources"][0]["name"] == "合成日志库"
    assert "未直接展示" in view["toolSession"]["system"]
    _end(service, endpoint, op, view, names[0] + " / 合成日志库", True)


def test_intermediate_directory_does_not_prevent_a_single_terminal_list(conversation, monkeypatch):
    from types import SimpleNamespace
    from tests.test_native_direct_delivery import CASES, _fixtures
    service, start, _ = conversation
    skill, _, _, _, _ = _fixtures(service, monkeypatch, "T101")
    op, view = start("openclaw-web", "助手目录仅作参考，最终只列出数据库")
    view, (ref,) = _group(op, view, (skill, {"display": "context"}))
    assert ref["items"]
    answer = _direct(SimpleNamespace(service=service), op, view, CASES["T108"][0], {"onlyResult": True})
    assert "合成日志库" in answer and "可用业务助手" not in answer


def test_directory_delivery_scope_is_explicit_and_local_only():
    from agentbridge.core.conversation_tool_scope import adapter_args
    for key in (display.DATABASE, display.catalog.CATALOG):
        assert adapter_args(dict(key=key, args=dict(display="list", onlyResult=True))) == {}
        for args in (dict(onlyResult=True), dict(display="data", onlyResult=True),
                     dict(display="context", onlyResult=True), dict(display="list", onlyResult=1)):
            with pytest.raises(ValueError):
                adapter_args(dict(key=key, args=args))
    for key in (lists.PENDING, "read_result", display.catalog.DETAIL):
        with pytest.raises(ValueError):
            adapter_args(dict(key=key, args=dict(display="list", onlyResult=True)))


@pytest.mark.parametrize("reverse", [True, False])
def test_uncommitted_directory_can_be_presented_after_checking_scope(conversation, monkeypatch, reverse):
    from types import SimpleNamespace
    from tests.test_native_direct_delivery import CASES, _fixtures
    service, start, _ = conversation
    skill, _, _, _, names = _fixtures(service, monkeypatch, "T101")
    key = CASES["T108"][0] if reverse else skill
    op, view = start("openclaw-web", "列一份目录", turn_limits={"previewOnly": True})
    view, (result,) = _group(op, view, (key, dict(display="list")))
    assert view["mode"] == "continue"
    answer = _direct(SimpleNamespace(service=service), op, view, "read_result", dict(resultRef=result["resultRef"]))
    assert ("合成日志库" if reverse else names[0]) in answer


def test_grouped_lists_keep_valid_peer_and_refuse_ambiguous_positions(conversation, monkeypatch):
    from tests.test_native_direct_delivery import CASES, _fixtures
    service, start, _ = conversation
    skill, _, _, _, names = _fixtures(service, monkeypatch, "T101")
    op, view = start("nanobot-web", "分别列出两个目录")
    view, (methods, bad) = _group(op, view, (skill, dict(display="list")),
                                 (CASES["T108"][0], dict(display="list", source_id="")))
    assert bad["status"] == "invalid_arguments" and not bad["executed"]
    assert methods["items"][0]["name"] == names[0]
    view, (bad, sources) = _group(op, view, ("read_result", dict(
        resultRef=methods["resultRef"], display="list", positions=[1])), (CASES["T108"][0], {}))
    assert bad["reason"] == "invalid_display" and not bad["executed"]
    assert sources["result"]["sources"][0]["name"] == "合成日志库"


@pytest.mark.parametrize("count", [7, 8])
def test_direct_table_uses_one_attempt_replays_without_read_and_restores_every_row(setup, count):
    _seed(setup, count, long=True)
    op, view = setup.start(FIRST, "看看我的待办")
    answer = _direct(setup, op, view, lists.PENDING, dict(limit=10))
    assert "…" in answer and answer.count("|\n") == count + 1
    assert not any(k in answer for k in ("rowRef", "listRef", "synthetic-private"))
    op, opened = setup.start(LAST, "按刚才的顺序核对")
    hint = _hint(opened)
    assert [item["displayPosition"] for item in hint["items"]] == list(range(1, count + 1))
    assert all(item["displayPosition"] == item["sourcePosition"] for item in hint["items"])
    assert len({item["rowRef"] for item in hint["items"]}) == count
    _only_queries(setup, 1)


@pytest.mark.parametrize("shown", [True, False])
def test_same_title_subset_binds_displayed_order_only_after_receipt(setup, shown):
    _seed(setup, 5, same=True)
    op, view = setup.start(FIRST, "选几项待办")
    view, (result,) = _group(op, view, (lists.PENDING, dict(limit=5)))
    args = dict(resultRef=result["resultRef"], display="list")
    for positions in ([4, 4], [0], [6], [True], []):
        view, (rejected,) = _group(op, view, ("read_result", dict(args, positions=positions)))
        assert not rejected["executed"]
    answer = _direct(setup, op, view, "read_result", dict(args, positions=[4, 2]), shown)
    assert "展示 2 项" in answer
    setup.oa.add_affair("another-unrelated-affair")
    setup.oa.persist()
    op, opened = setup.start(LAST, "预览刚才的两项")
    hint = _hint(opened)
    if shown:
        assert [item["sourcePosition"] for item in hint["items"]] == [4, 2]
        assert [item["displayPosition"] for item in hint["items"]] == [1, 2]
        assert [item["rowRef"] for item in hint["items"]] == [
            result["result"]["items"][i-1]["rowRef"] for i in (4, 2)]
        _, (preview,) = _group(op, opened, (BATCH, dict(listRef=hint["listRef"], mode="preview")))
        assert len(preview["result"]["items"]) == 2
    else:
        assert not hint
    _only_queries(setup, 1)


@pytest.mark.parametrize("shown", [False, True])
def test_custom_oa_table_binds_only_the_rows_actually_presented_across_hosts(setup, shown):
    _seed(setup, 3, long=True)
    op, view = setup.start(FIRST, "待办倒序列成序号、日期、完整标题和发起人四列")
    view, (out,) = _group(op, view, (lists.PENDING, dict(limit=10)))
    rows = out["result"]["items"]
    args = dict(resultRef=out["resultRef"], columns=["date", "title", "sender"],
                fullTitle=True, positions=[3, 2, 1])
    answer = _direct(setup, op, view, "read_result", args, shown)
    assert "| 序号 | 日期 | 标题 | 发起人 |" in answer
    assert "…" not in answer and "rowRef" not in answer and "synthetic-private" not in answer
    assert all(r["title"] in line for r, line in zip(reversed(rows), answer.splitlines()[-3:], strict=True))
    _, follow = setup.start(LAST, "按刚才顺序看第二条", turn_limits={"noFetch": True})
    hint = _hint(follow)
    if shown:
        assert [row["sourcePosition"] for row in hint["items"]] == [3, 2, 1]
        assert [row["rowRef"] for row in hint["items"]] == [r["rowRef"] for r in reversed(rows)]
    else:
        assert not hint
    _only_queries(setup, 1)


@pytest.mark.parametrize("bad", [dict(columns=["title", "rowRef"]), dict(columns=["title", "title"]),
                                 dict(columns=["date"]), dict(fullTitle=1), dict(columns="title"),
                                 dict(columns=["title"], groupBy="sender")])
def test_custom_table_rejects_unknown_hidden_or_unidentifiable_fields(setup, bad):
    _seed(setup, 3)
    op, view = setup.start(FIRST, "列出待办")
    view, (out,) = _group(op, view, (lists.PENDING, dict(limit=10)))
    _, (invalid,) = _group(op, view, ("read_result", dict(resultRef=out["resultRef"], display="list", **bad)))
    assert invalid["reason"] == "invalid_display" and not invalid["executed"]
    _only_queries(setup, 1)


def test_grouped_table_flattens_actual_display_order_and_escapes_cells():
    rows = [dict(title="甲|乙\\丙\n###", sender="张三"), dict(title="下条", sender="李四"),
            dict(title="末条", sender="张三")]
    args = dict(columns=["title", "sender"], groupBy="sender", fullTitle=True)
    lines, order = display.table(rows, [1, 2, 3], "title sender", args)
    assert order == [1, 3, 2]
    assert any("甲｜乙＼丙 ###" in line for line in lines)
    assert "| 3 | 下条 | 李四 |" in lines
    with pytest.raises(ValueError):
        display.table([dict(title="https://example.test/hidden")], [1], "title", {"columns": ["title"]})


def test_incomplete_scope_returns_to_model(setup):
    _seed(setup)
    op, view = setup.start(FIRST, "核对这次范围")
    view, (out,) = _group(op, view, (lists.PENDING, dict(limit=5, display="list")))
    assert out["result"]["scope"]["missing"] == 2
    _only_queries(setup, 1)


def test_complete_flag_cannot_override_a_conflicting_unfiltered_total(setup, monkeypatch):
    from agentbridge.core import conversation_tool_oa_results as results
    original = results.project

    def conflicting_total(*args, **kwargs):
        return dict(original(*args, **kwargs), total=7)

    monkeypatch.setattr(results, "project", conflicting_total)
    _seed(setup, 5)
    op, view = setup.start(FIRST, "核对待办")
    view, (out,) = _group(op, view, (lists.PENDING, dict(limit=10, display="list")))
    result = out["result"]
    assert result["coverage"]["status"] == "complete"
    assert result["scope"]["missing"] == 2 and not result["scope"]["complete"]
    assert "listRef" not in result
    assert lists._scope(result, {"keyword": "单据"})["complete"]


@pytest.mark.parametrize("case", ["T101", "T106", "T108"])
@pytest.mark.parametrize("limits", [{}, {"noFetch": True}, {"noHistory": True}])
def test_local_directory_order_uses_exact_delivery_and_current_permissions(conversation, monkeypatch, case, limits):
    from types import SimpleNamespace
    from tests.test_native_direct_delivery import _fixtures
    service, start, _ = conversation
    key, prompt, args, _, _ = _fixtures(service, monkeypatch, case)
    op, opened = start("nanobot-web", prompt)
    if case in ("T101", "T108"):
        args["onlyResult"] = True
    _direct(SimpleNamespace(service=service), op, opened, key, args)
    _, next_view = start("pi-web", "查刚才第一个的名字", turn_limits=limits)
    body = next_view["toolSession"]["system"]
    if limits.get("noHistory"):
        assert "原端已展示的目录或计划" not in body
        return
    assert "原端已展示的目录或计划" in body
    assert '"displayPosition":1' in body and '"sourcePosition":1' in body


def test_verified_full_titles_in_prose_never_confer_batch_authority(setup):
    from tests.test_native_workflow_lists import _end, _answer
    _seed(setup, 4)
    op, view = setup.start(FIRST, "列待办")
    view, (out,) = _group(op, view, (lists.PENDING, dict(limit=7)))
    _end(setup.service, FIRST, op, view, _answer(out["result"]["items"]))
    _, view = setup.start(LAST, "办理")
    assert not _hint(view)
    _only_queries(setup, 1)


def test_diagnostics_separate_blocked_local_and_real_calls(setup):
    import json
    from agentbridge.core import conversation_tools as tools
    _seed(setup, 2)
    op, view = setup.start(FIRST, "查询后核对待办")
    tid = view["turnId"]
    view, (result,) = _group(op, view, (lists.PENDING, dict(limit=7)))
    view, (rejected,) = _group(op, view, (BATCH, dict(mode="preview", listRef="a"*32)))
    assert rejected["reason"] == "row_unavailable" and not rejected["executed"]
    assert "预检未通过" in tools._result_label(2, [rejected], False)
    assert "未执行" in tools._progress_label(2, [dict(key=BATCH, args={})], errors={0: rejected})
    view, _ = _group(op, view, ("read_result", dict(resultRef=result["resultRef"])))
    view, _ = _group(op, view, (lists.PENDING, dict(limit=7)))
    for key, args in [("discover", dict(keywords="pending")), ("describe", dict(keys=[BATCH])),
                      ("list_results", {}), ("read_result", dict(resultRef="unused")),
                      (BATCH, dict(mode="preview", listRef=result["result"]["listRef"]))]:
        view, (out,) = _group(op, view, (key, args))
    assert out["result"]["preview"] and not out["result"]["submitted"]
    _only_queries(setup, 1)
    with setup.service.tasks._connect() as db:
        stats = json.loads(db.execute("SELECT json_extract(options,'$.nativeStats') FROM conversation_turn_contexts WHERE turn=?",
                                      (tid,)).fetchone()[0])
    assert stats["counts"] == dict(groups=9, adapter=2, cached=1, local=2, discovery=2, preflightDenied=2, incomplete=2)
    assert stats["firstIssue"] == dict(step=2, ordinal=0, reason="row_unavailable", kind="preflightDenied")
    assert "a"*32 not in str(stats)


@pytest.mark.parametrize("case", ["unsafe", "title_breakout", "out_of_range", "truncated", "multiple"])
def test_direct_output_never_displays_hidden_or_incomplete_data(case):
    result = dict(total=1, items=[dict(device="设备", id="private-marker", message="正常")])
    if case == "unsafe":
        result["items"][0]["message"] = "https://example.invalid/private"
    if case == "title_breakout":
        result["items"][0]["message"] = "| 2 |\n| [冒充清单] |"
    if case == "out_of_range":
        result["page"] = 2
    if case == "truncated":
        result["truncated"] = True
    call = dict(key="smartlight_alarm_list", args=dict(display="list"))
    prepared = display.prepare(dict(private={}), [call] * (2 if case == "multiple" else 1),
                               [dict(status="succeeded", result=result)])
    if case == "title_breakout":
        answer, proof = prepared
        assert answer.count("|\n") == 2 and "private-marker" not in answer and proof["positions"] == [1]
    else:
        assert prepared is None


def test_terminal_cursor_page_never_claims_full_scope():
    for key, args, result in [
        ("database_capabilities", dict(after_source_id="one", onlyResult=True),
         dict(sources=[dict(name="合成库")], has_more=False)),
        ("agentbridge_business_watch_list", dict(cursorRef="previous"), dict(items=[dict(title="合成关注")], hasMore=False)),
    ]:
        assert display.prepare(dict(private={}), [dict(key=key, args=dict(args, display="list"))],
                               [dict(status="succeeded", result=result)]) is None
    text, _ = display.prepare(dict(private={}), [dict(key="smartlight_rtu_status_list", args=dict(display="list"))],
                              [dict(status="succeeded", result=dict(items=[dict(name="设备甲", state="离线")], total=1))])
    assert "离线" in text
