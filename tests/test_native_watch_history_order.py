"""L11, F02, X15. Synthetic OA transport and fixed host choices, real watch/receipt stores."""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core import conversation_tool_store as store
from agentbridge.core import conversation_tool_watches as watches
from agentbridge.core.business_content_identity import principal_binding
from agentbridge.core.conversation_tool_watches import CREATE
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.native_display import direct
from tests.support.native_tool_scenarios import mark_rendered
from tests.support.web_items import post, present
from tests.test_business_watch_service import snapshot, source
from tests.test_native_watches import OWNER, ROUTE, lab  # noqa: F401


HISTORY = "oa_workflow_history_query"
NEXT = "oa_workflow_history_next"
DETAIL = "oa_workflow_detail_get"
OPINIONS = "oa_workflow_opinions_list"
STATE = "oa_workflow_state_get"
TITLE = "同名业务申请"
PROPOSAL = dict(interval_seconds=1800, expires_in_days=7, event_types=["nodes"], endpointRefs=[])
QUESTION = "按刚才清单第二条设置关注，另外比较三份金额异常的申请，列出批办建议。"


@pytest.fixture
def history(lab, monkeypatch):
    client = lab.client
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, **ROUTE, autonomy=True, links=True)]))
    session = lab.service.sessions.find(user_subject=OWNER, system_id="oa")
    now = datetime.now(timezone.utc)
    record = dict(user_subject=OWNER, session_id=session["session_id"], principal_ref=principal_binding(session),
                  created_at=now.isoformat(), expires_at=(now + timedelta(minutes=20)).isoformat())
    case = SimpleNamespace(lab=lab, client=client, rows=[], calls=[], order=[1, 2, 3], collection="sent",
                           scan=False, offset=0, failed=0, missing=None)

    def invoke(**kw):
        assert kw["user_subject"] == OWNER
        key, args = kw["capability_name"], kw["arguments"]
        case.calls.append((key, args))
        if key in ("oa.workflow.sent.list", "oa.workflow.done.list"):
            rows = [dict(title=TITLE if i < 3 else "另一份申请", affair_id=str(1000+i),
                         date=f"2026-11-0{i}") for i in case.order]
            result = dict(collection=key.split(".")[2], count=len(rows), total=len(rows),
                          items=rows, coverage=dict(status="complete", hasMore=False))
        elif key in ("oa.workflow.history.query", "oa.workflow.history.next"):
            if key.endswith(".query"):
                assert args["collection"] == case.collection
                record.update(query_id="fixture-history", state="complete",
                              query=dict(collection=case.collection, temporal=args["temporal"], limit=50))
                if args.get("list_only"):
                    record["query"]["list_only"] = True
            else:
                assert args["cursor"] == "fixture-cursor"
            if case.scan and key.endswith(".query"):
                result = dict(collection=case.collection, query_id=record["query_id"], has_more=True, state="scanning",
                              items=[], next_cursor="fixture-cursor", coverage=dict(status="partial", scan_complete=False))
                if record["query"].get("list_only"):
                    result["coverage"]["details_scope"] = "list_only"
            else:
                rows = []
                for i in case.order:
                    item = dict(source(i), title=TITLE if i < 3 else "另一份申请")
                    rows.append(dict(title=item["title"], affair_id=item["affair_id"],
                                     initiated_at=f"2026-11-0{i}T09:00:00+08:00",
                                     _source=item if case.missing != i else {}))
                data = dict(rows=rows, metadata=dict(total=len(rows)), scanned_count=len(rows), details_checked=len(rows),
                            scan_complete=True, details_index=len(rows), details_failed=case.failed, completion_reason="done")
                result, _ = lab.service.oa_history_query_service._results(record, data, case.offset)
                case.rows = result["items"]
        elif key in ("oa.workflow.detail.get", "oa.workflow.opinions.list"):
            i = int(args["affair_id"]) - 1000
            assert args["collection"] == case.collection
            result = dict(collection=case.collection, source_item=case.rows[i - 1])
            if key == "oa.workflow.detail.get":
                result.update(detail=dict(text=f"申报金额 {100 * i} 元，发票金额 {100 * i - 10} 元。"))
            else:
                result.update(count=1, items=[dict(handler="合成审核人", opinion=f"第{i}份原意见")])
        else:
            assert key == "oa.workflow.state.get"
            result = dict(snapshot(), title=TITLE)
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(lab.service, "invoke", invoke)
    case.invoke = invoke
    return case


