"""Fixed native calls against synthetic identities, sessions, files and watch ledgers."""
from itertools import product
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentbridge.core import conversation_context as context, conversation_tool_authoring as author, conversation_media
from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_files as files
from agentbridge.core import conversation_tool_prepare as forms, conversation_tool_watches as watches
from agentbridge.core import conversation_tool_proposal as proposal, conversation_tool_plans as plans
from agentbridge.core.store_transactions import store_transaction
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.native_display import direct
from tests.support.native_tool_scenarios import OWNER, mark_rendered
from tests.support.shared_media_samples import attachment, pdf
from tests.support.web_items import present, post, summarize
from tests.test_native_actions import _group
from tests.test_native_authoring import client as editor, seed, PROPOSAL
from tests.test_native_cross_endpoint import conversation, _checked, _finish, _hash
from tests.test_native_mixed_materials import shared
from tests.test_native_watches import lab, ROUTE as WATCH_ROUTE


@pytest.fixture
def restricted(conversation, monkeypatch):
    service, start, _ = conversation
    for system in ("oa", "taihua", "smartlight"):
        sid = service.sessions.get_or_create(user_subject=OWNER, system_id=system,
                                             expected_principal_ref=OWNER)["session_id"]
        service.sessions.activate(sid, observed_principal_ref=OWNER)
    rules = [dict(r, autonomy=True, files=True, database=True, taihua=True, oa=True,
                  smartlight=True, trustedPrepare=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    monkeypatch.setattr(service, "invoke", lambda **kw: pytest.fail("unexpected business request"))
    return service, start


@pytest.mark.parametrize("prompt", ["导出巡检计划 42 的日志", "把 42 的巡检日志导出"])
def test_inspection_export_same_arguments_same_decision_before_generation(restricted, prompt):
    service, start = restricted
    op, view = start("pi-web", prompt)
    if files.REPORT not in {t["name"] for t in view["toolSession"]["tools"]}:
        view, _ = _group(op, view, ("describe", dict(keys=[files.REPORT])))
    args = dict(report_type="inspection_logs", plan_id="42")
    view, (offer,) = _group(op, view, (files.REPORT, args))
    assert offer["status"] == "confirmation_required" and not offer["executed"]
    _finish(op, view, "请核对范围。")
    (item, body), = present(service, OWNER)
    assert "42" in item["summary"]
    assert post(service, OWNER, body, decision="reject")["state"] == "rejected"


@pytest.mark.parametrize("permission", ["smartlight.inspection.read", "smartlight.report.export", "session"])
def test_inspection_export_revoked_before_confirmation(restricted, permission):
    service, start = restricted
    op, view = start("pi-web", "把 42 的巡检日志导出")
    if files.REPORT not in {t["name"] for t in view["toolSession"]["tools"]}:
        view, _ = _group(op, view, ("describe", dict(keys=[files.REPORT])))
    args = dict(report_type="inspection_logs", plan_id="42")
    view, (offer,) = _group(op, view, (files.REPORT, args))
    assert offer["status"] == "confirmation_required"
    _finish(op, view, "请核对范围。")
    (_, body), = present(service, OWNER)
    if permission == "session":
        with store_transaction(service.tasks) as db:
            db.execute("UPDATE sessions SET authority_generation=authority_generation+1 WHERE system_id='smartlight'")
    else:
        grant_permissions(service.user_grants, OWNER, set(PERMISSIONS) - {permission})
    with pytest.raises(WorkspaceConflictError):
        post(service, OWNER, body, decision="confirm")


_SQL = "SELECT count(*) FROM sample"


@pytest.mark.parametrize("cap,args", [
    (forms.LOG, dict(hours=8, log_date="2026-10-21")),
    (forms.MEETING, dict(subject="周会", start_time="2026-10-21 10:00", end_time="2026-10-21 11:00")),
    (proposal.DISPOSE, dict(alarm_id="a123")),
])
def test_sql_example_only_changes_history_projection(restricted, cap, args, monkeypatch):
    from agentbridge.core import conversation_tool_database as database
    service, start = restricted
    monkeypatch.setattr(database, "execute", lambda *a, **kw: pytest.fail("SQL dispatch"))
    results = []
    for suffix in ("", "示例 " + _SQL):
        op, view = start("pi-web", "核对字段，不提交。" + suffix)
        view, (preview,) = _group(op, view, (forms.KEYS[cap], dict(mode="preview", **args)))
        assert preview["status"] == "succeeded"
        result = preview["result"]
        assert result["preview"] and result["verified"] and not result["created"]
        results.append(result)
        _finish(op, view, "已核对，未创建。")
    assert results[0] == results[1]
    with service.tasks._connect() as db:
        last = db.execute("SELECT * FROM conversation_turns WHERE id=?", (view["turnId"],)).fetchone()
        assert _SQL not in last["prompt"] + last["answer"] and "已隐藏" in last["prompt"]
        assert not db.execute("SELECT 1 FROM conversation_actions").fetchone()
        assert not db.execute("SELECT 1 FROM operations").fetchone()


@pytest.mark.parametrize("field", ["input_hash", "prompt"])
def test_redaction_cannot_mask_modified_receipt_or_display(restricted, field):
    service, start = restricted
    op, view = start("pi-web", "核对日志。" + _SQL)
    proof = _checked(op, view)
    with store_transaction(service.tasks) as db:
        db.execute(f"UPDATE conversation_turns SET {field}=? WHERE id=?", ("changed", view["turnId"]))
    call = dict(key=forms.KEYS[forms.LOG], args=dict(mode="preview", hours=8, log_date="2026-10-21"),
                nativeId=uuid4().hex, callId=uuid4().hex)
    assert op("toolStep", **proof, batchId=uuid4().hex, calls=[call]).get("mode") != "continue"


@pytest.mark.parametrize("limited,fault", [
    (False, None), (True, None), (True, "page"), (True, "file"), (True, "body"), (True, "binding"),
])
def test_telegram_read_of_prior_pdf_preserves_command_and_one_page_release(shared, monkeypatch, limited, fault):
    service, start = shared
    op, upload = start("pi-web", "收下文件。", attachment=attachment(pdf("FIRST PAGE", "PRIVATE PAGE")))
    _finish(op, upload, "已收到文件。")
    mark_rendered(SimpleNamespace(store=service.workspace, reply=upload))
    question = "读取第一页。"
    op, view = start("pi-telegram", question, turn_limits={"noSend": True} if limited else {})
    assert "send_original" not in {t["name"] for t in view["toolSession"]["tools"]}
    step, (offer,) = _group(op, view, ("inspect_material", dict(selections=[dict(slot=1, pages=[1])])))
    assert offer["status"] == "confirmation_required"
    answer = "请确认范围。"
    assert op("finish", **_checked(op, step), answer=answer)["allowed"]
    proof = dict(answerHash=_hash(answer), presentationVersion=3)
    receipt = op("deliver", **proof)
    assert receipt["allowed"]
    assert op("present", **proof, displayHash=receipt["displayHash"], messageIds=[start.next_message()],
              complete=True, partCount=1)["allowed"]
    (_, body), = present(service, OWNER)
    if fault:
        with store_transaction(service.tasks) as db:
            if fault == "page":
                forged = catalog.digest(["inspect_material", dict(selections=[dict(slot=1, pages=[2])])])
                db.execute("UPDATE conversation_actions SET request_hash=? WHERE turn=?", (forged, view["turnId"]))
            elif fault == "file":
                db.execute("UPDATE conversation_media_refs SET sha=? WHERE turn=?", ("b" * 64, upload["turnId"]))
            elif fault == "body":
                db.execute("UPDATE conversation_turns SET prompt=? WHERE id=?", ("改读第二页。", view["turnId"]))
            else:
                db.execute("UPDATE conversation_turn_contexts SET options=json_set(options,'$.bodyHash',?) WHERE turn=?",
                           (_hash("伪造问题"), view["turnId"]))
        monkeypatch.setattr(conversation_media, "_read", lambda *args: pytest.fail("changed material read"))
        with pytest.raises(WorkspaceConflictError):
            post(service, OWNER, body, decision="confirm")
        return
    assert post(service, OWNER, body, decision="confirm")["state"] == "completed"
    with pytest.raises(WorkspaceConflictError):
        post(service, OWNER, body, decision="confirm")
    op, reply = summarize(service, OWNER, start, "pi-web")
    page, = reply["toolSession"]["materials"]
    assert json.loads(page["text"])["originalQuestion"] == question
    assert "FIRST PAGE" in page["text"] and "PRIVATE PAGE" not in str(reply)
    _finish(op, reply, "已核对第一页。")
    with service.tasks._connect() as db:
        if limited:
            assert not context.can_send(db, view["turnId"])
            assert not context.can_send(db, view["turnId"], file=True)
        assert not context.can_send(db, reply["turnId"])
        assert not db.execute("SELECT 1 FROM workspace_media_deliveries").fetchone()


@pytest.mark.parametrize("action", ["pause", "stop"])
@pytest.mark.parametrize("limit", ["noSend", "noFetch"])
def test_watch_suppression_is_owner_confirmed_and_cannot_resume(lab, monkeypatch, action, limit):
    c = lab.client
    lab.authorized(watches.CREATE, rowRef=lab.ref)
    lab.observe.reset_mock()
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(c.rule, **WATCH_ROUTE, autonomy=True)]))
    c.open("调整关注。", turn_limits={limit: True})
    listing, = c.call((watches.LIST, {}))
    watch, = listing["result"]["items"]
    fields = dict(watchRef=watch["watchRef"], expected_version=watch["version"])
    refused, = c.call((watches.UPDATE, dict(fields, action="resume")))
    assert not refused["executed"]
    offer, = c.call((watches.UPDATE, dict(fields, action=action)))
    assert offer["status"] == "confirmation_required"
    c.finish("请核对。")
    (item, body), = present(c.service, OWNER)
    assert lab.watches.list(OWNER)["items"][0]["state"] == "active"
    assert post(c.service, OWNER, body, decision="confirm")["state"] == "completed"
    assert lab.watches.list(OWNER)["items"][0]["state"] == {"pause": "paused", "stop": "stopped"}[action]
    lab.observe.assert_not_called()


