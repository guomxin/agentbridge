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
    for system in ("smartlight", "oa", "taihua", "yuque"):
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


@pytest.mark.parametrize("system", ["smartlight", "oa", "taihua", "yuque"])
@pytest.mark.parametrize("expired", [False, True])
def test_status_probe_reports_expiry_without_creating_login_task(reads, monkeypatch, system, expired):
    service = reads.service
    if expired:
        session = service.sessions.find(user_subject=OWNER, system_id=system)
        service.sessions.mark_expired(session["session_id"])

    def status(*, user_subject, system_id):
        assert user_subject == OWNER and system_id == system
        return {"status": "expired" if expired else "active"}

    monkeypatch.setattr(service, "session_status", status)
    monkeypatch.setattr(service, "start_login", lambda **kw: pytest.fail("unexpected login"))
    op, view = reads.start("pi-web", "查看登录状态")
    key = system + "_session_status"
    if key not in {t["name"] for t in view["toolSession"]["tools"]}:
        view, _ = _group(op, view, ("describe", {"keys": [key]}))
    view, (result,) = _group(op, view, (key, {}))
    if expired:
        assert result["status"] == "login_required" and result["nextStep"]
    else:
        assert result == {"status": "active"}
    assert not result.get("loginCardPrepared") and not result.get("cardPrepared")
    _finish(op, view, "已核对登录状态。")
    with reads.store._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_actions WHERE kind='login'").fetchone()
    assert reads.calls == []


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