def _display(case, *, positions=(2, 1, 3), shown=True):
    client = case.client
    client.open("按要求展示上月的流程清单。")
    key = HISTORY
    args = dict(collection=case.collection, temporal=dict(kind="previous_calendar_month"))
    if case.scan:
        page, = client.call((key, args))
        assert page["status"] == "succeeded" and page["result"]["items"] == []
        key, args = NEXT, dict(cursorRef=page["result"]["cursorRef"])
    text = direct(case.lab, client.op, client.reply, key, dict(args, positions=list(positions)), shown)
    assert text.index("2026-11-02") < text.index("2026-11-01")
    assert text.count(TITLE) == 2
    assert "fixture-" not in text and not any(r["target_ref"] in text for r in case.rows if "target_ref" in r)
    assert not client.rows("SELECT 1 FROM conversation_actions")
    # The upstream order changes. Live position two would now point to a different same-title item.
    case.order[:] = [3, 2, 1]


@pytest.mark.parametrize("scan", [False, True])
def test_preview_history_preserves_list_scope_and_order_without_opening_details(history, scan):
    client = history.client
    history.scan = scan
    view = client.open("只查流程清单", turn_limits={"previewOnly": True})["toolSession"]
    tools = {t["name"]: t["parameters"] for t in view["tools"]}
    assert "list_only" in tools[HISTORY]["required"] and "selection" not in tools[HISTORY]["properties"]
    assert {DETAIL, STATE, OPINIONS}.isdisjoint(tools)
    key = HISTORY
    args = dict(collection="sent", temporal=dict(kind="previous_calendar_month"), list_only=True)
    if scan:
        page, = client.call((key, args))
        assert page["result"]["mayMarkRead"] is False
        key, args = NEXT, dict(cursorRef=page["result"]["cursorRef"])
    text = direct(history.lab, client.op, client.reply, key, dict(args, positions=[2, 1, 3]))
    assert "仅列表，未核验详情" in text
    assert text.index("2026-11-02") < text.index("2026-11-01")
    assert history.calls[0][1]["list_only"] is True
    assert len(history.calls) == 1 + int(scan) and not history.lab.observe.called
    assert not client.rows("SELECT 1 FROM conversation_actions")


def _shown(case, **limits):
    view = case.client.open(QUESTION, turn_limits=limits)["toolSession"]
    prefix = '{"oa":{"rows":'
    assert prefix in view["system"]
    hints, _ = json.JSONDecoder().raw_decode(view["system"], view["system"].index(prefix))
    rows = hints["oa"]["rows"]
    assert [r["displayPosition"] for r in rows.values()] == sorted(r["displayPosition"] for r in rows.values())
    return {item["displayPosition"]: ref for ref, item in rows.items()}


def _propose(case, ref):
    lab, client = case.lab, case.client
    fields = next(t["parameters"]["properties"] for t in client.reply["toolSession"]["tools"] if t["name"] == CREATE)
    selection = dict(rowRef=ref) if "rowRef" in fields else {}
    result, = client.call((CREATE, dict(displayPosition=2, proposal=PROPOSAL, **selection)))
    assert result["status"] == "confirmation_required" and not result["executed"]
    client.finish("已拟好持续检查方案，请核对。")
    (item, body), = present(lab.service, OWNER)
    assert item["kind"] == "confirm" and item["state"] == "waiting"
    assert TITLE in item["summary"] and "2026-11-01" in item["summary"] and "2026-11-02" not in item["summary"]
    assert "原清单序号：2" in item["summary"] and ref not in item["summary"]
    assert not lab.watches.list(OWNER)["items"] and not lab.observe.called
    return body


