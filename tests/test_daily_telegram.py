"""Real host registration, private DM ownership and synthetic downstream reads."""
from datetime import timedelta
import json
import re

import pytest
from starlette.testclient import TestClient

from agentbridge.core import actionable_results as actions
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.core.tasks import TaskNotFound
from agentbridge.core.workspace_query_delivery import VERSIONS
from agentbridge.mcp.central import create_central_mcp_server, validate_central_mcp_server_config
from agentbridge.workspace.daily_telegram import telegram_daily_work
from agentbridge.workspace.daily_work_intent import request as parse_request
from agentbridge.workspace.telegram_pair_migration import PROTOCOL_META
from agentbridge.workspace.telegram_pilot_links import TelegramPilotLinks
from tests.authorization_fixtures import grant_permissions
from tests.test_workspace_daily_comparison import DAY, _entry, _log, workspace
from tests.test_workspace_query_projection import register


OWNER = "user-a"
ASK = f"帮我总结{DAY}的工作，看看还有哪些没写进日志。"


def _direct(service, token_id, sender="501", subject=OWNER):
    key = "telegram:default:" + sender
    endpoint, _ = service.tasks.ensure_endpoint(
        user_subject=subject, token_id=token_id, agent_host="openclaw", endpoint_key=key,
        client_type="telegram", external_subject=sender, account_id="default",
        conversation_ref=f"agent:main:telegram:direct:{sender}",
        route={"channel": "telegram", "to": sender, "accountId": "default"},
        capabilities=["timeline_message", "trusted_interaction"])
    return endpoint


def _pair(service, account, host, instance, token_id, tmp_path, monkeypatch):
    # Each bot has its own private deployment and a two-sided Workspace challenge.
    version = VERSIONS[host]
    spec = {"instanceId": instance, "adapterVersion": version, "requiredLevel": "L3",
            "subjects": {OWNER: "alice"}, "telegram": {"botId": "8001", "allowedSenders": {OWNER: "501"}}}
    routes = tmp_path / "routes.json"
    routes.write_text(json.dumps({"routes": {instance: spec}}))
    routes.chmod(0o600)
    monkeypatch.setenv(f"AGENTBRIDGE_{host.upper()}_ROUTES_FILE", str(routes))
    directory = service.workspace.hosts
    directory.save_instance(instance, host_type=host, display_name=host, route_ref=instance,
                            adapter_version=version, state="enabled", subjects=[OWNER],
                            actor="test", reason="isolated DM", expected_revision=0)
    web, _ = service.tasks.ensure_endpoint(
        user_subject=OWNER, token_id=token_id, agent_host=host, endpoint_key=f"web:{instance}",
        client_type="web", external_subject=account, account_id=account, conversation_ref=f"web:{instance}")
    directory.bind(account, instance, endpoint_id=web["endpoint_id"], credential_ref="alice")
    return _confirm(service, account, instance, token_id)


def _confirm(service, account, instance, token_id):
    links = TelegramPilotLinks(service)
    challenge = links.begin(account, instance, "8001")
    answer = links.present(OWNER, instance, "8001", "501", challenge["code"], token_id=token_id, protocol=2)
    links.confirm(account, instance, "8001", challenge["challenge_id"], answer)
    return links.ensure_endpoint(OWNER, token_id, instance, "8001", "501", protocol=2)["endpointKey"]


@pytest.fixture(params=["openclaw", "nanobot", "pi"])
def direct(request, workspace, tmp_path, monkeypatch):
    service, account, data, calls = workspace
    host = request.param
    instance = "openclaw-gateway" if host == "openclaw" else host + "-daily"
    store = McpIdentityTokenStore(service.db_path)
    issued = store.issue(user_subject=OWNER, expected_principal_ref="Alice", label=f"workspace-{host}:{instance}:alice")
    token_id = issued["token_id"]
    if host == "openclaw":
        key = _direct(service, token_id)["endpoint_key"]
    else:
        key = _pair(service, account["account_id"], host, instance, token_id, tmp_path, monkeypatch)
    register(service, OWNER, host, instance, token_id)
    registration = service.require_host_registration(user_subject=OWNER, agent_host=host,
        host_instance_id=instance, host_version=VERSIONS[host], minimum_level="L3")
    args = dict(identity=store.resolve_client(token_id), host=host, host_instance=instance,
                registration=registration, endpoint_key=key, pairing_protocol=2)
    return args, issued, store


