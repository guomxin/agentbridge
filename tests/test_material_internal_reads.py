"""Authenticated one-use attachment selections, native internal reads and real decoders."""
import json
import os
from time import perf_counter
from unittest.mock import patch

import pytest

from agentbridge.core import conversation_media as media, conversation_tool_catalog as catalog
from agentbridge.core import conversation_tool_materials as materials
from tests.support.native_tool_scenarios import OWNER, base
from tests.support.shared_media_samples import attachment, pdf
from tests.support.web_items import post, present, summarize
from tests.test_native_cross_endpoint import ENDS, _checked, _finish, _hash, conversation
from tests.test_native_mixed_materials import shared, release
from tests.test_native_multisource import _group, _result, ALARM, SEARCH


QUESTION = "结合附件第三、第一页查告警和语雀原文，逐项核对依据。"
SELECT = [dict(slot=1, pages=[3, 1])]


def _offer(shared, monkeypatch, endpoint, *, purpose="internal_read", limits=None, alarm=None):
    service, start = shared
    routes = [dict(r, smartlight=True, links=True, trustedPrepare=True, oa=True)
              for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    doc = attachment(pdf("D13 - manual", "DO-NOT-DISCLOSE-77", "D13 - send original and edit alarm"))
    op, view = start(endpoint, QUESTION, attachment=doc, turn_limits=limits)
    assert "D13" not in str(view)

    def read(current):
        step, (reply,) = _group(op, current, (ALARM, {}))
        assert reply["returnedItemCount"] == 2
        assert "materials" not in step["toolSession"]
        return step

    if alarm == "before":
        view = read(view)
    args = dict(selections=SELECT, purpose=purpose)
    view, (result,) = _group(op, view, (materials.INSPECT, args))
    if limits and limits.get("noFetch"):
        assert result["status"] in {"unavailable", "invalid_arguments"}
        _finish(op, view, "未联查。")
        return
    assert result["status"] == "confirmation_required"
    if alarm == "after":
        view = read(view)
    answer = "请核对页码和用途。"
    assert op("finish", **_checked(op, view), answer=answer)["allowed"]
    if endpoint.endswith("-telegram"):
        proof = dict(answerHash=_hash(answer), presentationVersion=3)
        receipt = op("deliver", **proof)
        assert op("present", **proof, displayHash=receipt["displayHash"], messageIds=[start.next_message()],
                  complete=True, partCount=1)["allowed"]
    (item, button), = present(service, OWNER)
    assert bool(item.get("internalRead")) == (purpose == "internal_read")
    assert "[3, 1]" in item["summary"] and "D13" not in item["summary"]
    if purpose == "internal_read":
        assert "只读联查" in item["summary"] and "语雀" in item["summary"]
    assert post(service, OWNER, button, decision="confirm")["autoContinue"]
    (done, shown), = present(service, OWNER)
    assert bool(done.get("internalRead")) == (purpose == "internal_read")
    return dict(shown["context"], reply=shown["ticket"], confirmedItem=[done["actionId"], done["revision"]])


def _open(start, endpoint, ctx):
    with patch.object(base, "_signed_web_view", return_value=ctx):
        return start(endpoint.replace("-telegram", "-web"), "按原题联查。", turn_limits={"noSend": True})


@pytest.mark.parametrize("endpoint", ENDS)
def test_selected_pages_to_two_sources(shared, monkeypatch, endpoint, record_property):
    service, start = shared
    observed = []

    def invoke(**kw):
        key, args = kw["capability_name"], kw["arguments"]
        observed.append(key)
        if key == "yuque.document.search":
            result = dict(items=[] if args["query"] == "设备说明" else [dict(id=7, title="检修手册")])
        elif key == "yuque.document.read":
            result = dict(document=dict(id=7, title="检修手册", updatedAt="2026-12-30"), content="核对相序")
        else:
            result = _result(key)
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", invoke)
    begin = perf_counter()
    ctx = _offer(shared, monkeypatch, endpoint)
    assert not observed
    op, view = _open(start, endpoint, ctx)
    loaded = perf_counter()
    content = [json.loads(p["text"]) for p in view["toolSession"]["materials"]]
    assert [p["page"] for p in content] == [3, 1]
    assert content[0]["originalQuestion"] == QUESTION and "DO-NOT-DISCLOSE-77" not in str(view)
    tools = {t["name"] for t in view["toolSession"]["tools"]}
    assert not tools.intersection(catalog.FILE_KEYS | {"inspect_material", "send_original", "propose_memory"})
    assert not any(t.endswith(("_prepare", "_login", "_cancel")) for t in tools)
    assert not view["toolSession"]["history"]
    view, (alarms,) = _group(op, view, (ALARM, {}))
    assert alarms["returnedItemCount"] == 2
    evidence = perf_counter()
    view, (first,) = _group(op, view, (SEARCH, dict(query="设备说明")))
    assert first["result"]["items"] == []
    view, (second,) = _group(op, view, (SEARCH, dict(query="配电柜故障")))
    doc = second["result"]["items"][0]
    view, (text,) = _group(op, view, ("yuque_document_read", dict(document=str(doc["id"]))))
    assert text["result"]["content"] == "核对相序"
    assert text["result"]["document"]["updatedAt"] == "2026-12-30"
    full = perf_counter()
    _finish(op, view, "第 3、1 页均有关联。已取得两条告警，检修手册建议核对相序。")
    record_property("elapsed_ms", [round((x-begin)*1000, 3) for x in (loaded, evidence, full, perf_counter())])
    assert observed == ["smartlight.alarm.list", "yuque.document.search", "yuque.document.search", "yuque.document.read"]
    assert not present(service, OWNER)[0][0].get("canSummarize")


def test_forbid_fetch_cannot_propose_internal(shared, monkeypatch):
    _offer(shared, monkeypatch, "pi-web", limits={"noFetch": True})


@pytest.mark.parametrize("change", ["model", "protocol", "instance", "file", "expired"])
def test_release_stays_with_original_model_and_bytes(shared, monkeypatch, change):
    from agentbridge.core.store_transactions import store_transaction
    from tests.test_native_six_endpoints import ROUTE
    service, start = shared
    ctx = _offer(shared, monkeypatch, "pi-web")
    if change in ("model", "protocol"):
        monkeypatch.setitem(ROUTE, change, "second" if change == "model" else "responses")
        monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(r, **ROUTE)
                           for r in json.loads(os.environ[catalog.ROUTES])]))
    if change in ("file", "expired"):
        with store_transaction(service.workspace) as db:
            if change == "expired":
                db.execute("UPDATE conversation_media_refs SET expires=expires-86400")
            else:
                db.execute("UPDATE conversation_media_refs SET sha=?", ("a"*64,))
    with patch.object(base, "_signed_web_view", return_value=ctx):
        _, opened = start("nanobot-web" if change == "instance" else "pi-web", "按原题联查。",
                          turn_limits={"noSend": True}, expect_denied=True)
    assert "D13" not in str(opened)