@pytest.mark.parametrize("drift", [None, "grant", "schema", "unknown_description"])
@pytest.mark.parametrize("revision", ["_previous", "_single_list", "_before_only_result"])
def test_previously_sealed_watch_rechecks_the_entire_authorized_catalog(history, monkeypatch, drift, revision):
    from agentbridge.core import conversation_watch_compat as compat
    definitions = catalog.definitions

    def predecessor(*args, **kwargs):
        tools = getattr(compat, revision)(definitions(*args, **kwargs))
        if revision == "_before_only_result":
            assert all("onlyResult" not in t["parameters"]["properties"] for t in tools)
            return tools
        if revision == "_single_list":
            old = next(t for t in tools if t["name"] == HISTORY)
            assert old["parameters"]["properties"]["display"]["enum"] == ["list"]
            return tools
        discovery = next(t for t in tools if t["name"] == "discover")
        # Match the actual paginated receipt, independently of the projection.
        assert discovery["description"] == (
            "遍历本轮授权函数，可按域或关键词筛选。先发现，再用 describe 加载所需函数。保持筛选条件，使用 nextOffset 翻页。"
        )
        return tools

    with monkeypatch.context() as old:
        old.setattr(catalog, "definitions", predecessor)
        _display(history)
        body = _propose(history, _shown(history)[2])
    if drift == "grant":
        grant_permissions(history.lab.service.user_grants, OWNER, set(PERMISSIONS) - {"oa.workflow.watch"})
    elif drift:
        def changed(*a, **kw):
            items = definitions(*a, **kw)
            tool = next(t for t in items if t["name"] == HISTORY)
            if drift == "schema":
                tool["parameters"]["properties"]["list_only"]["type"] = "string"
            else:
                tool["description"] += " v2"
            return items
        monkeypatch.setattr(catalog, "definitions", changed)
    if drift:
        with pytest.raises(WorkspaceConflictError):
            post(history.lab.service, OWNER, body, decision="confirm")
        history.lab.observe.assert_not_called()
        return
    assert post(history.lab.service, OWNER, body, decision="confirm")["state"] == "completed"
    assert history.lab.observe.call_args.args[1]["affair_id"] == history.rows[0]["affair_id"]
    with pytest.raises(WorkspaceConflictError):
        post(history.lab.service, OWNER, body, decision="confirm")
    history.lab.observe.assert_called_once()


@pytest.mark.parametrize("collection", ["sent", "done"])
@pytest.mark.parametrize("scan", [False, True])
def test_watch_creation_after_reordered_history_only_uses_second_displayed_item(history, collection, scan):
    history.collection, history.scan = collection, scan
    _display(history, positions=(2, 1))
    lab = history.lab
    refs = _shown(history)
    assert set(refs) == {1, 2}
    body = _propose(history, refs[2])
    result = post(lab.service, OWNER, body, decision="confirm")
    assert result["state"] == "completed"
    watch, = lab.watches.list(OWNER)["items"]
    assert watch["interval_seconds"] == 1800 and watch["event_types"] == ["nodes"]
    assert watch["allow_mark_read"] and not watch["endpoint_ids"]
    owner, selected, selected_collection = lab.observe.call_args.args
    assert owner == OWNER and selected_collection == collection
    assert selected["affair_id"] == history.rows[0]["affair_id"]
    with pytest.raises(WorkspaceConflictError):
        post(lab.service, OWNER, body, decision="confirm")
    lab.observe.assert_called_once()
    assert len(history.calls) == 1 + int(scan)


@pytest.mark.parametrize("decision", ["reject", "revoke", "expire"])
def test_history_watch_changes_before_confirmation_never_start_observation(history, decision):
    _display(history)
    lab = history.lab
    body = _propose(history, _shown(history)[2])
    if decision == "reject":
        assert post(lab.service, OWNER, body, decision="reject")["state"] == "rejected"
    else:
        if decision == "revoke":
            grant_permissions(lab.service.user_grants, OWNER, set(PERMISSIONS) - {"oa.workflow.watch"})
        else:
            session = lab.service.sessions.find(user_subject=OWNER, system_id="oa")
            lab.service.sessions.mark_expired(session["session_id"])
        with pytest.raises(WorkspaceConflictError):
            post(lab.service, OWNER, body, decision="confirm")
    lab.observe.assert_not_called()
    assert not history.client.rows("SELECT 1 FROM business_watches")


