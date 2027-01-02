"""Action fanout inside real native turns. Only synthetic identities and downstream data."""
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversations as conv
from agentbridge.core import conversation_tool_prepare as forms, conversation_actions as actions
from agentbridge.core.store_transactions import store_transaction
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.web_items import present, post
from tests.test_native_authoring_routes import _start, current_pi, pi, route, OWNER
from tests.test_native_cross_endpoint import _hash, _checked
from tests.test_native_files import ADDRESS, PERSON, _report
from tests.test_native_form_proposals import SLOT


def _group(op, opened, *items):
    calls = [dict(key=k, args=a, nativeId=uuid4().hex, callId=uuid4().hex) for k, a in items]
    proof = dict(**_checked(op, opened), batchId=uuid4().hex, calls=calls)
    if len(calls) > 1:
        broken = [calls[0], dict(calls[1], nativeId=calls[0]["nativeId"])]
        assert not op("toolStep", **dict(proof, calls=broken))["allowed"]
    reply = op("toolStep", **proof)
    assert reply["mode"] == "continue", reply.get("mode")
    assert op("toolStatus", **proof) == op("toolStep", **proof) == reply
    results = reply["toolSession"]["groups"][-1]["results"]
    assert [r["nativeId"] for r in results] == [c["nativeId"] for c in calls]
    assert all(set(r) == {"nativeId", "content"} for r in results)
    return reply, [json.loads(r["content"]) for r in results]