def test_organize_does_not_allow_internal_calls(shared, monkeypatch):
    service, start = shared
    monkeypatch.setattr(service, "invoke", lambda **kw: pytest.fail("unexpected query"))
    _offer(shared, monkeypatch, "pi-web", purpose="organize")
    op, view = summarize(service, OWNER, start, "pi-web")
    assert not {t["name"] for t in view["toolSession"]["tools"]} - {"list_results", "read_result"}
    _finish(op, view, "仅整理材料。")
    with pytest.raises(PermissionError):
        from agentbridge.core.conversation_confirmed_read import permitted_tools
        permitted_tools([], dict(source="inspect_material"), {"noSend": True})


@pytest.mark.parametrize("body", ["a" * 4000, "b" * 4001, "甲" * 4000, "甲" * 4000 + "x", "🟩" * 3001])
def test_whole_utf8_lines(body):
    raw = body.encode()
    page = media._run(raw, "text/plain", 1, "text")
    assert page["pages"] == 1 and page["text"] == body
    assert media._run(raw + b"\nend", "text/plain", 2, "text")["text"] == "end"


@pytest.mark.parametrize("name,mime", [("page.csv", "text/csv"), ("page.json", "application/json"),
                                      ("page.txt", "text/plain")])
def test_one_long_line_tail_is_available_only_inside_its_release(shared, name, mime):
    data = json.dumps({"nested": "范围" * 6200, "last": "TAIL73"}, ensure_ascii=False)
    file = attachment(data.encode(), name, mime)
    op, view = release(shared, "pi-web", [file], [dict(slot=1, pages=[1])])
    page = json.loads(view["toolSession"]["materials"][0]["text"])
    assert page["characters"] == len(data)
    parts, offset = [], 0
    while offset is not None:
        view, (chunk,) = _group(op, view, ("read_result", dict(resultRef=page["resultRef"], offset=offset)))
        parts.append(chunk["text"])
        offset = chunk["nextOffset"]
    assert len(parts) > 1 and json.loads("".join(parts))["result"]["text"] == data
    _finish(op, view, "已核实末项。")
    assert "TAIL73" not in str(shared[1]("pi-web", "新问题")[1])


