"""Read-only handoff of independently authorized, immutable results."""
import json

import pytest

from agentbridge.core.store_transactions import store_transaction
from tests.support.native_tool_scenarios import OWNER, mark_rendered
from tests.test_native_cross_endpoint import ENDS, _checked, _finish, _hash, conversation
from tests.test_native_multisource import ANALYZE, READ, SEARCH, _group, shared
from tests.test_native_revalidation import _change, reads


MIXED = "设备 1 条，手册 1 条。"
MODEL = "原设备的型号为 X-174。"


def _mixed(lab, *, analyze=False, source="pi-web"):
    op, view = lab.start(source, "查设备和手册，只报数量。")
    view, (device, doc) = _group(op, view, (READ, {}), (SEARCH, {"query": "X-174"}))
    assert "model" in str(device) and "title" in str(doc)
    if analyze:
        args = dict(resultRef=device["resultRef"], rightRef=doc["resultRef"],
                    leftKey="model", rightKey="title", join="left")
        view, (combined,) = _group(op, view, (ANALYZE, args))
        assert combined["result"]["counts"]["joinedRows"] == 1
    _finish(op, view, MIXED)
    lab.reply = view
    if source.endswith("web"):
        mark_rendered(lab)
    else:
        assert op("present", answerHash=_hash(MIXED), messageIds=[lab.start.next_message()], complete=True,
                  presentationVersion=2, partCount=1)["allowed"]
    return device["resultRef"], doc["resultRef"]


@pytest.mark.parametrize("change", ["none", "expired", "relogin", "rebind", "revoked", "regranted",
                                    "noHistory", "missing-proof", "revoked-analysis", "valid-analysis"])
def test_mixed_source_no_fetch_uses_only_intact_facts(reads, change):
    old = _mixed(reads, analyze=change.endswith("-analysis"))
    service = reads.service
    limits = {"noFetch": True}
    expected = [READ]
    if change in {"none", "valid-analysis"}:
        expected += [SEARCH]
        if change == "valid-analysis":
            expected += [ANALYZE]
    elif change in {"relogin", "expired", "rebind"}:
        sid = service.sessions.find(user_subject=OWNER, system_id="yuque")["session_id"]
        service.sessions.mark_expired(sid)
        if change == "relogin":
            service.sessions.activate(sid, observed_principal_ref=OWNER)
        elif change == "rebind":
            service.sessions.rebind_expected_principal(sid, expected_principal_ref="other", reason="fixture")
    elif change == "noHistory":
        limits["noHistory"] = True
        expected = []
    elif change == "missing-proof":
        with store_transaction(reads.store) as db:
            db.execute("DELETE FROM conversation_result_sources WHERE source_key='yuque'")
    else:
        _change(reads, "yuque.content.read")
        if change == "regranted":
            _change(reads)
    op, view = reads.start("nanobot-telegram", "请复查刚才设备型号。", turn_limits=limits)
    if change in {"revoked", "regranted", "revoked-analysis", "rebind", "noHistory"}:
        assert MIXED not in str(view)
    assert not any(ref in str(view) for ref in old)
    assert not {READ, SEARCH}.intersection(t["name"] for t in view["toolSession"]["tools"])
    view, (listed,) = _group(op, view, ("list_results", {}))
    items = listed["result"]["items"]
    assert [item["source"] for item in items] == expected
    assert all(item["historical"] and item["version"] == 1 for item in items)
    if expected:
        view, (page, stale) = _group(op, view, ("read_result", {"resultRef": items[0]["resultRef"]}),
                                    ("read_result", {"resultRef": old[1]}))
        assert "X-174" in page["text"] and "title" not in page["text"]
        assert stale["status"] == "invalid_arguments" and stale["executed"] is False
        _finish(op, view, MODEL)
        assert MODEL in reads.visible()
        if change.startswith("revoked"):
            with reads.store._connect() as db:
                assert not db.execute("SELECT 1 FROM conversation_dependencies WHERE turn=? AND source=?",
                                      (view["turnId"], reads.reply["turnId"])).fetchone()
            _change(reads, "smartlight.status.read")
            assert MODEL not in reads.visible()
            assert not op("deliver", answerHash=_hash(MODEL)).get("allowed")
    assert sorted(reads.calls) == ["smartlight.rtu.status.list", "yuque.document.search"]