@pytest.mark.parametrize("channel", ("web", "telegram"))
def test_two_cards_login_file_and_unrelated_read(route, channel, monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import Mock
    from tests.support.action_matrix_acceptance import MatrixOaTransport, MatrixOaWorker
    service = route.service
    from agentbridge.adapters.seeyon_central import SeeyonCentralAdapter
    from agentbridge.adapters.smartlight import SmartlightCentralAdapter
    from tests.support.business_draft_acceptance import HTTP_ORIGIN
    service.adapter = service._adapters_by_system["oa"] = SeeyonCentralAdapter(base_url=HTTP_ORIGIN)
    service._adapters_by_system["smartlight"] = SmartlightCentralAdapter(base_url="https://lighting.invalid/smartlight")
    fixture = MatrixOaTransport(service.home / "synthetic-oa-views.json")
    monkeypatch.setitem(service._worker_factories_by_system, "oa", lambda *_: MatrixOaWorker(fixture))
    monkeypatch.setitem(service._worker_factories_by_system, "smartlight", lambda *_: nullcontext(Mock()))
    grant_permissions(service.user_grants, OWNER, PERMISSIONS)
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref=OWNER)
    oa = service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
    service.session_states.save(session["session_id"], {"cookies": []})
    sl = service.sessions.get_or_create(user_subject=OWNER, system_id="smartlight", expected_principal_ref=OWNER)
    service.sessions.mark_expired(sl["session_id"], "expired")
    file_lab = SimpleNamespace(service=service, sessions={"oa": oa})
    invoke, events = service.invoke, []

    def synthetic(**kw):
        name = kw["capability_name"]
        events.append(name)
        if name in (forms.MEETING, forms.ROOM):
            response = invoke(**kw)
            assert response.get("status") == "requires_user_action", (response.get("status"), response.get("error", {}).get("code"))
            return response
        assert name == "oa.addressbook.export"
        return _report(file_lab, **kw)

    monkeypatch.setattr(service, "invoke", synthetic)
    op, opened = _start(route, channel, monkeypatch, "准备会议及用室，登录照明，另导出联系人。",
                        oa=True, smartlight=True, files=True, trustedCards=True, trustedPrepare=True, links=True)
    meeting, room = forms.KEYS[forms.MEETING], forms.KEYS[forms.ROOM]
    wanted = [meeting, room, "oa_session_login", "smartlight_session_login", ADDRESS, catalog.PROFILE]
    if not set(wanted) <= {t["name"] for t in opened["toolSession"]["tools"]}:
        opened, _ = _group(op, opened, ("describe", dict(keys=wanted)))
    reply, results = _group(op, opened,
        (meeting, dict(mode="prepare", display="card", **SLOT, subject="周报")),
        (meeting, dict(mode="prepare", subject=42)),
        (room, dict(mode="prepare", **SLOT, purpose="周报讨论")),
        ("oa_session_login", {}), ("smartlight_session_login", {}), (ADDRESS, PERSON))
    assert [r.get("status") for r in results] == [
        "succeeded", "invalid_arguments", "succeeded", "active", "login_card_prepared", "confirmation_required"]
    assert all(results[i]["result"] == dict(cardPrepared=True, submitted=False) for i in (0, 2))
    assert results[4]["cardPrepared"] is True and results[4]["system"] == "smartlight"
    assert events == [forms.MEETING, forms.ROOM]
    reply, _ = _group(op, reply, (catalog.PROFILE, {}))
    answer = "两张卡片请分别核对，照明请使用安全登录卡，联系人导出仍待确认。"
    assert op("finish", **_checked(op, reply), answer=answer)["allowed"]
    proof = dict(answerHash=_hash(answer), presentationVersion=3)
    if channel == "telegram":
        result = op("deliver", **proof)
        assert result["allowed"] and len(result["tails"]) == 1 and not result.get("fileCount")
        assert op("present", **proof, displayHash=result["displayHash"], partCount=1,
                  messageIds=[101], complete=True)["allowed"]
    items = present(service, OWNER)
    assert [a["kind"] for a, _ in items] == ["card", "card", "login", "confirm"]
    assert items[2][0]["task"]["card"]["action"] == "open"
    assert items[2][0]["task"]["card"]["label"] == "安全登录"
    assert post(service, OWNER, items[2][1], action="openCard")["url"].startswith(service.trusted_card_base_url)
    assert "http" not in str(results) and not any(a["actionId"] in str(reply) for a, _ in items)
    body = items[-1][1]
    assert post(service, OWNER, body, decision="confirm")["state"] == "completed"
    with pytest.raises(WorkspaceConflictError):
        post(service, OWNER, body, decision="confirm")
    updated = present(service, OWNER)
    assert [a["kind"] for a, _ in updated] == ["card", "card", "login", "confirm", "file"]
    assert [a["position"] for a, _ in updated[:-1]] == [a["position"] for a, _ in items]
    assert len(events) == 3
    if channel == "telegram":
        assert op("deliver", **proof)["fileCount"] == 1
        f = op("fileClaim", answerHash=proof["answerHash"])["file"]
        ack = dict(answerHash=proof["answerHash"], fileId=f["id"], sha256=f["sha256"], messageId="102")
        for _ in range(2):
            assert op("fileAck", **ack)["allowed"]
    else:
        item, binding = updated[-1]
        fid = item["toolFiles"][0]["id"]
        payload = post(service, OWNER, binding, action="toolFile", id=fid)
        assert post(service, OWNER, binding, action="toolFileAck", id=fid, sha256=payload["sha256"])["received"]
    with store_transaction(service.workspace) as db:
        rows = actions.rows(db, reply["turnId"])
        assert len({a["task_id"] for a in rows if a["kind"] == "card"}) == 2
        assert len({a["task_id"] for a in rows if a["kind"] == "login" and a["task_id"] and a["interaction_id"]}) == 1
        assert not any(a["task_id"] in str(reply) for a in rows if a["task_id"])
        assert not db.execute("SELECT 1 FROM conversation_task_turns").fetchone()
        assert db.execute("SELECT count(*) FROM auth_challenges WHERE system_id='smartlight'").fetchone()[0] == 1
        assert not db.execute("SELECT 1 FROM auth_challenges WHERE system_id='oa'").fetchone()
        assert db.execute("SELECT count(*) FROM conversation_effects WHERE state='completed'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM conversation_item_receipts WHERE state='received'").fetchone()[0] == 1
        assert not db.execute("PRAGMA foreign_key_check").fetchall()

        assert db.execute("SELECT 1 FROM conversation_result_versions WHERE slot=1").fetchone()
        cursor = conv.cursor(db, OWNER)
        conv.handle_web(db, OWNER, None, None, conv.endpoints(db, OWNER),
                        dict(action="clear" if channel == "web" else "close", conversationId=cursor["active"],
                             expectedRevision=cursor["revision"], epoch=cursor["epoch"], requestKey=uuid4().hex),
                        service=service)
        for table in ("actions", "item_receipts", "result_versions", "result_sources", "tool_files", "tool_calls"):
            assert not db.execute("SELECT 1 FROM conversation_" + table).fetchone()
        assert db.execute("SELECT 1 FROM conversation_effects WHERE state='completed' AND action_id IS NULL").fetchone()
        assert db.execute("SELECT 1 FROM conversation_turns WHERE prompt='' AND answer IS NULL AND state='erased'").fetchone()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    with pytest.raises(WorkspaceConflictError):
        post(service, OWNER, body, decision="confirm")
    assert not op("deliver", **proof).get("allowed")


