"""Cross-host read renewal. Only local fixtures and synthetic users."""
import json
import os
import re
from types import SimpleNamespace

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_store as receipts
from agentbridge.core import conversations
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.core.store_transactions import store_transaction
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.native_tool_scenarios import OWNER, mark_rendered
from tests.test_native_cross_endpoint import _checked, _finish, _hash, conversation
from tests.test_native_multisource import OA, READ, SEARCH, _group, shared


ANSWER = "核对结果 X-174"
OTHER = "smartlight.energy.read"
NEEDED = "smartlight.status.read"


@pytest.fixture
def reads(shared, monkeypatch):
    service, start, visible = shared
    calls = []
    for system in ("smartlight", "oa", "taihua"):
        session = service.sessions.get_or_create(user_subject=OWNER, system_id=system, expected_principal_ref=OWNER)
        service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)

    def invoke(**kwargs):
        key = kwargs["capability_name"]
        calls.append(key)
        result = {
            "smartlight.rtu.status.list": dict(page=1, size=3, items=[dict(id=17, model="X-174")]),
            "oa.workflow.pending.list": dict(collection="pending", count=1,
                                              items=[dict(title="X-174", affair_id="31")]),
            "yuque.document.search": dict(items=[dict(id=173, title="X-174")]),
            "taihua.project.search": dict(items=[dict(id=137, name="X-174")]),
        }[key]
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", invoke)
    return SimpleNamespace(service=service, start=start, visible=visible, calls=calls, store=service.workspace)


def _change(lab, *missing):
    return grant_permissions(lab.service.user_grants, OWNER, set(PERMISSIONS) - set(missing))


def _read(lab, key=READ, args=None, *, show=True):
    op, view = lab.start("pi-web", "核对 X-174 的原始记录")
    view, (result,) = _group(op, view, (key, args or {}))
    assert "X-174" in str(result["result"])
    _finish(op, view, ANSWER)
    lab.reply = view
    if show:
        mark_rendered(lab)
    return op, result["resultRef"]


def _saved(lab):
    with lab.store._connect() as db:
        r = db.execute("SELECT * FROM conversation_tool_resume WHERE turn=?", (lab.reply["turnId"],)).fetchone()
        return receipts.unseal(lab.service, dict(turn="resume/" + r["turn"], sealed=r["sealed"]))


@pytest.mark.parametrize("key,args", [
    (READ, {}), (OA, {}), (SEARCH, {"query": "X-174"}), ("taihua_project_search", {"keyword": "X-174"})])
def test_only_new_fact_reference_survives_unrelated_grant_changes(reads, key, args):
    first, old = _read(reads, key, args)
    saved = _saved(reads)
    _change(reads, OTHER)
    _change(reads, OTHER, "smartlight.maintenance.read")
    assert first("deliver", answerHash=_hash(ANSWER))["allowed"] and ANSWER in reads.visible()
    op, view = reads.start("nanobot-telegram", "沿用刚才的结果核对编号。")
    assert ANSWER in str(view["toolSession"]["history"])
    ref, = re.findall(r'"resultRef":"([a-f0-9]+)"', view["toolSession"]["system"])
    assert ref != old and old not in str(view)
    view, (stale, new) = _group(op, view, ("read_result", dict(resultRef=old)), ("read_result", dict(resultRef=ref)))
    assert stale["status"] == "invalid_arguments" and stale["executed"] is False
    assert "X-174" in new["text"] and "rowRef" not in new["text"] and "link" not in new["text"]
    _finish(op, view, "已读取旧记录。")
    assert saved == _saved(reads) and len(reads.calls) == 1
    _change(reads, OTHER)
    assert "已读取旧记录。" not in reads.visible() and ANSWER in reads.visible()