def test_all_limit_intersections_apply_to_local_and_outbound_actions(lab):
    keys = ("noHistory", "noFetch", "noSend", "previewOnly")
    route = dict(lab.client.rule, **WATCH_ROUTE, autonomy=True, authoring=True, authoringManage=True,
                 plans=True, planManage=True, operations=True, trustedCards=True,
                 smartlight=True, taihua=True, files=True)
    for values in product((False, True), repeat=4):
        limits = {k: True for k, v in zip(keys, values, strict=True) if v}
        specs = catalog.definitions(lab.service, OWNER, lab.credential, route, limits=limits)
        tools = {t["name"]: t["parameters"] for t in specs}
        history, fetch, send, preview = values
        limited = fetch or send or preview
        assert (plans.GET in tools) == (not history)
        assert (author.JOBS in tools) == (not history)
        assert (author.PREVIEW in tools) == (not limited)
        assert (author.SAMPLE in tools) == (not limited)
        assert (author.EVALUATE in tools) == (not limited)
        assert (author.evaluations.GENERATE in tools) == (not limited)
        assert author.INSPECT in tools
        assert ("draft_document" in tools) == (not preview)
        assert ("read_context" in tools) == (not history)
        assert ("history" in tools["search_context"]["properties"]["kind"]["enum"]) == (not history)
        assert ("preview" in tools[watches.CREATE]["required"]) == limited
        assert ("preview" in tools[watches.UPDATE]["required"]) == preview
        assert ("proposal" in tools[watches.UPDATE]["properties"]) == (not limited)
        assert ("resume" in tools[watches.UPDATE]["properties"]["action"]["enum"]) == (not limited or preview)
        assert (files.REPORT in tools) == (not limited)
        assert ("oa_session_login" in tools) == (not limited)
        assert ("oa_workflow_detail_get" in tools) == (not fetch and not preview)
        interaction = "agentbridge_interaction_get"
        assert (interaction in tools) == (not history)
        if not history:
            fields = tools[interaction]["properties"]
            assert {"offset", "taskRef"} <= fields.keys()
            actions = fields.get("action", {}).get("enum", ())
            assert ("adoptOpinion" in actions) == (not fetch and not preview)
            assert ("refreshLog" in actions) == (not limited)
    lab.observe.assert_not_called()