@pytest.mark.parametrize("source", ENDS)
@pytest.mark.parametrize("target", ENDS)
@pytest.mark.parametrize("change", ["expired", "logs-revoked", "yuque-revoked", "device-regranted"])
def test_mixed_source_partial_permissions_across_endpoints(reads, source, target, change, monkeypatch):
    if change == "logs-revoked":
        from agentbridge.database.independent import IndependentDatabase
        from tests.database_fixtures import configured_source
        from tests.test_native_database_tools import SID, STATS
        configured_source(reads.service.home, SID)
        database = IndependentDatabase(reads.service.home)
        database.grants.set(OWNER, [STATS], source_id=SID)
    old = _mixed(reads, source=source)
    expected = [READ]
    if change == "expired":
        sid = reads.service.sessions.find(user_subject=OWNER, system_id="yuque")["session_id"]
        reads.service.sessions.mark_expired(sid)
    elif change == "logs-revoked":
        database.grants.set(OWNER, [], source_id=SID)
        expected.append(SEARCH)
    elif change == "yuque-revoked":
        _change(reads, "yuque.content.read")
    else:
        _change(reads, "smartlight.status.read")
        _change(reads)
        expected = [SEARCH]
    if target.endswith("-web"):
        from agentbridge.core import conversations
        from tests.support.native_tool_scenarios import base
        # The actual workspace excludes revoked prose from its signed ticket
        # list. The original sender's completion and delivery receipts remain.
        with reads.store._connect() as db:
            view = conversations.view(db, OWNER, conversations.endpoints(db, OWNER), service=reads.service)
        if change in {"yuque-revoked", "device-regranted"}:
            assert not view["context"]["seen"]
        signed = view["context"]
        monkeypatch.setattr(base, "_signed_web_view", lambda *a, **kw: signed)
    op, view = reads.start(target, "复核型号。", turn_limits={"noFetch": True})
    if change in {"yuque-revoked", "device-regranted"}:
        assert MIXED not in str(view)
    assert not any(ref in str(view) for ref in old)
    view, (listed,) = _group(op, view, ("list_results", {}))
    assert [item["source"] for item in listed["result"]["items"]] == expected
    entry = listed["result"]["items"][0]
    view, (page, stale) = _group(op, view, ("read_result", {"resultRef": entry["resultRef"]}),
                                ("read_result", {"resultRef": old[0]}))
    assert stale["status"] == "invalid_arguments" and stale["executed"] is False
    field = "model" if entry["source"] == READ else "title"
    assert json.loads(page["text"])["result"]["items"][0][field] == "X-174"
    reply = MODEL if field == "model" else "手册标题为 X-174。"
    _finish(op, view, reply)
    assert reply in reads.visible() and len(reads.calls) == 2


@pytest.mark.parametrize("fault", ["removed", "generation", "tampered", "returned", "late-revoke"])
def test_result_only_proof_checked_at_use_finish_and_history(reads, fault):
    _mixed(reads)
    _change(reads, "yuque.content.read")
    op, view = reads.start("nanobot-telegram", "仅复查型号。", turn_limits={"noFetch": True})
    view, (listed,) = _group(op, view, ("list_results", {}))
    item, = listed["result"]["items"]
    view, (page,) = _group(op, view, ("read_result", {"resultRef": item["resultRef"]}))
    assert "X-174" in page["text"]
    if fault in {"returned", "late-revoke"}:
        _finish(op, view, MODEL)
        assert MODEL in reads.visible()
    else:
        proof = _checked(op, view)
    if fault in {"removed", "returned"}:
        with store_transaction(reads.store) as db:
            db.execute("UPDATE conversation_turn_contexts SET options=json_remove(options,'$.resultSource') "
                       "WHERE turn=?", (view["turnId"],))
    elif fault == "generation":
        sid = reads.service.sessions.find(user_subject=OWNER, system_id="smartlight")["session_id"]
        reads.service.sessions.mark_expired(sid)
        reads.service.sessions.activate(sid, observed_principal_ref=OWNER)
    elif fault == "tampered":
        with store_transaction(reads.store) as db:
            db.execute("UPDATE conversation_result_versions SET digest='wrong' WHERE turn=? AND kind=?",
                       (reads.reply["turnId"], READ))
    else:
        _change(reads, "smartlight.status.read")
        _change(reads)
    if fault in {"returned", "late-revoke"}:
        assert MODEL not in reads.visible()
    else:
        assert not op("finish", **proof, answer=MODEL).get("allowed")
    assert len(reads.calls) == 2