def _saved(lab, *, legacy=False):
    with lab.store._connect() as db:
        if not legacy:
            data = db.execute("""SELECT * FROM conversation_result_versions JOIN conversation_result_sources
                                USING(result_id,version) WHERE turn=?""", (lab.reply["turnId"],)).fetchall()
            assert data
            return [tuple(r) for r in data]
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
        # Same-principal re-login preserves answered Q&A text while strictly invalidating
        # old operation/projection handles (old resultRef and list_results).
        assert ANSWER in reads.visible()
        op, view = reads.start("openclaw-telegram", "找之前的记录。")
        assert ANSWER in str(view["toolSession"]["history"])
        assert old not in str(view)
        view, (listed, stale) = _group(op, view, ("list_results", {}), ("read_result", dict(resultRef=old)))
        assert not listed["result"]["items"]
        assert stale["status"] == "invalid_arguments" and stale["executed"] is False
        assert len(reads.calls) == 1
        return
    elif scenario == "catalog_change":
        stamps = service.skill_catalog_stamps(OWNER)
        monkeypatch.setattr(service, "skill_catalog_stamps", lambda _: dict(stamps, catalogVersion="changed"))
        assert first("deliver", answerHash=_hash(ANSWER))["allowed"] and ANSWER in reads.visible()
        op, view = reads.start("openclaw-telegram", "找之前的记录。")
        assert old not in str(view)
        view, (index,) = _group(op, view, ("list_results", {}))
        assert index["result"]["items"][0]["historical"]
        _finish(op, view, ANSWER)
        assert len(reads.calls) == 1
        return
    elif scenario == "changed_route":
        rules = [r for r in json.loads(os.environ[catalog.ROUTES]) if r["host"] != "pi"]
        monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    elif scenario == "lost_token":
        with reads.store._connect() as db:
            token = conversations.endpoints(db, OWNER)["pi-web"]["credential"]
        McpIdentityTokenStore(service.db_path).revoke(token)
    elif scenario == "unknown_proof":
        with store_transaction(reads.store) as db:
            db.execute("DELETE FROM conversation_result_sources")
    elif scenario == "grant_gap":
        _change(reads)
        with store_transaction(reads.store) as db:
            db.execute("DELETE FROM user_business_grant_events WHERE user_subject=? AND revision=?",
                       (OWNER, grant["revision"]))
    elif scenario in {"expired", "principal", "other_subject", "tampered_calls"}:
        with store_transaction(reads.store) as db:
            if scenario == "expired":
                db.execute("UPDATE conversation_result_versions SET expires=expires-86400,created=created-86400")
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
    from tests.support.native_display import direct

    rules = [dict(r, trustedPrepare=True, watches=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    monkeypatch.setattr(reads.service, "invoke", lambda **kw: dict(status="succeeded", result=dict(
        collection="sent", coverage=dict(status="complete"),
        items=[dict(title="X-174", affair_id="a123", date="2026-10-15")])))
    op, reads.reply = reads.start("pi-web", "核对已发流程。")
    assert "X-174" in direct(reads, op, reads.reply, "oa_workflow_sent_list", {})
    saved = _saved(reads, legacy=True)
    old, = saved["proposals"]
    _change(reads, OTHER)
    op, view = reads.start("nanobot-telegram", "再看看刚才的结果")
    assert '"resultRef"' in view["toolSession"]["system"]
    assert old not in str(view) and "a123" not in str(view)
    with reads.store._connect() as db:
        state = receipts.unseal(reads.service, receipts.run(db, view["turnId"]))
    assert "proposalRows" not in state["private"] and "resume" not in state["private"]
    _finish(op, view, "已查看记录。")


@pytest.mark.parametrize("source,destination", [("pi-web", "nanobot-telegram"), ("openclaw-telegram", "pi-web")])
@pytest.mark.parametrize("suffix", ["", "不要改稿。", "不要查语雀。", "不读详情。", "不保存。"])
def test_count_only_then_recover_unquoted_field_without_fetch(reads, source, destination, suffix):
    op, view = reads.start(source, "查看照明设备列表，只答数量。" + suffix)
    view, (current,) = _group(op, view, (READ, {}))
    assert current["result"]["items"][0]["model"] == "X-174"
    answer = "共 1 项。"
    _finish(op, view, answer)
    reads.reply = view
    if source.endswith("web"):
        mark_rendered(reads)
    else:
        assert op("present", answerHash=_hash(answer), messageIds=[reads.start.next_message()],
                  complete=True, presentationVersion=2, partCount=1)["allowed"]
    with reads.store._connect() as db:
        assert receipts.run(db, view["turnId"])["sealed"] is None
    op, view = reads.start(destination, "刚才的型号？", turn_limits={"noFetch": True})
    assert "X-174" not in str(view)
    names = {t["name"] for t in view["toolSession"]["tools"]}
    assert "read_result" in names and not names & {READ, OA, SEARCH}
    view, (listed,) = _group(op, view, ("list_results", {}))
    entry, = listed["result"]["items"]
    assert entry["version"] == 1 and entry["historical"] and entry["resultRef"] != current["resultRef"]
    view, (value,) = _group(op, view, ("read_result", {"resultRef": entry["resultRef"]}))
    assert "X-174" in value["text"]
    _finish(op, view, ANSWER)
    assert reads.calls == ["smartlight.rtu.status.list"]


def test_no_history_skips_capture_without_losing_fresh_results(reads, monkeypatch):
    from agentbridge.core import conversation_context as ctx, conversation_memory as memory
    _, old = _read(reads)

    def forbidden(*a, **kw):
        pytest.fail("noHistory touched an earlier source")

    with monkeypatch.context() as scoped:
        for module, name in ((ctx.presentation, "private"), (ctx.web, "capture"), (ctx.task_focus, "capture"),
                             (memory, "intake"), (memory, "capture_project"), (memory, "projection")):
            scoped.setattr(module, name, forbidden)
        op, view = reads.start("nanobot-telegram", "查照明列表。", turn_limits=dict(noHistory=True))
        assert not view["toolSession"]["history"] and "X-174" not in str(view)
        view, (old_page,) = _group(op, view, ("read_result", dict(resultRef=old)))
        assert old_page["status"] == "invalid_arguments"
        view, (new,) = _group(op, view, (READ, {}))
        assert "X-174" in str(new["result"])
        _finish(op, view, "本次 1 项。")
        assert op("present", answerHash=_hash("本次 1 项。"), messageIds=[reads.start.next_message()],
                  complete=True, presentationVersion=2, partCount=1)["allowed"]
    op, view = reads.start("pi-web", "复核型号。", turn_limits=dict(noFetch=True))
    view, (listing,) = _group(op, view, ("list_results", {}))
    entry, = listing["result"]["items"]
    assert entry["version"] == 2
    view, (result,) = _group(op, view, ("read_result", dict(resultRef=entry["resultRef"])))
    assert "X-174" in result["text"] and len(reads.calls) == 2


@pytest.mark.parametrize("loss", ["erase", "stop", "revoke"])
def test_new_version_per_refresh_and_cascading_cleanup(reads, loss):
    op, view = reads.start("pi-web", "核对读数。")
    tid = view["turnId"]
    for args in ({}, {"refresh": True}):
        view, (item,) = _group(op, view, (READ, args))
        assert item["status"] == "succeeded"
    assert len(reads.calls) == 2
    with store_transaction(reads.store) as db:
        rows = db.execute("""SELECT result_id,version,kind,digest,result_hash,sealed FROM conversation_result_versions
            JOIN conversation_tool_calls USING(turn,call_id) WHERE turn=? ORDER BY version""", (tid,)).fetchall()
        assert len(rows) == 2 and rows[0][0] == rows[1][0]
        assert [r[1] for r in rows] == [1, 2] and all(r[2] == READ and r[3] == r[4] for r in rows)
        assert db.execute("SELECT count(*) FROM conversation_result_sources").fetchone()[0] == 2
        if loss == "erase":
            receipts.erase(db, db.execute("SELECT conversation FROM conversation_turns WHERE id=?", (tid,)).fetchone()[0])
        elif loss == "stop":
            conversations.stop_turns(db, "id=?", (tid,))
    if loss == "revoke":
        _finish(op, view, "核对结束。")
        _change(reads, NEEDED)
        _change(reads)
    with reads.store._connect() as db:
        for table in ("conversation_result_versions", "conversation_result_sources"):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchone()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_derived_projection_inherits_source_union_and_earliest_expiry(reads):
    op, view = reads.start("pi-web", "对照设备和手册。")
    view, (light, doc) = _group(op, view, (READ, {}), (SEARCH, dict(query="手册")))
    view, (joined,) = _group(op, view, ("analyze_results", dict(
        resultRef=light["resultRef"], rightRef=doc["resultRef"], leftKey="model", rightKey="title", join="left")))
    assert joined["result"]["counts"]["joinedRows"] == 1
    _finish(op, view, "仅作对照。")
    with reads.store._connect() as db:
        deps = db.execute("""SELECT source_key,expires FROM conversation_result_sources
            JOIN conversation_result_versions USING(result_id,version) WHERE kind='analyze_results'""").fetchall()
        assert {r[0] for r in deps} == {"smartlight", "yuque"}
        earliest = db.execute("SELECT min(expires) FROM conversation_result_versions WHERE kind!='analyze_results'").fetchone()[0]
        assert all(r[1] == earliest for r in deps)
    _change(reads, NEEDED)
    with reads.store._connect() as db:
        assert [r[0] for r in db.execute("SELECT kind FROM conversation_result_versions")] == [SEARCH]


def test_main_database_foreign_keys_on_new_reused_and_borrowed_writers(reads, monkeypatch):
    import sqlite3
    from agentbridge.core import sqlite_pool
    monkeypatch.setenv("AGENTBRIDGE_SQLITE_POOL", "1")
    path = reads.store.db_path
    sqlite_pool.close_pooled_connections(path)
    with reads.store._connect() as fresh:
        assert fresh.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with sqlite_pool.sqlite_connection(path, foreign_keys=False) as idle:
        assert fresh is idle and idle.execute("PRAGMA foreign_keys").fetchone()[0] == 0
    with store_transaction(reads.store) as owned, store_transaction(reads.store, owned) as borrowed:
        assert fresh is borrowed and borrowed.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError):
            borrowed.execute("INSERT INTO conversation_result_sources VALUES('missing',1,'x','y',1,'u','v')")
    with sqlite_pool.sqlite_connection(path, foreign_keys=False) as legacy:
        legacy.execute("BEGIN")
        with pytest.raises(ValueError, match="foreign keys"), store_transaction(reads.store, legacy):
            pytest.fail("inactive enforcement")


def test_cached_call_proves_the_same_output_after_unrelated_revision(reads):
    op, view = reads.start("pi-web", "复核同一设备。")
    for _ in range(2):
        view, (item,) = _group(op, view, (READ, {}))
        assert "X-174" in str(item)
    _finish(op, view, ANSWER)
    reads.reply = view
    mark_rendered(reads)
    _change(reads, OTHER)
    op, view = reads.start("nanobot-telegram", "复核型号。", turn_limits=dict(noFetch=True))
    view, (listing,) = _group(op, view, ("list_results", {}))
    item, = listing["result"]["items"]
    assert item["source"] == READ and item["historical"] and len(reads.calls) == 1


def test_local_analysis_reusable_without_a_new_session_pin(reads):
    _read(reads)
    op, view = reads.start("pi-web", "整理型号。", turn_limits=dict(noFetch=True))
    ref, = re.findall(r'"resultRef":"([a-f0-9]+)"', view["toolSession"]["system"])
    view, (out,) = _group(op, view, ("analyze_results", dict(resultRef=ref, fields=["model"])))
    assert "X-174" in str(out["result"])
    _finish(op, view, "已整理。")
    reads.reply = view
    mark_rendered(reads)
    op, view = reads.start("nanobot-telegram", "复核整理结果。", turn_limits=dict(noFetch=True))
    view, (listing,) = _group(op, view, ("list_results", {}))
    item, = listing["result"]["items"]
    assert item["source"] == "analyze_results"
    view, (result,) = _group(op, view, ("read_result", dict(resultRef=item["resultRef"])))
    assert "X-174" in result["text"] and len(reads.calls) == 1


@pytest.mark.parametrize("switch", [False, True])
def test_history_free_fresh_results_belong_to_the_unchanged_project(reads, switch):
    from tests.test_native_context_decisions import _project, _setting
    with reads.store._connect() as db:
        reads.cid = conversations.cursor(db, OWNER)["active"]
    _project(reads)
    op, view = reads.start("pi-web", "查设备。", turn_limits=dict(noHistory=True))
    assert "自然周" not in str(view)
    view, (item,) = _group(op, view, (READ, {}))
    _finish(op, view, "设备 1 台。")
    reads.reply = view
    mark_rendered(reads)
    if switch:
        _setting(reads, "createProject", label="新项目")
    op, view = reads.start("nanobot-telegram", "复核型号。", turn_limits=dict(noFetch=True))
    view, (listing,) = _group(op, view, ("list_results", {}))
    assert bool(listing["result"]["items"]) is not switch
    assert len(reads.calls) == 1

def test_unrelated_skill_edit_does_not_stop_live_native_read(reads, monkeypatch):
    op, view = reads.start("pi-web", "读取本人可见状态")
    stamps = reads.service.skill_catalog_stamps(OWNER)
    monkeypatch.setattr(reads.service, "skill_catalog_stamps", lambda _: dict(stamps, catalogVersion="new"))
    view, (result,) = _group(op, view, (READ, {}))
    assert "X-174" in str(result)
    _finish(op, view, ANSWER)
    assert ANSWER in reads.visible()


@pytest.mark.parametrize("sweep", [False, True])
def test_history_text_outlives_snapshots_but_not_revoke_and_regrant(reads, monkeypatch, sweep):
    import time
    _change(reads, OTHER)
    _read(reads)
    op, view = reads.start("pi-web", "总结刚才的结论")
    _finish(op, view, "合成总结 X-175")
    _change(reads)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 901)
    if sweep:
        with store_transaction(reads.store) as db:
            db.execute("DELETE FROM conversation_result_versions WHERE expires<=?", (time.time(),))
            db.execute("DELETE FROM conversation_tool_resume WHERE expires<=?", (time.time(),))
            assert not db.execute("SELECT 1 FROM conversation_result_sources").fetchone()
    assert ANSWER in reads.visible() and "合成总结 X-175" in reads.visible()
    op, view = reads.start("pi-web", "列出已有结果")
    view, (listed,) = _group(op, view, ("list_results", {}))
    assert not listed["result"]["items"]
    _finish(op, view, "暂无可复查的结果。")
    _change(reads, NEEDED)
    assert ANSWER not in reads.visible() and "合成总结 X-175" not in reads.visible()
    _change(reads)
    assert ANSWER not in reads.visible() and "合成总结 X-175" not in reads.visible()