@pytest.mark.parametrize("restriction", ["noHistory", "noFetch", "undelivered"])
def test_history_watch_missing_display_or_permission_cannot_restore_positions(history, restriction):
    _display(history, shown=restriction != "undelivered")
    limits = {} if restriction == "undelivered" else {restriction: True}
    view = history.client.open(QUESTION, turn_limits=limits)["toolSession"]
    assert '{"oa":{"rows":' not in view["system"]
    history.client.finish("请重新选择可核对的流程。")
    assert len(history.calls) == 1 and not history.lab.observe.called
    assert not history.client.rows("SELECT 1 FROM conversation_actions")


def test_watch_history_reads_three_originals_without_mark_read_prompt_then_requests_watch_confirmation(history):
    _display(history)
    refs = _shown(history)
    assert set(refs) == {1, 2, 3}
    client = history.client
    for position, original in enumerate((2, 1, 3), 1):
        ref = refs[position]
        detail, opinions = client.call((DETAIL, dict(rowRef=ref)), (OPINIONS, dict(rowRef=ref)))
        assert detail["status"] == opinions["status"] == "succeeded"
        assert detail["result"]["mayMarkRead"] and opinions["result"]["mayMarkRead"]
        assert detail["result"]["detail"]["text"] == f"申报金额 {100 * original} 元，发票金额 {100 * original - 10} 元。"
        assert opinions["result"]["items"][0]["opinion"] == f"第{original}份原意见"
        assert {args["affair_id"] for _, args in history.calls[-2:]} == {history.rows[original - 1]["affair_id"]}
    status, = client.call((STATE, dict(rowRef=refs[2])))
    assert status["status"] == "succeeded" and status["result"]["mayMarkRead"]
    assert history.calls[-1][1]["target_ref"] == history.rows[0]["target_ref"]
    assert len(history.calls) == 8 and not client.rows("SELECT 1 FROM conversation_actions")
    _propose(history, refs[2])
    assert len(history.calls) == 8 and not history.lab.observe.called


def _paged_history(case, monkeypatch, *, change=False):
    def invoke(**kw):
        result = case.invoke(**kw)
        args = kw["arguments"]
        page = result["result"]
        text = page["detail"]["text"]
        offset = args.get("text_offset", 0)
        end = min(len(text), offset + args["text_limit"])
        page["detail"] = dict(text=text[offset:end], textOffset=offset, textLength=len(text),
                              returnedTextLength=end - offset, textTruncated=end < len(text),
                              nextTextOffset=end if end < len(text) else None,
                              textRevision="changed" if change and offset else "original")
        return result
    monkeypatch.setattr(case.lab.service, "invoke", invoke)


@pytest.mark.parametrize("collection", ["sent", "done"])
def test_read_through_resumed_history_keeps_display_order_and_watch_binding(history, monkeypatch, collection):
    history.collection = collection
    _display(history)
    refs = _shown(history)
    _paged_history(history, monkeypatch)
    client = history.client
    for position, original in enumerate((2, 1, 3), 1):
        reply, = client.call((DETAIL, dict(rowRef=refs[position], text_limit=10, readThrough=True)))
        assert reply["status"] == "succeeded"
        result = reply["result"]
        assert result["readThrough"]["complete"] and result["readThrough"]["pages"] == 3
        assert result["detail"]["text"] == f"申报金额 {100 * original} 元，发票金额 {100 * original - 10} 元。"
        calls = [args for _, args in history.calls[-3:]]
        assert [a.get("text_offset", 0) for a in calls] == [0, 10, 20]
        assert all(a["expected_text_revision"] == "original" for a in calls[1:])
        assert {a["affair_id"] for a in calls} == {history.rows[original - 1]["affair_id"]}
    assert len(history.calls) == 10
    with client.store._connect() as db:
        state = store.unseal(client.service, store.run(db, client.reply["turnId"]))
    assert not set(refs.values()).intersection(state["private"].get("oa", {}))
    assert all("next" not in item for item in state["private"]["resume"]["oa"]["rows"].values())
    _propose(history, refs[2])
    assert len(history.calls) == 10