def _ask(service, args, text=ASK, **changes):
    response = telegram_daily_work(service, text=text, **{**args, **changes})
    assert response["state"] == "daily_work"
    return response["text"]


def _assert_read_only(service):
    with service.tasks._connect() as db:
        for table in ("agent_tasks", "task_plans", "interactions", "business_drafts",
                      "field_submissions", "write_authorizations"):
            assert not db.execute("SELECT 1 FROM " + table).fetchone()
        reads = [row[0] for row in db.execute("SELECT capability_name FROM operations ORDER BY rowid")]
        assert reads == ["oa.workflow.done.list", "oa.workflow.sent.list", "taihua.work_log.my.list"]


def _selection(summary):
    match = re.search(r"日志草稿 ([0-9a-f]{12}) (A[0-9]+)", summary)
    assert match, summary
    assert parse_request(match[0]) == {"refs": [match[2]], "snapshot": match[1], "prepare": False}
    return match[0]


def test_summary_and_preview_use_only_the_original_private_receipts(direct, workspace):
    args, _, _ = direct
    service, _, _, calls = workspace
    summary = _ask(service, args)
    assert DAY in summary
    assert "合成月度研发报告" in summary
    preview = _ask(service, args, _selection(summary))
    assert "合成月度研发报告" in preview and "OA 事项编号：67890" in preview
    assert "合成采购申请" not in preview
    assert calls == [(key, DAY, DAY) for key in ("done", "sent", "logs")]
    _assert_read_only(service)


def test_paged_summary_only_proposes_visible_items_and_expires(direct, workspace, monkeypatch):
    args, _, _ = direct
    service, _, data, calls = workspace
    data["logs"].extend(_log(f"s{i}", "已记录的工作" * 18) for i in range(12))
    data["done"].extend(_entry("done", f"x{i}", "项目排期" * 20) for i in range(25))
    page = _ask(service, args)
    assert "日志草稿 " not in page
    pages = int(re.search(r"工作汇总 · 1/(\d+) 页", page)[1])
    assert pages > 2
    selected = []
    for n in range(1, pages + 1):
        assert f"工作汇总 · {n}/{pages} 页" in page
        assert len(page.encode("utf-16-le")) <= 6000
        if "（可选）" in page:
            command = _selection(page)
            ref = parse_request(command)["refs"][0]
            assert re.search(rf"^{ref} · .+（可选）$", page, re.M)
            selected.append(command)
        if n < pages:
            more = re.search(r"工作汇总 [0-9a-f]{12} 第\d+页", page)[0]
            page = _ask(service, args, more)
    assert len(set(selected)) >= 2
    assert "未保存" in _ask(service, args, selected[-1])
    future = actions._now() + timedelta(minutes=11)
    monkeypatch.setattr(actions, "_now", lambda: future)
    for text in (more, selected[-1]):
        reply = _ask(service, args, text)
        assert "失效" in reply and "项目排期" not in reply
    assert len(calls) == 3
    _assert_read_only(service)


def test_incomplete_sources_and_changed_grants_cannot_generate_drafts(direct, workspace):
    args, _, _ = direct
    service, _, _, calls = workspace
    command = _selection(_ask(service, args))
    assert "无法核实" in _ask(service, args, command.replace("A2", "A1"))
    assert "无法核实" in _ask(service, args, command + ",A2")
    grant_permissions(service.user_grants, OWNER, ["oa.workflow.read"])
    assert "失效" in _ask(service, args, command)
    _assert_read_only(service)
    incomplete = _ask(service, args)
    assert "未查全" in incomplete and "（可选）" not in incomplete and "日志草稿 " not in incomplete
    assert "核对 OA 事项编号" not in incomplete
    assert calls[3:] == [("done", DAY, DAY), ("sent", DAY, DAY)]