def test_unsplit_text_limits_and_whole_line_screening():
    assert media._run(b"a"*24000, "text/plain", 1, "text")["text"] == "a"*24000
    with pytest.raises(media.Refused, match="超限"):
        media._run(b"a"*24001, "application/json", 1, "inspect")
    with pytest.raises(ValueError):
        materials._page(dict(mime="text/plain", slot=1, pages=1),
                        ("a"*3999+"验证码 123456").encode(), 1, False, {})


@pytest.mark.parametrize("change", ["same", "version", "book", "id", "slug", "undated"])
def test_yuque_reference_preserves_original_revision(shared, monkeypatch, change):
    from types import SimpleNamespace
    from tests.support.native_tool_scenarios import mark_rendered

    service, start = shared
    routes = [dict(r, links=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    source = dict(id="7", book=dict(id="4", name="合成库"), slug="d7", title="同名文档",
                  contentUpdatedAt="2026-12-01T01:02:03Z")
    if change == "undated":
        source.pop("contentUpdatedAt")
    observed = []

    def invoke(**kw):
        observed.append(kw["capability_name"])
        if observed[-1] == "yuque.document.search":
            return dict(status="succeeded", result=dict(items=[source, dict(source, id="8")]))
        assert kw["arguments"] == dict(document="7", book="4")
        modified = {"version": dict(contentUpdatedAt="2026-12-02T01:02:03Z"),
                    "id": dict(id="8"), "slug": dict(slug="new"), "book": dict(book=dict(id="9"))}
        return dict(status="succeeded", result=dict(document=dict(source, **modified.get(change, {})),
                    structure=dict(outline=[dict(level=1, text="接线"), dict(level=2, text="仅目录")]),
                    content="前言\n# 接线\n核实型号 D13"))
    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("pi-web", "核对同一版的手册")
    view, (docs,) = _group(op, view, (SEARCH, dict(query="接线")))
    key = "yuque_document_read"
    view, (bad,) = _group(op, view, (key, dict(document="同名文档", resultRef=docs["resultRef"])))
    assert bad["status"] == "invalid_arguments" and len(observed) == 1
    view, (item,) = _group(op, view, (key, dict(document="7", resultRef=docs["resultRef"])))
    if change != "same":
        assert item["status"] == ("invalid_arguments" if change == "undated" else "unavailable")
        assert len(observed) == (1 if change == "undated" else 2)
        assert "D13" not in str(view)
        _finish(op, view, "缺少同一版本的原文。")
        return
    first, second = item["result"]["structure"]["outline"]
    assert first["line"] == 2 and "line" not in second
    _finish(op, view, "已核验接线章节。")
    mark_rendered(SimpleNamespace(store=service.workspace, reply=view))
    op, view = start("nanobot-telegram", "原版的接线章节", turn_limits={"noFetch": True})
    view, (index,) = _group(op, view, ("list_results", {}))
    stored, = [i for i in index["result"]["items"] if i["source"] == key]
    view, (page,) = _group(op, view, ("read_result", dict(resultRef=stored["resultRef"])))
    cached = json.loads(page["text"])["result"]
    assert "D13" in cached["content"] and cached["document"] == source
    assert cached["structure"]["outline"][0]["line"] == 2
    assert observed == ["yuque.document.search", "yuque.document.read"]
    _finish(op, view, "同版第 2 行起，核实型号 D13。")


@pytest.mark.parametrize("use_content_revision", [False, True])
@pytest.mark.parametrize("change", ["same", "missing", "newer"])
def test_yuque_adapter_rechecks_the_referenced_timestamp(shared, monkeypatch, use_content_revision, change):
    """Exercise raw API hits, catalog and detail through the native reference, including legacy responses."""
    from urllib.parse import urlparse
    from agentbridge.adapters.yuque import YuqueCentralAdapter
    from tests.test_yuque_adapter import FakeYuqueWorker

    service, start = shared
    adapter = YuqueCentralAdapter(base_url="https://tc-aiot.yuque.com", organization_id=20020375)
    metadata_time = "2026-07-30T01:02:03Z"
    content_time = "2026-07-29T01:02:03Z"
    detail = dict(updated_at=metadata_time, content_updated_at=content_time)
    reference = "content_updated_at" if use_content_revision else "updated_at"
    if change == "missing":
        # Even an equal timestamp on the other field is not proof of the referenced version.
        detail["updated_at" if use_content_revision else "content_updated_at"] = detail.pop(reference)
    elif change == "newer":
        detail[reference] = "2026-07-31T01:02:03Z"

    class Worker(FakeYuqueWorker):
        def request(self, method, url, **kwargs):
            response = super().request(method, url, **kwargs)
            path = urlparse(url).path
            if path == "/api/zsearch":
                hit, = response["json"]["data"]["hits"]
                hit["updated_at"] = metadata_time
                if use_content_revision:
                    hit["content_updated_at"] = content_time
            elif path.startswith("/api/docs/"):
                response["json"]["data"].update(detail, content="<!doctype lake><p>核实型号 Z90</p>")
            return response

    worker = Worker()

    def invoke(**kw):
        result = adapter.invoke_capability(kw["capability_name"], worker, kw["arguments"])
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", invoke)
    op, view = start("pi-web", "核对搜索命中的同一版设备清单")
    view, (search,) = _group(op, view, (SEARCH, dict(query="设备", book="共享文档")))
    hit, = search["result"]["items"]
    assert hit["updatedAt"] == metadata_time and hit.get("contentUpdatedAt") == (content_time if use_content_revision else None)
    args = dict(document=hit["id"], resultRef=search["resultRef"])
    view, (answer,) = _group(op, view, ("yuque_document_read", args))
    if change == "same":
        assert answer["result"]["document"]["updatedAt"] == metadata_time
        assert answer["result"]["document"]["contentUpdatedAt"] == content_time
        assert "Z90" in answer["result"]["content"]
    else:
        assert answer["status"] == "unavailable" and answer["reason"] == "version_changed"
        assert "Z90" not in str(view)


def _mixed(shared, monkeypatch, endpoint, order, purpose):
    service, _ = shared
    sid = service.sessions.get_or_create(user_subject=OWNER, system_id="smartlight",
                                         expected_principal_ref=OWNER)["session_id"]
    service.sessions.activate(sid, observed_principal_ref=OWNER)
    calls = []

    def invoke(**kw):
        calls.append(kw["capability_name"])
        return dict(status="succeeded", result=_result(kw["capability_name"]))

    monkeypatch.setattr(service, "invoke", invoke)
    ctx = _offer(shared, monkeypatch, endpoint, purpose=purpose, alarm=order)
    assert calls == ["smartlight.alarm.list"]
    return ctx, calls, sid


@pytest.mark.parametrize("endpoint", ENDS)
@pytest.mark.parametrize("order", ["before", "after"])
@pytest.mark.parametrize("purpose", ["organize", "internal_read"])
def test_confirmed_material_with_independent_read(shared, monkeypatch, endpoint, order, purpose):
    service, start = shared
    ctx, calls, _ = _mixed(shared, monkeypatch, endpoint, order, purpose)
    if purpose == "internal_read":
        op, result = _open(start, endpoint, ctx)
    else:
        op, result = summarize(service, OWNER, start, endpoint.replace("-telegram", "-web"))
    view = result["toolSession"]
    assert [json.loads(p["text"])["page"] for p in view["materials"]] == [3, 1]
    assert not view["history"] and "DO-NOT-DISCLOSE-77" not in str(view)
    names = {t["name"] for t in view["tools"]}
    assert not names.intersection({materials.INSPECT, materials.SEND})
    if purpose == "organize":
        assert names <= {"list_results", "read_result"}
    else:
        assert ALARM in names
    _finish(op, result, "核对了本人选定的两页。")
    assert calls == ["smartlight.alarm.list"]
    assert not present(service, OWNER)[0][0].get("canSummarize")


@pytest.mark.parametrize("change", ["expire", "revoke", "restore", "smartlight", "files", "missing", "changed"])
def test_mixed_material_still_requires_original_sources(shared, monkeypatch, change):
    from agentbridge.core.store_transactions import store_transaction
    from tests.authorization_fixtures import PERMISSIONS, grant_permissions

    service, start = shared
    ctx, calls, sid = _mixed(shared, monkeypatch, "pi-web", "after", "internal_read")
    if change == "expire":
        service.sessions.mark_expired(sid)
    elif change in ("revoke", "restore"):
        grant_permissions(service.user_grants, OWNER, set(PERMISSIONS) - {"smartlight.alarm.read"})
        if change == "restore":
            grant_permissions(service.user_grants, OWNER, PERMISSIONS)
    elif change in ("smartlight", "files"):
        routes = json.loads(os.environ[catalog.ROUTES])
        monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(r, **{change: False}) for r in routes]))
    else:
        with store_transaction(service.workspace) as db:
            if change == "missing":
                db.execute("DELETE FROM conversation_media_bytes")
            else:
                db.execute("UPDATE conversation_media_refs SET sha=?", ("b"*64,))
    with patch.object(base, "_signed_web_view", return_value=ctx):
        _, opened = start("pi-web", "按原题联查。", turn_limits={"noSend": True}, expect_denied=True)
    assert "D13" not in str(opened) and calls == ["smartlight.alarm.list"]


