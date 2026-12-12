"""Exercise the private OpenClaw shortcut against the real local MCP envelope."""
import asyncio
import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.mcp.central import create_central_mcp_server, validate_central_mcp_server_config
from tests.support.latency_acceptance import LatencyAcceptanceFixture, OWNER

PLUGIN = Path(__file__).resolve().parents[1] / "integrations" / "openclaw-agentbridge"


async def _probe(client, home, identity, text_only):
    proc = await asyncio.create_subprocess_exec(
        "node", str(PLUGIN / "test/support/telegram-pending-mcp.mjs"), str(home),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    calls = []
    try:
        async with asyncio.timeout(20):
            while line := await proc.stdout.readline():
                request = json.loads(line)
                if "report" in request:
                    assert request["report"] == dict(sent=True, messages=1, original=True, count=True, card=True, clean=True)
                    break
                tool = request["params"]["name"]
                calls.append(tool)
                assert tool in {"agentbridge_host_register", "agentbridge_host_task_ensure",
                                "oa_workflow_pending_list", "agentbridge_result_view"}
                response = client.post("/mcp", headers={
                    "Authorization": "Bearer " + identity["token"],
                    "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18",
                }, json=request)
                assert response.status_code == 200
                rpc = response.json()
                if "result" not in rpc or rpc["result"].get("isError"):
                    pytest.fail(f"MCP rejected {tool}")
                data = rpc["result"]["structuredContent"]
                if tool == "agentbridge_host_register":
                    assert data["acceptedLevel"] == "L3"
                else:
                    assert data["status"] == "succeeded", tool
                if tool == "oa_workflow_pending_list":
                    assert data["taskObservation"]["operationIds"] == [data["operationId"]]
                    assert data["taskObservation"]["taskStatus"] == "succeeded"
                    assert data["result"]["count"] == 7
                    assert "userSubject" not in data and "capability" not in data
                if text_only:
                    del rpc["result"]["structuredContent"]
                proc.stdin.write(json.dumps(rpc).encode() + b"\n")
                await proc.stdin.drain()
            else:
                pytest.fail("OpenClaw probe exited before delivery")
            proc.stdin.close()
            assert await proc.wait() == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    assert calls == ["agentbridge_host_register", "agentbridge_host_task_ensure",
                     "oa_workflow_pending_list", "agentbridge_result_view"]


@pytest.mark.parametrize("text_only", [False, True])
def test_openclaw_pending_mcp_and_result_card(tmp_path, text_only):
    fixture = LatencyAcceptanceFixture(tmp_path / "central", seed=False)
    try:
        service = fixture.service
        service.skills.save("user:" + OWNER, {"oa-pending": {"profiles": ["single", "batch"]}},
                            expected_revision=0, actor="test", reason="synthetic assignment")
        identities = McpIdentityTokenStore(service.db_path)
        identity = identities.issue(user_subject=OWNER, expected_principal_ref=OWNER, label="synthetic-openclaw")
        service.tasks.ensure_endpoint(
            user_subject=OWNER, token_id=identity["token_id"], agent_host="openclaw",
            endpoint_key="telegram:default:1001", client_type="telegram", external_subject="1001", account_id="default",
            conversation_ref="agent:main:telegram:direct:1001",
            route={"channel": "telegram", "to": "1001", "accountId": "default"},
            capabilities=["timeline_message", "trusted_interaction"])
        service.trusted_card_base_url = "https://cards.example.test"
        service.adapter.invoke_capability = lambda *_: {
            "collection": "pending", "count": 7, "matched_count": 7, "source_count": 7, "total": 7,
            "coverage": {"status": "complete", "hasMore": False, "matchedCount": 7},
            "items": [{"affair_id": str(i), "title": f"补签申请单 private-{i}", "category": "协同"} for i in range(7)]}
        config = validate_central_mcp_server_config(host="127.0.0.1", port=8790, public_base_url="http://testserver",
                                                     tls_cert=None, tls_key=None)
        app = create_central_mcp_server(service=service, identity_store=identities, config=config,
                                        auth_card_base_url=service.trusted_card_base_url)
        with TestClient(app.streamable_http_app()) as client:
            asyncio.run(_probe(client, tmp_path / "plugin", identity, text_only))
    finally:
        fixture.close()
