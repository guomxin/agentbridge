"""An explicit workspace choice goes through the actual personal native routes and card store."""
import json
import time
from types import SimpleNamespace

import pytest

from agentbridge.core import conversations as conv, conversation_heads, conversation_turns as turns
from agentbridge.core import conversation_tool_plans as plans, conversation_tool_catalog as catalog
from agentbridge.core.store_transactions import store_transaction
from agentbridge.workspace.daily_work import workspace_daily_work
from tests.test_daily_telegram import direct, register, OWNER, VERSIONS
from tests.test_workspace_daily_comparison import DAY, _entry, _log, workspace
from tests.test_workspace_daily_work import _query
from tests.test_native_effect_plans import _step
from tests.test_native_form_proposals import _request, finish
from tests.test_native_six_endpoints import ROUTE


@pytest.fixture
def paired(workspace, direct, monkeypatch):
    service, account, data, calls = workspace
    args, issued, store = direct
    token, kind = issued["token_id"], args["host"]
    service.set_task_plan_authority_resolver(lambda t, scopes: store.resolve_client(t, required_scopes=scopes))
    host = dict(agentHost=kind, hostInstanceId=args["host_instance"], hostVersion=VERSIONS[kind])
    conv.advertise(service.workspace, OWNER, token, host,
                   dict(endpointKey=args["endpoint_key"], routeRef="a" * 64))
    if kind != "openclaw":
        origin = store.issue(user_subject=OWNER, expected_principal_ref="Alice")["token_id"]
        register(service, OWNER, "openclaw", "openclaw-gateway", origin)
        conv.advertise(service.workspace, OWNER, origin, dict(
            agentHost="openclaw", hostInstanceId="openclaw-gateway", hostVersion=VERSIONS["openclaw"]))
    service.skills.save("user:" + OWNER, {"oa-work-log": {"profiles": ["fill", "preview"]}},
                        expected_revision=0, actor="fixture", reason="synthetic")
    approval = dict(ROUTE, host=kind, instance=host["hostInstanceId"], version=host["hostVersion"],
                    channel="telegram", subject=OWNER, trustedPrepare=True, oa=True, taihua=True, plans=True,
                    links=True, planManage=True, autonomy=True, operations=True, trustedCards=True)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([approval]))
    with store_transaction(service.tasks) as db:
        routes = conv.endpoints(db, OWNER)
        target, = [r for r in routes.values() if r["channel"] == "telegram"]
        cid = conv.create(db, OWNER, "勾选接续", routes, list(routes))
        conv.point(db, OWNER, "web", cid)
        conversation_heads.activate(db, OWNER, routes)
    data["done"].extend([_entry("done", "30303", "合成验收"),
                         _entry("done", "40404", "修复系统通知重复发送")])
    app = SimpleNamespace(service=service, store=service.workspace, hosts=service.workspace.hosts)
    app.hosts.set_default(account["account_id"], "openclaw-default", expected_revision=_query(app, account)["expectedRevision"])
    body = _query(app, account)
    transport = service._adapters_by_system["taihua"]._authorized_json

    def logs(worker, method, url):
        if url == "/api/work-logs/range?startDate=2026-08-31&endDate=2026-08-31":
            calls.append(("logs", "2026-08-31", "2026-08-31"))
            return []
        return transport(worker, method, url)

    monkeypatch.setattr(service._adapters_by_system["taihua"], "_authorized_json", logs)

    def begin():
        key = args["endpoint_key"]
        request = f"tg:{key[9:]}:100"

        def call(action, **kwargs):
            scope = dict(endpointKey=key, requestKey=request)
            if target.get("routeRef"):
                scope["routeRef"] = target["routeRef"]
            if action != "receive":
                scope["runId"] = request
            return turns.host_call(service.workspace, OWNER, token, host, action, {**scope, **kwargs}, service=service)

        prompt = "请预览我在工作台勾选的事项，8 月 31 日填三小时工作日志，项目甲，先核对。"
        assert call("receive", kind="text", headProtocol=1, inputHash=turns._hash(prompt),
                    receivedAt=int(time.time()) + 2)["mode"] == "shared"
        reply = call("open", message=prompt, hasExtras=False, skillProtocol=1, contextProtocol=1,
                     proposalProtocol=1, toolProtocol=1, toolRoute=ROUTE)
        assert {plans.SELECTED_PREVIEW, plans.SELECTED_PREPARE} <= {
            s["name"] for s in reply["toolSession"]["tools"]}
        return call, reply

    return app, body, begin, dict(subject=OWNER, endpoint=target["id"], conversation=cid)