@pytest.mark.parametrize("fault", ["valid", "disabled", "partial", "other-version", "joined", "changed-answer"])
def test_display_order_requires_receipt_and_exact_original_delivery(reads, monkeypatch, fault):
    from agentbridge.core import conversation_controls as controls, conversation_tool_catalog as catalog
    from agentbridge.core import conversation_tool_resources as resources, conversation_tool_resume as resume

    _mixed(reads, source="pi-telegram")
    tid = reads.reply["turnId"]
    with store_transaction(reads.store) as db:
        parent = db.execute("SELECT * FROM conversation_turns WHERE id=?", (tid,)).fetchone()
        pair = list(db.execute("SELECT result_id,version FROM conversation_result_versions "
                               "WHERE turn=? AND kind=?", (tid, READ)).fetchone())
        if fault == "other-version":
            pair[1] += 1
        receipt = dict(version=pair, positions=[1], answer=catalog.digest(MIXED))
        state = dict(direct=MIXED if fault != "changed-answer" else "另一个答复", route={"autonomy": True},
                     binding={"agentHost": "pi"}, private=dict(displayReceipt=receipt, joined=fault == "joined"))
        resume.save(db, reads.service, parent, state, MIXED)
        if fault == "disabled":
            monkeypatch.setenv(controls.ENV, "presentation-use")
        if fault == "partial":
            db.execute("DELETE FROM conversation_presentations WHERE turn=?", (tid,))
        value = resources.projections(db, reads.service, parent)
        assert [s[0] for s in value["snapshots"]] == [READ, SEARCH]
        for key, raw, _ in value["snapshots"]:
            output = json.loads(raw)["result"]
            if fault == "valid" and key == READ:
                assert output["displayedSourcePositions"] == [1]
            else:
                assert "displayedSourcePositions" not in output


def test_model_selected_subset_survives_handoff_without_reordering_source(reads, monkeypatch):
    from tests.support.native_display import direct

    def invoke(**kw):
        reads.calls.append(kw["capability_name"])
        return dict(status="succeeded", result=dict(page=1, size=3, total=3,
                    items=[dict(id=n, model=f"X-{n}") for n in (1, 2, 3)]))

    monkeypatch.setattr(reads.service, "invoke", invoke)
    op, view = reads.start("pi-web", "核对设备列表。")
    view, (devices,) = _group(op, view, (READ, {"page": 1, "size": 3}))
    answer = direct(reads, op, view, "read_result", dict(resultRef=devices["resultRef"], positions=[3, 1]))
    assert answer.index("X-3") < answer.index("X-1") and "X-2" not in answer
    op, view = reads.start("nanobot-telegram", "看前两项。", turn_limits={"noFetch": True})
    assert '"displayedSourcePositions":[3,1]' in view["toolSession"]["system"]
    view, (listed,) = _group(op, view, ("list_results", {}))
    entry, = listed["result"]["items"]
    assert entry["displayedSourcePositions"] == [3, 1]
    view, (page,) = _group(op, view, ("read_result", {"resultRef": entry["resultRef"]}))
    result = json.loads(page["text"])["result"]
    assert result["displayedSourcePositions"] == [3, 1]
    assert [i["model"] for i in result["items"]] == ["X-1", "X-2", "X-3"]
    _finish(op, view, "展示顺序为 X-3、X-1。")
    assert reads.calls == ["smartlight.rtu.status.list"]


def test_failed_sibling_cannot_erase_completed_pages_or_trigger_a_retry(reads, monkeypatch):
    invoked = []

    def invoke(**kw):
        key, args = kw["capability_name"], kw["arguments"]
        invoked.append((key, args.get("page")))
        if key == "yuque.document.search":
            return dict(status="failed")
        page = args["page"]
        return dict(status="succeeded", result=dict(page=page, size=1, total=2,
                    items=[dict(id=page, model=f"X-{page}")]))

    monkeypatch.setattr(reads.service, "invoke", invoke)
    op, view = reads.start("pi-web", "复核设备两页，并核对手册。")
    first = (READ, {"page": 1, "size": 1})
    view, (one,) = _group(op, view, first)
    view, (two, failed) = _group(op, view, (READ, {"page": 2, "size": 1}), (SEARCH, {"query": "X"}))
    assert failed["status"] == "unavailable" and "X-2" in str(two)
    view, (cached,) = _group(op, view, first)
    assert cached["resultRef"] == one["resultRef"]
    _finish(op, view, "已核对两页。手册查询失败。")
    reads.reply = view
    mark_rendered(reads)
    _change(reads, "yuque.content.read")
    op, view = reads.start("openclaw-telegram", "复核设备型号。", turn_limits={"noFetch": True})
    view, (listed,) = _group(op, view, ("list_results", {}))
    entries = listed["result"]["items"]
    assert [item["source"] for item in entries] == [READ, READ]
    view, pages = _group(op, view, *(("read_result", {"resultRef": item["resultRef"]}) for item in entries))
    assert [json.loads(p["text"])["result"]["items"][0]["model"] for p in pages] == ["X-1", "X-2"]
    _finish(op, view, "设备型号为 X-1 和 X-2。")
    assert sorted(invoked) == [("smartlight.rtu.status.list", 1), ("smartlight.rtu.status.list", 2),
                               ("yuque.document.search", None)]