@pytest.mark.parametrize("fault", ["none", "change", "unknown"])
def test_resumed_history_only_continues_verified_text(history, monkeypatch, fault):
    _display(history)
    ref = _shown(history)[2]
    _paged_history(history, monkeypatch, change=fault == "change")
    client = history.client
    if fault == "unknown":
        invoke = history.lab.service.invoke

        def lost(**kw):
            result = invoke(**kw)
            if kw["arguments"].get("text_offset"):
                raise TimeoutError
            return result

        monkeypatch.setattr(history.lab.service, "invoke", lost)
    first, = client.call((DETAIL, dict(rowRef=ref, text_limit=5, readThrough=True)))
    assert first["status"] == "partial"
    text = first["result"]["detail"]["text"]
    assert len(text) == (15 if fault == "none" else 5)
    if fault == "unknown":
        assert first["result"]["readThrough"]["stopReason"] == "unknown"
    rest, = client.call((DETAIL, dict(rowRef=ref, continueText=True, text_limit=10, readThrough=True)))
    if fault != "none":
        assert rest["status"] not in ("partial", "succeeded")
        assert len(history.calls) == 3
    else:
        assert rest["result"]["readThrough"]["atEnd"]
        assert text + rest["result"]["detail"]["text"] == "申报金额 100 元，发票金额 90 元。"
        assert len(history.calls) == 5


@pytest.mark.parametrize("limits", [
    {"noFetch": True}, {"noFetch": True, "previewOnly": True},
])
def test_no_fetch_preview_only_uses_delivered_positions_and_never_restores_oa_handles(history, limits):
    client = history.client
    client.open("仅看已发列表", turn_limits={"previewOnly": True})
    args = dict(collection="sent", temporal=dict(kind="previous_calendar_month"), list_only=True)
    direct(history.lab, client.op, client.reply, HISTORY, dict(args, positions=[2, 1, 3]))
    history.order[:] = [3, 2, 1]
    view = client.open("只看第二项默认关注效果", turn_limits=limits)["toolSession"]
    assert '{"oa":{"rows":' not in view["system"]
    tools = {t["name"]: t["parameters"] for t in view["tools"]}
    assert not {HISTORY, NEXT, DETAIL, OPINIONS, STATE}.intersection(tools)
    fields = tools[CREATE]["properties"]
    assert not {"rowRef", "proposal"}.intersection(fields)
    assert fields["displayPosition"]["enum"] == [1, 2, 3]
    assert "preview" in tools[CREATE]["required"]
    for wrong in (dict(displayPosition=2, proposal={}), dict(displayPosition=4, preview={})):
        denied, = client.call((CREATE, wrong))
        assert denied["status"] == "invalid_arguments" and not denied["executed"]
    response, = client.call((CREATE, dict(displayPosition=2, preview={})))
    preview = response["result"]["preview"]
    assert preview["displayPosition"] == 2 and preview["date"] == "2026-11-01T09:00:00+08:00"
    assert preview["proposed"]["interval_seconds"] == 3600
    assert not preview["changed"] and not preview["sent"]
    client.finish("按原第二项预览，不会创建。")
    assert len(history.calls) == 1 and not history.lab.observe.called
    assert not client.rows("SELECT 1 FROM conversation_actions")
    assert not client.rows("SELECT 1 FROM business_watches")


