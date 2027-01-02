"""Personal OA observation reads through the real local CLI and MCP boundaries."""
import io
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from starlette.testclient import TestClient

from agentbridge.cli.main import main
from agentbridge.core import business_target_claims, oa_observation_progress
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.core.operations import OperationStore
from agentbridge.core.sessions import SessionRegistry
from agentbridge.core.write_authorizations import WriteAuthorizationStore
from agentbridge.mcp.central import (
    AGENT_FACING_TOOL_SCOPE_REQUIREMENTS, create_central_mcp_server, validate_central_mcp_server_config,
)
from tests.authorization_fixtures import grant_permissions
from tests import test_central_mcp as mcp_fixtures


TOOL = "oa_observation_progress"


def report(count):
    item = dict(capability="oa.standard_collaboration.approve", label="普通协同", state="collecting",
                samples=count, target=5, missing=["样本不足"], observing=True)
    return dict(schema="agentbridge.oa_observation_progress.v1", total=1, ready=0, items=[item])


@pytest.fixture
def lab(tmp_path, monkeypatch):
    store = McpIdentityTokenStore(tmp_path / "agentbridge.db")
    users = {}
    for subject in ("alice", "bob"):
        grant_permissions(store.user_grants, subject, ["oa.workflow.read"])
        users[subject] = store.issue(user_subject=subject, expected_principal_ref=subject.title())
    config = validate_central_mcp_server_config(host="127.0.0.1", port=8790,
        public_base_url="http://testserver", tls_cert=None, tls_key=None)
    service = MagicMock()
    server = create_central_mcp_server(service=service, identity_store=store, config=config,
                                       auth_card_base_url="http://127.0.0.1:8780")
    forbidden = Mock(side_effect=AssertionError("unexpected business call, browser, or network"))
    service.invoke = forbidden
    monkeypatch.setattr("agentbridge.cli.main.CentralCapabilityService", forbidden)
    monkeypatch.setattr("agentbridge.browser.central.CentralBrowserWorker.__init__", forbidden)
    monkeypatch.setattr("agentbridge.browser.central._start_playwright", forbidden)
    monkeypatch.setattr("socket.socket.connect", forbidden)

    def summary(path, *, user_subject):
        assert path == store.db_path
        data = report({"alice": 1, "bob": 2}[user_subject])
        data["private"] = "private-evidence"
        data["items"][0]["title"] = "private-title"
        return data

    actual_progress = oa_observation_progress.progress
    progress = Mock(side_effect=summary)
    monkeypatch.setattr(oa_observation_progress, "progress", progress)
    with TestClient(server.streamable_http_app()) as client:
        yield SimpleNamespace(users=users, client=client, store=store, progress=progress, actual_progress=actual_progress)
    forbidden.assert_not_called()


def mcp(lab, subject="alice", arguments=None):
    response = mcp_fixtures.CentralMcpTests._request(
        lab.client, "tools/call", request_id=1, token=lab.users[subject]["token"],
        params={"name": TOOL, "arguments": arguments or {}},
    )
    return response.json()["result"]


def cli(lab, monkeypatch, capsys, subject="alice"):
    token = lab.users[subject]["token"]
    monkeypatch.setattr("sys.stdin", io.StringIO(token + "\n"))
    code = main(["--home", str(lab.store.db_path.parent), "oa", "observation-progress"])
    captured = capsys.readouterr()
    assert token not in captured.out + captured.err
    assert "private" not in captured.out
    return code, json.loads(captured.out)