def test_directory_and_local_page_history_survive_grant_change(reads, monkeypatch):
    import time
    _change(reads, OTHER)
    op, view = reads.start("pi-web", "列出功能")
    view, _ = _group(op, view, ("discover", {"domain": "smartlight"}))
    view, _ = _group(op, view, ("describe", {"keys": [READ]}))
    _finish(op, view, "可以查设备状态。")
    reads.reply = view
    mark_rendered(reads)
    _read(reads)
    op, view = reads.start("pi-web", "按提供的结果核对")
    view, (items,) = _group(op, view, ("list_results", {}))
    ref = items["result"]["items"][0]["resultRef"]
    view, (body,) = _group(op, view, ("read_result", {"resultRef": ref}))
    assert "X-174" in body["text"]
    _finish(op, view, "核对无误 X-174")
    reads.reply = view
    mark_rendered(reads)
    _change(reads)
    now = time.time()
    for seconds in (0, 899, 901):
        monkeypatch.setattr(time, "time", lambda: now + seconds)
        visible = reads.visible()
        assert all(x in visible for x in ["可以查设备状态。", ANSWER, "核对无误 X-174"])
    _change(reads, NEEDED)
    assert ANSWER not in reads.visible() and "核对无误 X-174" not in reads.visible()


def _answered(lab, op, view, answer=ANSWER):
    _finish(op, view, answer)
    lab.reply = view
    mark_rendered(lab)