@pytest.mark.parametrize("collection", ["sent", "done"])
@pytest.mark.parametrize("case", ["preview", "noFetch", "both", "normal", "undelivered", "noHistory", "revoked", "expired"])
def test_plain_list_only_proves_displayed_watch_settings(history, collection, case):
    client = history.client
    client.open("只看流程清单", turn_limits={"previewOnly": True})
    history.order[:] = [2, 1]
    direct(history.lab, client.op, client.reply, f"oa_workflow_{collection}_list",
           {}, shown=case != "undelivered")
    history.order[:] = [3, 2, 1]
    if case == "revoked":
        grant_permissions(history.lab.service.user_grants, OWNER, set(PERMISSIONS) - {"oa.workflow.watch"})
    if case == "expired":
        with client.store._connect() as db:
            db.execute("UPDATE conversation_tool_resume SET expires=0")
    limits = dict(noFetch=True, previewOnly=True)
    if case in {"preview", "noFetch", "normal"}:
        limits = {"preview": dict(previewOnly=True), "noFetch": dict(noFetch=True), "normal": {}}[case]
    if case == "noHistory":
        limits["noHistory"] = True
    view = client.open("只预览原第二项的关注设置", turn_limits=limits)["toolSession"]
    params = next((t["parameters"] for t in view["tools"] if t["name"] == CREATE), {})
    fields = params.get("properties", {})
    if case in {"preview", "noFetch", "both"}:
        assert fields["displayPosition"]["enum"] == [1, 2]
        assert "只在本地比较关注设置" in view["system"]
        assert "preview" in params["required"] and {"rowRef", "proposal"}.isdisjoint(fields)
        for wrong in (dict(displayPosition=1, proposal={}), dict(displayPosition=3, preview={})):
            denied, = client.call((CREATE, wrong))
            assert not denied["executed"]
        response, = client.call((CREATE, dict(displayPosition=2, preview={})))
        result = response["result"]["preview"]
        assert result["displayPosition"] == 2 and result["date"] == "2026-11-01"
        assert result["collection"] == collection and result["settingsOnly"]
        assert not result["changed"] and not result["sent"]
        assert result["proposed"]["interval_seconds"] == 3600
        assert not {"rowRef", "affair_id", "target_ref"}.intersection(result)
        client.finish("只预览配置，未创建。")
    else:
        assert "displayPosition" not in fields
    assert len(history.calls) == 1 and not history.lab.observe.called
    assert not client.rows("SELECT 1 FROM business_watches")
    assert not client.rows("SELECT 1 FROM conversation_actions")


@pytest.mark.parametrize("fault", ["noHistory", "undelivered", "expired", "revoked", "missing"])
def test_no_fetch_never_restores_ineligible_preview_targets(history, fault):
    if fault == "missing":
        history.missing = 2
    _display(history, shown=fault != "undelivered")
    client = history.client
    if fault == "expired":
        with client.store._connect() as db:
            db.execute("UPDATE conversation_tool_resume SET expires=0")
    if fault == "revoked":
        grant_permissions(history.lab.service.user_grants, OWNER, set(PERMISSIONS) - {"oa.workflow.watch"})
    limits = {"noFetch": True, "previewOnly": True}
    if fault == "noHistory":
        limits["noHistory"] = True
    view = client.open("只看原第一项的关注设置", turn_limits=limits)["toolSession"]
    fields = next((t["parameters"]["properties"] for t in view["tools"] if t["name"] == CREATE), {})
    if fault == "missing":
        assert fields["displayPosition"]["enum"] == [2, 3]
        denied, = client.call((CREATE, dict(displayPosition=1, preview={})))
        assert not denied["executed"]
    else:
        assert "displayPosition" not in fields
    assert len(history.calls) == 1 and not history.lab.observe.called
    assert not client.rows("SELECT 1 FROM conversation_actions")


@pytest.mark.parametrize("restricted", [False, True])
def test_history_watch_local_preview_is_read_only(history, restricted):
    _display(history)
    client = history.client
    ref = _shown(history, **({"previewOnly": True} if restricted else {}))[2]
    if restricted:
        menu = {t["name"]: t["parameters"]["properties"] for t in client.reply["toolSession"]["tools"]}
        assert not {DETAIL, OPINIONS, STATE}.intersection(menu)
        assert menu[HISTORY]["list_only"]["enum"] == [True] and "selection" not in menu[HISTORY]
        assert "cursorRef" in menu[NEXT]
        assert "proposal" not in menu[CREATE]
    proposed, = client.call((CREATE, dict(displayPosition=2, preview=PROPOSAL)))
    preview = proposed["result"]["preview"]
    assert preview["proposed"] == PROPOSAL and preview["requiresConfirmation"]
    assert preview["displayPosition"] == 2 and ref not in json.dumps(preview)
    assert not preview["changed"] and not preview["sent"]
    client.finish("这是拟议范围，尚未创建。")
    assert len(history.calls) == 1 and not history.lab.observe.called
    assert not client.rows("SELECT 1 FROM conversation_actions")
    assert not client.rows("SELECT 1 FROM business_watches")