@pytest.mark.parametrize("limit", ["previewOnly", "noSend", "noFetch"])
def test_authoring_local_comparison_cannot_launch_model_or_job(editor, monkeypatch, limit):
    c = editor
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(c.rule, autonomy=True)]))
    target = seed(c)
    monkeypatch.setattr(c.service.skill_authoring.workbench, "_bound_completion",
                        lambda *a: pytest.fail("unexpected outbound model"))
    c.open("核对修改。", turn_limits={limit: True})
    call = dict(proposal=PROPOSAL, profile="use", prompt="合成样例")
    with pytest.raises(PermissionError):
        author.preflight(c.service, OWNER, c.token, {}, dict(limits={limit: True}), author.PREVIEW, call)
    result, = c.call((author.INSPECT, dict(**target, proposal=dict(PROPOSAL, instructions="只核对输入。"))))
    assert not result["result"]["candidate"]["saved"]
    assert not c.rows("SELECT 1 FROM skill_jobs") and not c.rows("SELECT 1 FROM conversation_actions")


@pytest.mark.parametrize("shown", [True, False])
def test_duplicate_watch_names_require_display_ordinal_and_distinct_confirmation(lab, monkeypatch, shown):
    from tests import test_business_watch_service as fixtures

    c = lab.client
    source = fixtures.source
    monkeypatch.setattr(fixtures, "source", lambda number=1: dict(source(number), title="合成关注"))
    for number in (1, 2):
        fixtures.create(lab, subject=OWNER, number=number)
    lab.observe.reset_mock()
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(c.rule, **WATCH_ROUTE, autonomy=True)]))
    c.open("列出本人的关注")
    result, = c.call((watches.LIST, {}))
    first, second = result["result"]["items"]
    assert first["title"] == second["title"] and first["version"] == second["version"]
    assert first["watchCode"] != second["watchCode"]
    text = direct(c, c.op, c.reply, "read_result", dict(resultRef=result["resultRef"], positions=[2, 1]), shown)
    assert text.index(second["watchCode"]) < text.index(first["watchCode"])
    system = c.open("先暂停第一项，停止第二项。", turn_limits={"noSend": True})["toolSession"]["system"]
    if not shown:
        assert first["watchRef"] not in system and second["watchRef"] not in system
        return
    for watch, action in ((second, "pause"), (first, "stop")):
        assert watch["watchRef"] in system
        offer, = c.call((watches.UPDATE, dict(watchRef=watch["watchRef"],
                                              expected_version=watch["version"], action=action)))
        assert offer["status"] == "confirmation_required"
    c.finish("请分别核对。")
    (pause, decline), (stop, approve) = present(c.service, OWNER)
    assert second["watchCode"] in pause["summary"] and first["watchCode"] not in pause["summary"]
    assert first["watchCode"] in stop["summary"] and second["watchCode"] not in stop["summary"]
    assert post(c.service, OWNER, decline, decision="reject")["state"] == "rejected"
    assert post(c.service, OWNER, approve, decision="confirm")["state"] == "completed"
    states = {watches._watch_code(w): w["state"] for w in lab.watches.list(OWNER)["items"]}
    assert states == {first["watchCode"]: "stopped", second["watchCode"]: "active"}
    lab.observe.assert_not_called()


@pytest.mark.parametrize("limit", ["previewOnly", "noFetch", "noSend"])
def test_local_watch_comparison_neither_observes_nor_creates(lab, limit):
    lab.route.update(autonomy=True)
    lab.state["limits"] = {limit: True}
    result = lab.call(watches.CREATE, rowRef=lab.ref, preview=dict(interval_seconds=900))
    assert not result["result"]["preview"]["changed"]
    with pytest.raises(ValueError):
        lab.authorized(watches.CREATE, rowRef=lab.ref)
    assert lab.watches.list(OWNER)["items"] == []
    lab.observe.assert_not_called()