@pytest.mark.parametrize("host", ["openclaw", "nanobot", "pi"])
def test_session_read_and_summary_after_sweep_keep_only_continuous_authority(reads, monkeypatch, host):
    import time
    _change(reads, OTHER)
    monkeypatch.setattr(reads.service, "session_status", lambda **kw: dict(status="active"))
    op, view = reads.start(host + "-web", "核对办公系统的待办清单")
    view, (status,) = _group(op, view, ("oa_session_status", {}))
    assert status == {"status": "active"}
    view, (items,) = _group(op, view, (OA, {}))
    assert "X-174" in str(items) and items["resultRef"]
    _answered(reads, op, view)
    op, view = reads.start("pi-web", "总结上一轮的内容。")
    _answered(reads, op, view, "合成总结 X-175")
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 901)
    with store_transaction(reads.store) as db:
        db.execute("DELETE FROM conversation_result_versions WHERE expires<=?", (time.time(),))
        db.execute("DELETE FROM conversation_tool_resume WHERE expires<=?", (time.time(),))
        assert not db.execute("SELECT 1 FROM conversation_result_sources").fetchone()
    _change(reads)
    assert len(reads.visible()) == 4
    sid = reads.service.sessions.find(user_subject=OWNER, system_id="oa")["session_id"]
    reads.service.sessions.mark_expired(sid)
    reads.service.sessions.activate(sid, observed_principal_ref=OWNER)
    assert len(reads.visible()) == 4
    op, view = reads.start("openclaw-web", "复查之前的依据")
    assert ANSWER in str(view["toolSession"]["history"])
    view, (listed,) = _group(op, view, ("list_results", {}))
    assert not listed["result"]["items"]
    _finish(op, view, "没有可复查的快照。")
    for missing in (["oa.workflow.read"], []):
        _change(reads, *missing)
        assert ANSWER not in reads.visible() and "合成总结 X-175" not in reads.visible()