@pytest.mark.parametrize("scenario", [
    "revoked", "withdraw_restore", "grant_gap", "unknown_proof", "expired", "not_shown", "session", "principal",
    "lost_token", "other_subject", "changed_route", "tampered_calls", "catalog_change",
])
def test_reauthorization_requires_continuity_and_original_receipts(reads, monkeypatch, scenario):
    first, old = _read(reads, show=scenario != "not_shown")
    grant = _change(reads, NEEDED if scenario in {"revoked", "withdraw_restore"} else OTHER)
    service = reads.service
    tid = reads.reply["turnId"]
    if scenario == "withdraw_restore":
        _change(reads)
    elif scenario == "session":
        item = service.sessions.find(user_subject=OWNER, system_id="smartlight")
        service.sessions.mark_expired(item["session_id"])
        service.sessions.activate(item["session_id"], observed_principal_ref=OWNER)
    elif scenario == "catalog_change":
        stamps = service.skill_catalog_stamps(OWNER)
        monkeypatch.setattr(service, "skill_catalog_stamps", lambda _: dict(stamps, catalogVersion="changed"))
    elif scenario == "changed_route":
        rules = [r for r in json.loads(os.environ[catalog.ROUTES]) if r["host"] != "pi"]
        monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    elif scenario == "lost_token":
        with reads.store._connect() as db:
            token = conversations.endpoints(db, OWNER)["pi-web"]["credential"]
        McpIdentityTokenStore(service.db_path).revoke(token)
    elif scenario == "unknown_proof":
        saved = _saved(reads)
        del saved["revalidation"]
        with store_transaction(reads.store) as db:
            db.execute("UPDATE conversation_tool_resume SET sealed=? WHERE turn=?",
                       (receipts.seal(service, "resume/" + tid, saved), tid))
    elif scenario == "grant_gap":
        _change(reads)
        with store_transaction(reads.store) as db:
            db.execute("DELETE FROM user_business_grant_events WHERE user_subject=? AND revision=?",
                       (OWNER, grant["revision"]))
    elif scenario in {"expired", "principal", "other_subject", "tampered_calls"}:
        with store_transaction(reads.store) as db:
            if scenario == "expired":
                db.execute("UPDATE conversation_tool_resume SET expires=0")
            elif scenario == "principal":
                db.execute("UPDATE sessions SET downstream_principal_ref='someone' WHERE system_id='smartlight'")
            elif scenario == "other_subject":
                db.execute("UPDATE user_business_grant_events SET user_subject='user-b' WHERE user_subject=? AND revision=?",
                           (OWNER, grant["revision"]))
            else:
                db.execute("UPDATE conversation_tool_calls SET result_hash='changed'")
    assert ANSWER not in reads.visible()
    assert not first("deliver", answerHash=_hash(ANSWER)).get("allowed")
    op, view = reads.start("openclaw-telegram", "找之前的记录。")
    assert old not in str(view) and "X-174" not in str(view)
    view, (found,) = _group(op, view, ("search_context", dict(query="X-174")))
    assert not found["result"]["items"] and len(reads.calls) == 1


def test_revoke_between_new_reference_issue_and_use(reads):
    _read(reads)
    _change(reads, OTHER)
    op, view = reads.start("openclaw-telegram", "看上一条结果")
    assert '"resultRef"' in view["toolSession"]["system"]
    proof = _checked(op, view)
    _change(reads, NEEDED)
    assert not op("finish", **proof, answer="X-174").get("allowed")
    assert ANSWER not in reads.visible() and len(reads.calls) == 1


def test_renewal_drops_oa_watch_and_prepare_targets(reads, monkeypatch):
    rules = [dict(r, trustedPrepare=True, watches=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    monkeypatch.setattr(reads.service, "invoke", lambda **kw: dict(status="succeeded", result=dict(
        collection="sent", items=[dict(title="X-174", affair_id="a123", date="2026-10-15")])))
    _read(reads, "oa_workflow_sent_list")
    saved = _saved(reads)
    old, = saved["proposals"]
    _change(reads, OTHER)
    op, view = reads.start("nanobot-telegram", "再看看刚才的结果")
    assert '"resultRef"' in view["toolSession"]["system"]
    assert old not in str(view) and "a123" not in str(view)
    with reads.store._connect() as db:
        state = receipts.unseal(reads.service, receipts.run(db, view["turnId"]))
    assert "proposalRows" not in state["private"] and "resume" not in state["private"]
    _finish(op, view, "已查看记录。")