def test_explicit_card_request_after_preview_reuses_one_unsubmitted_original(direct, workspace):
    args, _, store = direct
    service, _, _, _ = workspace
    service.set_task_plan_authority_resolver(lambda token, scopes: store.resolve_client(token, required_scopes=scopes))
    command = _selection(_ask(service, args))
    request_card = command.replace("日志草稿", "核对填写卡")
    assert "失效" in _ask(service, args, request_card)
    preview = _ask(service, args, command)
    assert request_card in preview
    _assert_read_only(service)
    result = telegram_daily_work(service, text=request_card, **args)
    assert result["state"] == "waiting", result
    assert telegram_daily_work(service, text=request_card, **args) == result
    endpoint = service.tasks.endpoint_for_key(user_subject=OWNER, agent_host=args["host"],
                                              endpoint_key=args["endpoint_key"])
    task = service.tasks.get_task(result["taskId"], user_subject=OWNER)
    plan = service.task_plans.get_for_task(parent_task_id=result["taskId"], user_subject=OWNER)
    assert task["origin_endpoint_id"] == result["endpointId"] == endpoint["endpoint_id"]
    assert task["current_interaction_id"] == result["interactionId"]
    assert plan["state"] == task["status"] == "waiting_user"
    with service.tasks._connect() as db:
        for table in ("agent_tasks", "task_plans", "field_submissions", "task_interactions"):
            assert db.execute("SELECT count(*) FROM " + table).fetchone()[0] == 1
        state, schema = db.execute("SELECT state, schema_json FROM field_submissions").fetchone()
        fields = {field["name"]: field.get("value", field.get("default")) for field in json.loads(schema)["fields"]}
        assert state == "pending" and fields["content"] == preview.split("\n\n")[1]
        assert fields["log_date"] == DAY and not fields.get("hours")
        for table in ("write_authorizations", "business_drafts", "field_submission_card_sessions"):
            assert not db.execute("SELECT 1 FROM " + table).fetchone()


def test_snapshot_does_not_follow_user_or_endpoint_changes(direct, workspace):
    args, _, store = direct
    service, account, _, calls = workspace
    command = _selection(_ask(service, args))
    foreign = store.issue(user_subject="user-b", expected_principal_ref="Bob")
    replacement = store.issue(user_subject=OWNER, expected_principal_ref="Alice")
    with pytest.raises(TaskNotFound):
        _ask(service, args, command, identity=store.resolve_client(foreign["token_id"]))
    for changes in (
        {"identity": store.resolve_client(replacement["token_id"])},
        {"host_instance": "other-instance"},
        {"registration": {**args["registration"], "registrationId": "other-registration"}},
    ):
        with pytest.raises(PermissionError):
            _ask(service, args, command, **changes)
    if args["host"] == "openclaw":
        other = _direct(service, args["identity"]["token_id"], "502")
        other_reply = _ask(service, args, command, endpoint_key=other["endpoint_key"])
        assert "失效" in other_reply and "合成" not in other_reply
        store.revoke(args["identity"]["token_id"])
    else:
        TelegramPilotLinks(service).revoke(account["account_id"], args["host_instance"], "8001")
    with pytest.raises((PermissionError, TaskNotFound, actions.ActionableResultError)):
        _ask(service, args, command)
    if args["host"] != "openclaw":
        renewed = _confirm(service, account["account_id"], args["host_instance"], args["identity"]["token_id"])
        assert renewed == args["endpoint_key"]
        assert "失效" in _ask(service, args, command)
    assert len(calls) == 3
    _assert_read_only(service)


def test_registration_is_mandatory_on_the_private_mcp_entry(direct, workspace):
    args, issued, store = direct
    service, _, _, calls = workspace
    host = args["host"]
    meta = {"io.agentbridge/host-context": {
        "version": "1", "agentHost": host, "hostInstanceId": args["host_instance"], "hostVersion": VERSIONS[host]
    }, PROTOCOL_META: 2}
    config = validate_central_mcp_server_config(host="127.0.0.1", port=8790, public_base_url="http://testserver",
                                                 tls_cert=None, tls_key=None)
    app = create_central_mcp_server(service=service, identity_store=store, config=config,
                                    auth_card_base_url="http://127.0.0.1:8780")
    with TestClient(app.streamable_http_app()) as client:
        def call(text, metadata):
            arguments = {"agent_host": host, "endpoint_key": args["endpoint_key"], "daily_work_request": text}
            response = client.post("/mcp", headers={"Authorization": "Bearer " + issued["token"],
                "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": "agentbridge_host_daily_work", "arguments": arguments, "_meta": metadata}})
            assert response.status_code == 200
            return response.json()["result"]

        assert call(ASK, {})["isError"] and not calls
        summary = call(ASK, meta)["structuredContent"]
        assert summary["state"] == "daily_work" and DAY in summary["text"]
        draft = call(_selection(summary["text"]), meta)["structuredContent"]
        assert draft["state"] == "daily_work" and "合成月度研发报告" in draft["text"]
    _assert_read_only(service)
