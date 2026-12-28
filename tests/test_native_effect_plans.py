"""The host selects a verified daily preparation terminal through the ordinary tool loop."""
from datetime import date
import json
from uuid import uuid4

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_plans as plans
from agentbridge.core import conversation_tool_prepare as forms, conversation_turns as turns, conversations as conv
from agentbridge.core import conversation_worklog as log, conversation_heads
from agentbridge.core.store_transactions import store_transaction
from tests.test_native_trusted_routes import case, shared, FILL, HOST, LOG_OWNER, ROUTE, ephemeral_key, finish, current
from tests.test_native_form_proposals import _request


def _step(op, view, key, args):
    data = _request(op, view, key)
    data["calls"][0]["args"] = args
    reply = op("toolStep", **data)
    assert reply["mode"] == "continue"
    result, = reply["toolSession"]["groups"][-1]["results"]
    value = json.loads(result["content"])
    if args.get("view") == "detail" and "text" in value:
        return reply, value
    if "text" in value:
        value = json.loads(value["text"])
    assert value["status"] == "succeeded"
    return reply, value["result"]


def test_single_plan_terminal_uses_daily_reservation(ephemeral_key, shared, monkeypatch):
    service = shared.service
    approved = dict(ROUTE, host=HOST["agentHost"], instance=HOST["hostInstanceId"], version=HOST["hostVersion"],
                    channel="web", subject=LOG_OWNER, trustedPrepare=True, oa=True, taihua=True, plans=True,
                    links=True, planManage=True, autonomy=True)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([approved]))
    with store_transaction(service.tasks) as db:
        routes = conv.endpoints(db, LOG_OWNER)
        conversation_heads.activate(db, LOG_OWNER, routes)
    with store_transaction(service.tasks) as db:
        endpoint = routes[shared.task["origin_endpoint_id"]]
        request = "shared:" + uuid4().hex
        tid = turns._enqueue(db, LOG_OWNER, shared.cid, routes, endpoint["id"], request, turns._hash(FILL), FILL,
                             context=shared.view()["context"])

    def op(action, **data):
        return turns.host_call(service.workspace, LOG_OWNER, endpoint["credential"], HOST, action,
                               dict(requestKey=request, endpointKey=endpoint["key"], runId=tid, **data), service=service)

    view = op("open", message=FILL, skillProtocol=1, hasExtras=False, toolProtocol=1, toolRoute=ROUTE)
    assert view["mode"] == "shared" and view.get("toolSession"), (list(view), view.get("directReply"))
    if plans.CATALOG not in [s["name"] for s in view["toolSession"]["tools"]]:
        view, _ = _step(op, view, "describe", {"keys": [plans.CATALOG, plans.PREVIEW, plans.PREPARE]})
    view, summary = _step(op, view, plans.CATALOG, {"system":"taihua"})
    assert forms.LOG in {e["name"] for e in summary["entries"]}
    args = log.proposal_for(log.parse(FILL, today=date(2026, 8, 30)))
    args["schema_version"] = args.pop("schemaVersion")
    args["expected_revision"] = summary["catalogRevision"]
    for step in args["steps"]:
        name = step.get("capabilityName") or step["transformName"]
        details = dict(view="detail", kind=step["kind"], name=name, expected_revision=args["expected_revision"])
        data = _request(op, view, plans.CATALOG)
        data["calls"] = [dict(key=plans.CATALOG, args=dict(details, section=section),
                              callId=uuid4().hex, nativeId=uuid4().hex)
                         for section in ("input", "output", "planning")]
        view = op("toolStep", **data)
        assert view["mode"] == "continue"
    view, preview = _step(op, view, plans.PREVIEW, args)
    assert preview["compiled"] and preview["requiresTrustedCard"] and not preview["started"]
    with service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM task_plans").fetchone()
    message, task = finish(shared, op, _request(op, view, plans.PREPARE, **args))
    assert task and "核对" in message and current(service, task)[1]["canCancel"]
    assert not shared.write.created_payload
    with service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM task_plans").fetchone()[0] == 1