@pytest.mark.parametrize("fault", ["incomplete", "last_page", "out_of_range"])
def test_only_a_complete_history_delivery_can_publish_order(history, fault):
    case = history
    client = case.client
    case.failed = int(fault == "incomplete")
    case.offset = int(fault == "last_page")
    client.open("只显示历史结果的第一条。")
    args = dict(collection=case.collection, temporal=dict(kind="previous_calendar_month"),
                display="list", positions=[4 if fault == "out_of_range" else 1])
    read, = client.call((HISTORY, args))
    assert read["status"] == "succeeded" and len(case.calls) == 1
    client.finish("这份历史清单仍需核对。")
    mark_rendered(client)
    assert '{"oa":{"rows":' not in client.open(QUESTION)["toolSession"]["system"]
    assert not case.lab.observe.called


def test_unavailable_watch_target_keeps_a_hole_in_the_displayed_order(history):
    history.missing = 2
    _display(history)
    refs = _shown(history)
    assert set(refs) == {2, 3}
    _propose(history, refs[2])
    history.lab.observe.assert_not_called()


@pytest.mark.parametrize("fault", ["missing", "unknown", "boolean", "mixed", "ref_only", "wrong_type"])
def test_ordered_watch_does_not_guess_or_accept_a_substitute(history, fault):
    history.missing = 2
    _display(history)
    refs = _shown(history)
    client = history.client
    schema = next(t["parameters"] for t in client.reply["toolSession"]["tools"] if t["name"] == CREATE)
    assert schema["required"] == ["displayPosition"] and "rowRef" not in schema["properties"]
    assert schema["properties"]["displayPosition"]["enum"] == [2, 3]
    args = dict(missing=dict(displayPosition=1), unknown=dict(displayPosition=4),
                boolean=dict(displayPosition=True), mixed=dict(displayPosition=2, rowRef=refs[3]),
                ref_only=dict(rowRef=refs[2]), wrong_type=dict(displayPosition="2"))[fault]
    result, = client.call((CREATE, args))
    assert result["status"] == "invalid_arguments" and not result["executed"]
    assert not client.rows("SELECT 1 FROM conversation_actions")
    assert not client.rows("SELECT 1 FROM business_watches")
    assert len(history.calls) == 1 and not history.lab.observe.called


def test_new_query_does_not_change_the_last_delivered_order(history):
    _display(history)
    refs = _shown(history)
    client = history.client
    fresh, = client.call((HISTORY, dict(collection=history.collection, temporal=dict(kind="previous_calendar_month"))))
    assert fresh["status"] == "succeeded" and fresh["result"]["items"][1]["rowRef"] not in refs.values()
    body = _propose(history, refs[2])
    assert post(history.lab.service, OWNER, body, decision="confirm")["state"] == "completed"
    assert history.lab.observe.call_args.args[1]["affair_id"] == history.rows[2]["affair_id"]
    history.lab.observe.assert_called_once()


def test_ordered_watch_confirmation_binds_the_original_selection(history):
    _display(history)
    refs = _shown(history)
    client = history.client
    body = _propose(history, refs[2])
    with client.store._connect() as db:
        aid = body["actionId"]
        blob = db.execute("SELECT sealed FROM conversation_actions WHERE action_id=?", (aid,)).fetchone()[0]
        payload = store.unseal(client.service, dict(turn="action/" + aid, sealed=blob))
        private = payload["state"]["private"]
        assert private["watchPositions"]["2"] == refs[2]
        # Model arguments and text stay the same, but the recovered binding is different.
        private["watchPositions"]["2"] = refs[1]
        private["resume"]["oa"]["rows"][refs[1]]["displayPosition"] = 2
        changed = store.seal(client.service, "action/" + aid, payload)
        db.execute("UPDATE conversation_actions SET sealed=? WHERE action_id=?", (changed, aid))
        db.commit()
    with pytest.raises(WorkspaceConflictError):
        post(history.lab.service, OWNER, body, decision="confirm")
    assert not client.rows("SELECT 1 FROM business_watches")
    history.lab.observe.assert_not_called()


