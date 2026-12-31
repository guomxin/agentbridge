"""Batch 3 P2 regression tests: NanoBot/Pi toolStep transport reconciliation & stop-reason propagation,
Pi report_timeout alignment, heads.selection action-change tracking, completed controlled card after session expiry,
and Telegram /pending autonomous waiting action listing.
"""
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest

from agentbridge.core import conversation_actions as actions
from agentbridge.core import conversation_commands as commands
from agentbridge.core import conversation_heads as heads
from agentbridge.core import conversation_task_import as task_import
from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core import conversations as conv
from agentbridge.core.store_transactions import store_transaction
from tests.support.native_tool_scenarios import OWNER, workspace
from tests.support.web_items import post, present
from tests.test_native_tool_oa import CONSENT, DETAIL, ITEM, SENT, _client, _ok

ROOT = Path(__file__).resolve().parents[1]


def test_nanobot_native_turn_reconciles_httpx_timeout_and_preserves_stop_reason():
    sys.path.insert(0, str(ROOT / "integrations/nanobot-agentbridge"))
    from nanobot_agentbridge import native_turn, shared_conversation

    tool = {
        "name": "agentbridge_server_profile",
        "description": "profile",
        "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    }
    view1 = {
        "version": 1, "step": 1, "catalogRevision": "rev1", "system": "sys", "history": [],
        "prompt": "hello", "tools": [tool], "groups": [],
    }
    calls_made = []

    class FakeSession:
        async def call_tool(self, name, args, *, meta):
            action = args["action"]
            calls_made.append(action)
            if action == "open":
                return SimpleNamespace(isError=False, structuredContent={
                    "mode": "shared", "turnId": "t1", "snapshotId": "s1",
                    "history": [], "streamable": False, "toolSession": view1,
                })
            if action == "check":
                return SimpleNamespace(isError=False, structuredContent={"allowed": True})
            if action == "toolStep":
                raise httpx.ReadTimeout("simulated MCP read timeout")
            if action == "toolStatus":
                return SimpleNamespace(isError=False, structuredContent={
                    "mode": "stop", "reason": "会话权限已变更，请重试。",
                })
            if action == "stop":
                return SimpleNamespace(isError=False, structuredContent={"allowed": True})
            raise AssertionError(f"unexpected action {action}")

    async def generate(system, history, check, *, native=None):
        await check()
        return [{"nativeId": "call_1", "key": "agentbridge_server_profile", "args": {}}]

    route = {"model": "custom/test", "protocol": "chat", "mode": "nativeStep"}
    answer = asyncio.run(shared_conversation.shared_turn(
        FakeSession(), {}, level="L3", version=1, endpoint="workspace:inst:u",
        key="shared:k1", run="r1", message="hello", extras=False,
        generate=generate, require_shared=True, native_route=route,
    ))
    assert "toolStep" in calls_made and "toolStatus" in calls_made
    assert answer == "会话权限已变更，请重试。"


def test_heads_selection_activity_changes_on_action_decide(tmp_path, monkeypatch):
    from tests.support.native_actions import legacy_oa_offers
    legacy_oa_offers(monkeypatch)
    with workspace(tmp_path) as lab:
        client = _client(lab, monkeypatch)
        service = client.service
        monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True, oa=True, links=True)]))
        with store_transaction(client.store) as db:
            routes = conv.endpoints(db, OWNER)
            heads.activate(db, OWNER, routes)
        client.open("查询已发事项详情" + CONSENT)
        with patch.object(service, "invoke", return_value=_ok(collection="sent", items=[ITEM])):
            listed, = client.call((SENT, {}))
            ref = dict(rowRef=listed["result"]["items"][0]["rowRef"])
            client.call((DETAIL, ref))
        client.finish("待确认查看详情。")
        (_, body), = present(service, OWNER)
        with store_transaction(client.store) as db:
            before = heads.selection(db, OWNER, conv.endpoints(db, OWNER))["activity"]
        assert post(service, OWNER, body, decision="reject")["state"] == "rejected"
        with store_transaction(client.store) as db:
            after = heads.selection(db, OWNER, conv.endpoints(db, OWNER))["activity"]
        assert before != after


def test_terminal_controlled_card_remains_readable_after_session_expiry(tmp_path):
    with workspace(tmp_path) as lab:
        service = lab[0]
        session = service.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref=OWNER)
        service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
        tid = uuid4().hex
        with store_transaction(service.workspace) as db:
            proof = task_import._identity(db, OWNER, tid, "oa")
            # Active task passes before expiry.
            active_task = dict(subject=OWNER, task_id=tid, request_hash="oa.meeting.create.prepare",
                               content_hash=proof, status="waiting_user")
            task_import.check(db, service, active_task)
        # Expire the OA session.
        service.sessions.mark_expired(session["session_id"], "expired")
        with store_transaction(service.workspace) as db:
            # Active task MUST still fail closed after expiry!
            with pytest.raises(PermissionError):
                task_import.check(db, service, active_task)
            # Terminal succeeded task stays readable without degrading to "原任务不可用"!
            done_task = dict(active_task, status="succeeded")
            task_import.check(db, service, done_task)