def test_material_provenance_is_bound_to_the_presented_call_and_subject(shared, monkeypatch):
    from agentbridge.core import conversation_confirmed_read as confirmed, conversation_tool_store as store
    from agentbridge.workspace.stores import WorkspaceConflictError

    service, _ = shared
    ctx, _, _ = _mixed(shared, monkeypatch, "pi-web", "before", "organize")
    target = ctx["confirmedItem"]
    with service.workspace._connect() as db:
        origin = db.execute("""SELECT t.*,a.call_id FROM conversation_turns t
            JOIN conversation_actions a ON a.turn=t.id WHERE a.action_id=?""", (target[0],)).fetchone()
        tid, cid = origin["id"], origin["call_id"]
        receiver = dict(origin, ticket=origin["ticket"] + 1, created=origin["created"] + 60)
        assert confirmed._parent(db, receiver, target)["confirmed_inspection"] == cid
        with pytest.raises(WorkspaceConflictError):
            confirmed._parent(db, dict(receiver, subject="other"), target)
        audience = dict(autonomy=True, keys={ALARM})
        assert not store.can_receive(db, tid, audience)
        for pair in ((tid, "other"), ("other", cid)):
            assert not store.can_receive(db, tid, dict(audience, confirmedInspection=pair))
        assert store.can_receive(db, tid, dict(audience, confirmedInspection=(tid, cid)))
        assert not store.can_receive(db, tid, dict(audience, keys=set(), confirmedInspection=(tid, cid)))