@pytest.mark.parametrize("mode", ["omitted", "empty", "preview", "restricted"])
def test_watch_defaults_preserve_the_displayed_target_and_confirmation(history, mode):
    _display(history)
    _shown(history, **({"previewOnly": True} if mode == "restricted" else {}))
    client = history.client
    options = dict(omitted={}, empty=dict(proposal={}), preview=dict(preview={}), restricted=dict(proposal={}))
    reply, = client.call((CREATE, dict(displayPosition=2, **options[mode])))
    assert not history.lab.observe.called and not client.rows("SELECT 1 FROM business_watches")
    if mode in ("preview", "restricted"):
        assert not client.rows("SELECT 1 FROM conversation_actions")
        if mode == "restricted":
            assert reply["status"] == "invalid_arguments" and not reply["executed"]
        else:
            preview = reply["result"]["preview"]
            assert preview["displayPosition"] == 2 and not preview["changed"] and not preview["sent"]
            assert preview["proposed"] == dict(interval_seconds=3600, expires_in_days=7,
                                              event_types=["nodes", "handlers", "ended"], endpointRefs=[])
        return
    assert reply["status"] == "confirmation_required" and not reply["executed"]
    client.finish("请核对默认设置，确认后才开始。")
    (item, body), = present(history.lab.service, OWNER)
    assert all(s in item["summary"] for s in ("原清单序号：2", "2026-11-01", "3600", "7", "nodes", "handlers", "ended"))
    assert not history.lab.observe.called
    assert post(history.lab.service, OWNER, body, decision="confirm")["state"] == "completed"
    saved, = history.lab.watches.list(OWNER)["items"]
    assert not saved["endpoint_ids"] and saved["interval_seconds"] == 3600
    assert set(saved["event_types"]) == {"nodes", "handlers", "ended"}
    assert history.lab.observe.call_args.args[1]["affair_id"] == history.rows[0]["affair_id"]
    history.lab.observe.assert_called_once()


@pytest.mark.parametrize("key,args", [
    (watches.GET, dict(watchRef="a" * 32, preview={})),
    (watches.UPDATE, dict(watchRef="a" * 32, expected_version=1, action="configure", proposal={})),
    (CREATE, dict(displayPosition=2, proposal={}, preview={})),
    (CREATE, dict(displayPosition=2, proposal=None)),
    (CREATE, dict(displayPosition=2, proposal=dict(event_types=["nodes", "nodes"]))),
    (CREATE, dict(displayPosition=2, proposal=dict(interval_seconds=1))),
    (CREATE, dict(displayPosition=2, proposal=dict(endpoint_ids=[]))),
])
def test_creation_defaults_do_not_allow_invalid_settings_or_empty_updates(key, args):
    with pytest.raises(ValueError):
        watches.validate(key, args)


@pytest.mark.parametrize("choice", ["ambiguous", "mixed", "fresh", "prior"])
def test_requery_requires_matching_source_before_proposal(history, choice):
    _display(history)
    c = history.client
    old = _shown(history)
    history.collection = "done"
    fresh, = c.call((HISTORY, dict(collection="done", temporal=dict(kind="previous_calendar_month"))))
    new = fresh["result"]["items"][0]["rowRef"]
    arg = dict(ambiguous=dict(displayPosition=1), mixed=dict(displayPosition=1, rowRef=new),
               fresh=dict(rowRef=new), prior=dict(rowRef=old[1], displayPosition=1))[choice]
    result, = c.call((CREATE, dict(**arg, proposal={})))
    if choice in ("ambiguous", "mixed"):
        assert result["status"] == "invalid_arguments" and not result["executed"]
        assert not c.rows("SELECT 1 FROM conversation_actions")
        return
    assert result["status"] == "confirmation_required"
    c.finish("核对来源和对象。")
    (item, body), = present(history.lab.service, OWNER)
    summary = item["summary"]
    if choice == "fresh":
        assert "本轮" in summary and "另一份申请" in summary and "范围：done" in summary
    else:
        assert "原清单序号：1" in summary and "2026-11-02" in summary and "范围：sent" in summary
    assert new not in summary and old[1] not in summary
    history.lab.observe.assert_not_called()
    assert post(history.lab.service, OWNER, body, decision="confirm")["state"] == "completed"
    assert history.lab.observe.call_args.args[1]["affair_id"] == ("1003" if choice == "fresh" else "1002")
    history.lab.observe.assert_called_once()