@pytest.mark.parametrize("missing", ["yuque", "smartlight", "links"])
def test_receiving_route_never_gets_disabled_sources_or_combined_analysis(reads, monkeypatch, missing):
    import os
    from agentbridge.core import conversation_tool_catalog as catalog
    from agentbridge.core import conversation_tool_store as store

    _mixed(reads, analyze=True)
    routes = json.loads(os.environ[catalog.ROUTES])
    for rule in routes:
        if (rule["host"], rule["channel"]) == ("nanobot", "telegram"):
            rule[missing] = False
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    op, view = reads.start("nanobot-telegram", "复核可见记录。", turn_limits={"noFetch": True})
    view, (listed,) = _group(op, view, ("list_results", {}))
    expected = {"yuque": [READ], "smartlight": [SEARCH], "links": []}[missing]
    assert [e["source"] for e in listed["result"]["items"]] == expected
    if expected:
        assert MIXED not in str(view["toolSession"]["history"])
        answer = "仅核对了一份可用记录。"
        _finish(op, view, answer)
        with reads.store._connect() as db:
            restricted = dict(autonomy=True, keys={"read_result", "list_results", ANALYZE})
            assert not store.can_receive(db, view["turnId"], restricted)
    assert len(reads.calls) == 2


@pytest.mark.parametrize("fault", ["detached", "no-history", "missing-origin", "older-view"])
def test_hidden_web_answer_never_bypasses_intake_or_delivery_boundaries(reads, monkeypatch, fault):
    from agentbridge.core import conversations
    from tests.support.native_tool_scenarios import base

    _mixed(reads)
    _change(reads, "yuque.content.read")
    with store_transaction(reads.store) as db:
        if fault == "missing-origin":
            db.execute("DELETE FROM conversation_renderings WHERE turn=?", (reads.reply["turnId"],))
        view = conversations.view(db, OWNER, conversations.endpoints(db, OWNER), service=reads.service)
        signed = view["context"]
        if fault == "older-view":
            from agentbridge.core import conversation_context as context
            source = db.execute("SELECT * FROM conversation_turns WHERE id=?", (reads.reply["turnId"],)).fetchone()
            signed = context.web_view(db, conversations.cursor(db, OWNER), OWNER, source["conversation"],
                                      source["epoch"], [], before=source["ticket"])
    if fault == "detached":
        signed["detached"] = True
    monkeypatch.setattr(base, "_signed_web_view", lambda *a, **kw: signed)
    limits = {"noFetch": True}
    if fault == "no-history":
        limits["noHistory"] = True
    op, view = reads.start("openclaw-web", "复核旧结果。", turn_limits=limits)
    assert MIXED not in str(view)
    view, (listed,) = _group(op, view, ("list_results", {}))
    assert not listed["result"]["items"] and len(reads.calls) == 2


def test_explicitly_selected_earlier_message_reuses_its_version_only(reads, monkeypatch):
    from agentbridge.core import conversations
    from tests.support.native_tool_scenarios import base

    _mixed(reads)
    op, view = reads.start("pi-web", "稍后再看。")
    _finish(op, view, "好的。")
    reads.reply = view
    mark_rendered(reads)
    with reads.store._connect() as db:
        signed = conversations.view(db, OWNER, conversations.endpoints(db, OWNER), service=reads.service)["context"]
    signed["reply"] = signed["seen"][0][0]
    monkeypatch.setattr(base, "_signed_web_view", lambda *a, **kw: signed)
    op, view = reads.start("nanobot-web", "再看设备。", turn_limits={"noFetch": True})
    view, (listed,) = _group(op, view, ("list_results", {}))
    assert [item["source"] for item in listed["result"]["items"]] == [READ, SEARCH]
    assert len(reads.calls) == 2