@pytest.mark.parametrize("interrupted", [False, True])
def test_legacy_read_offer_still_needs_a_real_owner_click(tmp_path, monkeypatch, interrupted):
    from tests.support.native_actions import legacy_oa_offers
    legacy_oa_offers(monkeypatch)
    from unittest.mock import patch
    import time

    from tests.support.native_tool_scenarios import OWNER as owner, workspace
    from tests.test_native_tool_oa import _client, _ok, ITEM, SENT, DETAIL, OPINIONS, CONSENT

    class Interrupted(BaseException):
        pass

    with workspace(tmp_path) as lab:
        client = _client(lab, monkeypatch)
        service = client.service
        monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True, oa=True, links=True)]))
        client.open("读取我的已发事项和意见" + CONSENT)
        with patch.object(service, "invoke", return_value=_ok(collection="sent", items=[ITEM])) as downstream:
            listed, = client.call((SENT, {}))
            ref = dict(rowRef=listed["result"]["items"][0]["rowRef"])
            proposals = client.call((DETAIL, ref), (OPINIONS, ref))
            assert [p["status"] for p in proposals] == ["confirmation_required"] * 2
            client.finish("待确认后再读取。")
            (item, detail), (_, opinions) = present(service, owner)
            assert ITEM["title"] in item["summary"] and "已读" in item["title"]
            downstream.reset_mock()
            with pytest.raises(WorkspaceConflictError):
                post(service, owner, dict(detail, position=opinions["position"]), decision="confirm")
            downstream.assert_not_called()
            if interrupted:
                downstream.side_effect = Interrupted()
                with pytest.raises(Interrupted):
                    post(service, owner, detail, decision="confirm")
            else:
                downstream.return_value = _ok(collection="sent", source_item=ITEM, detail=dict(text="真实读取"))
                assert post(service, owner, detail, decision="confirm")["state"] == "completed"
            assert downstream.call_args.kwargs["arguments"]["affair_id"] == ITEM["affair_id"]
            with pytest.raises(WorkspaceConflictError):
                post(service, owner, detail, decision="confirm")
            assert post(service, owner, opinions, decision="reject")["state"] == "rejected"
            with store_transaction(service.workspace) as db:
                actions.expire(db, time.time() + 1000)
                expected = "unknown" if interrupted else "completed"
                assert [r[0] for r in db.execute("SELECT state FROM conversation_effects")] == [expected]
            with pytest.raises(WorkspaceConflictError):
                post(service, owner, detail, decision="confirm")
            downstream.assert_called_once()