@pytest.mark.parametrize("domain", ["oa", "taihua", "smartlight", "yuque"])
def test_status_requires_continuous_system_access_not_every_original_grant(reads, monkeypatch, domain):
    monkeypatch.setattr(reads.service, "session_status", lambda **kw: dict(status="active"))
    _change(reads, OTHER)
    op, view = reads.start("pi-web", "检查系统的登录情况")
    view, (result,) = _group(op, view, (domain + "_session_status", {}))
    assert result == {"status": "active"}
    _answered(reads, op, view)
    _change(reads)
    assert ANSWER in reads.visible()
    if domain == "oa":
        _change(reads, "oa.workflow.read")
        assert ANSWER in reads.visible()
    _change(reads, *(p for p in PERMISSIONS if p.startswith(domain + ".")))
    assert ANSWER not in reads.visible()
    _change(reads)
    assert ANSWER not in reads.visible()


@pytest.mark.parametrize("primary", ["operations", "plans"])
def test_mixed_catalog_receivers_check_original_credential_scopes(reads, monkeypatch, primary):
    from tests.test_batch_m1_m2_m3_recovery import _enable_all_routes
    from agentbridge.core import conversation_tool_operations as operations, conversation_tool_plans as plans
    _enable_all_routes(monkeypatch)
    _change(reads, OTHER)
    op, view = reads.start("openclaw-web", "查看可用的查询动作和我的操作记录")
    keys = (operations.LIST, plans.CATALOG)
    if primary == "plans":
        keys = keys[::-1]
    view, _ = _group(op, view, ("describe", {"keys": list(keys)}))
    for key in keys:
        view, (page,) = _group(op, view, (key, {}))
        if "text" in page:
            page = json.loads(page["text"])
        assert page["status"] == "succeeded"
    _answered(reads, op, view)
    sid = reads.service.sessions.find(user_subject=OWNER, system_id="oa")["session_id"]
    reads.service.sessions.mark_expired(sid)
    reads.service.sessions.activate(sid, observed_principal_ref=OWNER)
    assert ANSWER in reads.visible()
    _change(reads)
    assert ANSWER in reads.visible()
    op, nxt = reads.start("pi-web", "总结刚才查到的记录")
    assert ANSWER in str(nxt["toolSession"]["history"])
    _finish(op, nxt, "已核对。")
    with reads.store._connect() as db:
        endpoint = conversations.endpoints(db, OWNER)["pi-web"]
        audience = catalog.audience(reads.service, endpoint["credential"], view["toolSession"]["tools"],
                                    dict(subject=OWNER, host="pi", autonomy=True))
        assert receipts.can_receive(db, view["turnId"], audience)
        subject, scopes = audience["operationAudience"]
        narrower = dict(audience, operationAudience=(subject, scopes[:-1]))
        assert not receipts.can_receive(db, view["turnId"], narrower)