def test_read_only_no_parameters_and_no_write_grant(lab):
    response = mcp_fixtures.CentralMcpTests._request(
        lab.client, "tools/list", request_id=2, token=lab.users["alice"]["token"],
    )
    tool, = [item for item in response.json()["result"]["tools"] if item["name"] == TOOL]
    assert tool["inputSchema"]["properties"] == {}
    assert tool["annotations"] == dict(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    assert AGENT_FACING_TOOL_SCOPE_REQUIREMENTS[TOOL] == {"oa:read"}
    allowed = lab.store.user_grants.available_tools("alice")
    assert TOOL in allowed and "oa_standard_collaboration_approval_prepare" not in allowed
    lab.progress.assert_not_called()


def test_only_current_subject_and_public_aggregate_on_both_transports(lab, monkeypatch, capsys):
    for subject, count in (("alice", 1), ("bob", 2)):
        result = mcp(lab, subject)
        assert result["structuredContent"] == report(count) and "private" not in str(result)
        assert cli(lab, monkeypatch, capsys, subject) == (0, report(count))
    # Unknown MCP fields may be rejected or dropped by the MCP SDK.
    spoof = mcp(lab, arguments={"user_subject": "bob", "include_raw": True})
    assert spoof.get("isError") or spoof["structuredContent"] == report(1)
    with pytest.raises(SystemExit):
        main(["--home", str(lab.store.db_path.parent), "oa", "observation-progress", "--user-subject", "bob"])


def test_real_progress_uses_existing_local_binding_and_never_starts_a_session(lab, monkeypatch, capsys):
    lab.progress.side_effect = lab.actual_progress
    path = lab.store.db_path
    sessions = SessionRegistry(path, path.parent / "profiles", maintain_on_startup=False)
    OperationStore(path)
    WriteAuthorizationStore(path)
    with sqlite3.connect(path) as db:
        business_target_claims.initialize(db)
    session = sessions.get_or_create(user_subject="alice", system_id="oa", expected_principal_ref="Alice")
    sessions.activate(session["session_id"], observed_principal_ref="Alice")
    for user, observing in (("alice", True), ("bob", False)):
        content = mcp(lab, user)["structuredContent"]
        assert cli(lab, monkeypatch, capsys, user) == (0, content)
        assert content["total"] == len(content["items"]) == 27 and content["ready"] == 0
        assert {"oa.research_project.approve", "oa.config_library.approve"} <= {
            row["capability"] for row in content["items"]
        }
        assert all(row["state"] == "waiting" and row["observing"] is observing for row in content["items"])
        assert not any(value in str(content) for value in ("Alice", "alice", "bob", session["session_id"]))
    assert sessions.find(user_subject="bob", system_id="oa") is None
    with sqlite3.connect(path) as db:
        assert not db.execute("SELECT 1 FROM operations").fetchone()
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()


@pytest.mark.parametrize("grants", [[], ["oa.standard_collaboration.approve"], ["oa.addressbook.read"]])
def test_other_oa_access_cannot_substitute_for_workflow_read(lab, monkeypatch, capsys, grants):
    grant_permissions(lab.store.user_grants, "alice", grants)
    assert TOOL not in lab.store.user_grants.available_tools("alice")
    assert mcp(lab)["isError"]
    code, error = cli(lab, monkeypatch, capsys)
    assert code == 2 and error["error"]["code"] == "PERMISSION_DENIED"
    lab.progress.assert_not_called()


@pytest.mark.parametrize("channel", ["cli", "mcp"])
@pytest.mark.parametrize("change", ["revoke_token", "revoke_access", "malformed", "error"])
def test_discard_result_on_revocation_or_invalid_summary(lab, monkeypatch, capsys, channel, change):
    def read(*args, **kwargs):
        data = report(1)
        if change == "revoke_token":
            lab.store.revoke(lab.users["alice"]["token_id"])
        elif change == "revoke_access":
            grant_permissions(lab.store.user_grants, "alice", [])
        elif change == "malformed":
            data["items"][0]["missing"] = [{"raw": "private-evidence"}]
        else:
            raise ValueError("private-evidence")
        return data

    lab.progress.side_effect = read
    if channel == "mcp":
        result = mcp(lab)
        assert result["isError"] and not result.get("structuredContent")
    else:
        code, result = cli(lab, monkeypatch, capsys)
        assert code == 2 and result["status"] == "failed"
    assert "private-evidence" not in str(result) and "普通协同" not in str(result)
    lab.progress.assert_called_once()


def test_revoked_or_host_bound_credentials_cannot_read_via_cli(lab, monkeypatch, capsys):
    lab.store.revoke(lab.users["alice"]["token_id"])
    lab.users["pi"] = lab.store.issue(user_subject="alice", expected_principal_ref="Alice", label="workspace-pi:test")
    for subject in ("alice", "pi"):
        assert cli(lab, monkeypatch, capsys, subject)[0] == 2
    lab.progress.assert_not_called()