def test_mixed_delivery_labels_match_each_actual_waiting_item():
    import sqlite3
    import time
    from agentbridge.core import conversation_tool_display as display, conversation_tool_plans as plans

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE conversation_actions (kind,task_id,interaction_id,expires,turn,call_id,state,item)")
    db.execute("CREATE TABLE agent_tasks (task_id,current_interaction_id,status)")
    db.execute("INSERT INTO agent_tasks VALUES ('task','iid','waiting_user')")
    calls = []
    for key, kind in [(forms.KEYS[forms.MEETING], "card"), (plans.PREPARE, "confirm")]:
        calls.append(dict(key=key, args=dict(display="card"), callId=key))
        db.execute("INSERT INTO conversation_actions VALUES (?,'task','iid',?,'turn',?,'waiting',0)",
                   (kind, time.time() + 30, catalog.digest(key)))
    outputs = [dict(status="succeeded", result=dict(cardPrepared=True)), dict(status="confirmation_required")]
    first, second = display.ready_card(db, "turn", calls, outputs).splitlines()
    assert first.startswith("1. 核对卡") and "尚未提交" in first
    assert second.startswith("2. 确认项") and "任务计划" in second and "核对卡" not in second
    db.execute("UPDATE conversation_actions SET state='expired' WHERE kind='confirm'")
    assert not display.ready_card(db, "turn", calls, outputs)
    db.close()


@pytest.mark.parametrize("channel", ["web", "telegram"])
@pytest.mark.parametrize("count", [1, 2])
def test_terminal_card_arrives_without_tail_and_late_answer_cannot_reopen(route, channel, monkeypatch, count):
    from tests.support.action_matrix_acceptance import MatrixOaTransport, MatrixOaWorker
    from agentbridge.adapters.seeyon_central import SeeyonCentralAdapter
    from tests.support.business_draft_acceptance import HTTP_ORIGIN

    service = route.service
    service.adapter = service._adapters_by_system["oa"] = SeeyonCentralAdapter(base_url=HTTP_ORIGIN)
    fixture = MatrixOaTransport(service.home / "meeting.json")
    monkeypatch.setitem(service._worker_factories_by_system, "oa", lambda *_: MatrixOaWorker(fixture))
    grant_permissions(service.user_grants, OWNER, PERMISSIONS)
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref=OWNER)
    service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
    service.session_states.save(session["session_id"], {"cookies": []})
    op, view = _start(route, channel, monkeypatch, "请准备一次会议，主题是周报。", oa=True,
                      trustedCards=True, trustedPrepare=True, links=True)
    proof = _checked(op, view)
    call = dict(key=forms.KEYS[forms.MEETING], args=dict(mode="prepare", display="card", subject="周报", **SLOT),
                nativeId=uuid4().hex, callId=uuid4().hex)
    calls = [call]
    if count == 2:
        calls.append(dict(call, args=dict(call["args"], subject="月报"), nativeId=uuid4().hex, callId=uuid4().hex))
    request = dict(**proof, batchId=uuid4().hex, calls=calls)
    result = op("toolStep", **request)
    assert result["mode"] == "direct"
    assert op("toolStatus", **request) == result
    proof["snapshotId"] = result["snapshotId"]
    assert not op("finish", **proof, answer="已提交")["allowed"]
    answer = result["directReply"]
    assert answer.count("核对卡 · ") == count and "尚未提交" in answer and "会议" in answer
    assert op("finish", **proof, answer=answer)["allowed"]
    receipt = dict(answerHash=_hash(answer), presentationVersion=3)
    if channel == "telegram":
        display = op("deliver", **receipt)
        assert display["allowed"] and not display["tails"]
        assert op("present", **receipt, displayHash=display["displayHash"], partCount=1,
                  messageIds=[101], complete=True)["allowed"]
    else:
        assert op("deliver", answerHash=_hash(answer))["allowed"]
    items = present(service, OWNER)
    assert len(items) == count
    item, body = items[0]
    assert item["task"]["card"]["action"] == "open"
    post(service, OWNER, body, action="cancelItem", decision="confirm")
    assert not op("finish", **proof, answer="迟到的补充说明")["allowed"]
    with service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM conversation_actions WHERE kind='card'").fetchone()[0] == count
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
    (latest, _), *remaining = present(service, OWNER)
    assert latest["task"]["card"]["action"] is None
    assert len(remaining) == count - 1
    assert all(i["task"]["card"]["action"] == "open" for i, _ in remaining)