def test_native_original_choices_remain_ordered_through_card(workspace, paired):
    service, account, data, calls = workspace
    app, body, begin, row = paired
    report = workspace_daily_work(app, account, body)
    selected = dict(body, snapshot=report["snapshot"], refs=["A4", "A2"])
    workspace_daily_work(app, account, selected)
    with pytest.raises(ValueError):
        service.daily_work.selected(service, row)
    web = workspace_daily_work(app, account, dict(selected, handoff=True))
    data["done"].reverse()
    data["done"].insert(0, _entry("done", "00001", "新增记录"))
    op, view = begin()
    view, preview = _step(op, view, plans.SELECTED_PREVIEW, {})
    assert preview["selected"] == selected["refs"] and preview["sourceDate"] == DAY
    assert preview["draft"] == web["draft"]
    assert preview["draft"].index("40404") < preview["draft"].index("67890")
    assert len(calls) == 3 and not preview["cardPrepared"] and not preview["submitted"]
    with service.tasks._connect() as db:
        for table in ("task_plans", "field_submissions", "write_authorizations"):
            assert not db.execute("SELECT 1 FROM " + table).fetchone()
    request = _request(op, view, plans.SELECTED_PREPARE, selectionRef=preview["selectionRef"],
                       log_date="2026-08-31", project="项目甲", hours=3)
    _, tid = finish(app, op, request, owner=OWNER)
    with service.tasks._connect() as db:
        schema = json.loads(db.execute("SELECT schema_json FROM field_submissions").fetchone()[0])
        values = {f["name"]: f.get("value") for f in schema["fields"]}
        assert values["log_date"] == "2026-08-31" and values["content"] == web["draft"]
        assert float(values["hours"]) == 3 and values["project"] == "项目甲"
        assert db.execute("SELECT count(*) FROM task_plans").fetchone()[0] == 1
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
        assert not db.execute("SELECT 1 FROM operations WHERE capability_name LIKE '%.commit'").fetchone()
    assert service.tasks.get_task(tid, user_subject=OWNER)["origin_endpoint_id"] == row["endpoint"]
    assert calls[3:] == [("logs", DAY, DAY), ("logs", "2026-08-31", "2026-08-31"),
                         ("done", DAY, DAY), ("sent", DAY, DAY)]


def test_reselect_replaces_version_and_invalidates_original(workspace, paired):
    service, account, _, calls = workspace
    app, body, _, row = paired
    report = workspace_daily_work(app, account, body)
    selected = dict(body, snapshot=report["snapshot"], refs=["A4", "A2"], handoff=True)
    workspace_daily_work(app, account, selected)
    first = service.daily_work.selected(service, row)[0]
    workspace_daily_work(app, account, dict(selected, refs=["A2"]))
    second = service.daily_work.selected(service, row)[0]
    assert first.version != second.version and second.refs == ("A2",)
    with pytest.raises(PermissionError):
        service.daily_work.selected(service, dict(row, endpoint="unknown"))
    with pytest.raises(ValueError):
        service.daily_work.selected(service, dict(row, subject="user-b"))
    with service.tasks._connect() as db:
        db.execute("UPDATE client_endpoints SET state='revoked' WHERE endpoint_id=?", (row["endpoint"],))
    with pytest.raises(PermissionError):
        service.daily_work.selected(service, row)
    assert len(calls) == 3
