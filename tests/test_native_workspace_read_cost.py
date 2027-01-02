"""Bound repeated work, while checking that the next request sees a new grant."""
import json
import os
from uuid import uuid4

import pytest

from agentbridge.core import conversation_directory as directory, conversations as conv
from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_display as display
from agentbridge.core import conversation_tool_oa as oa, conversation_oa_pages as pages
from tests.authorization_fixtures import grant_permissions
from tests.test_native_cross_endpoint import OWNER, conversation, _checked, _finish  # noqa: F401


def _configure(monkeypatch):
    rules = [dict(rule, autonomy=True, oa=True, smartlight=True, operations=True, trustedPrepare=True)
             for rule in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))


def test_open_builds_one_catalog_and_next_check_reads_current_grants(conversation, monkeypatch):
    service, start, _ = conversation
    _configure(monkeypatch)
    calls = []
    reads = []
    original = catalog.definitions
    get = service.user_grants.get

    def observe(*args, **kwargs):
        calls.append(args[1])
        return original(*args, **kwargs)

    def count(owner):
        reads.append(owner)
        return get(owner)

    monkeypatch.setattr(catalog, "definitions", observe)
    monkeypatch.setattr(service.user_grants, "get", count)
    op, reply = start("nanobot-web", "查看OA待办", capture_open=True)
    assert calls == [OWNER] and 0 < len(reads) < 20
    assert oa.lists.PENDING in {t["name"] for t in reply["toolSession"]["tools"]}
    proof = _checked(op, reply)
    assert calls == [OWNER, OWNER]
    grant_permissions(service.user_grants, OWNER, ["yuque.content.read"])
    reads.clear()
    stopped = op("toolStep", **proof, batchId=uuid4().hex, calls=[dict(
        callId=uuid4().hex, nativeId=uuid4().hex, key=oa.lists.PENDING, args={})])
    assert stopped["mode"] == "stop" and reads


def test_directory_pages_only_project_visible_titles(conversation, monkeypatch):
    service, _, _ = conversation
    titles = []
    original = directory.display_title

    def observe(db, svc, row, cache):
        titles.append(row["id"])
        return original(db, svc, row, cache)

    monkeypatch.setattr(directory, "display_title", observe)
    with service.workspace._connect() as db:
        routes = conv.endpoints(db, OWNER)
        for i in range(43):
            conv.create(db, OWNER, "会话 " + str(i), routes, list(routes), activate_private=False)

        def read(offset, query=""):
            titles.clear()
            result = directory.directory(db, OWNER, routes, dict(offset=offset, query=query), service)
            if not query:
                assert titles == [r["id"] for r in result["items"]]
            return result

        pages = [read(i) for i in (0, 20, 40)]
        assert [p["more"] for p in pages] == [True, True, False]
        assert len({r["id"] for p in pages for r in p["items"]}) == 44
        searched = [read(i, "会话 ") for i in (0, 20, 40)]
        assert len({r["id"] for p in searched for r in p["items"]}) == 43
        assert not read(100)["items"]


def test_data_display_keeps_catalog_as_input_to_next_step(conversation, monkeypatch):
    service, start, _ = conversation
    _configure(monkeypatch)
    op, reply = start("openclaw-web", "查看可用方法并说明范围", capture_open=True)
    advanced = op("toolStep", **_checked(op, reply), batchId=uuid4().hex, calls=[dict(
        callId=uuid4().hex, nativeId=uuid4().hex, key=catalog.CATALOG, args=dict(display="data"))])
    assert advanced["mode"] == "continue"
    result, = advanced["toolSession"]["groups"][-1]["results"]
    assert "items" in json.loads(result["content"])
    _finish(op, advanced, "已核对本人目录。")
    assert display.arguments(dict(key=display.DATABASE, args=dict(display="data"))) == {}
    for mode in ("data", "context"):
        assert display.arguments(dict(key=oa.lists.PENDING, args=dict(display=mode, limit=3))) == {"limit": 3}
    for mode in ("card", "unknown"):
        with pytest.raises(ValueError):
            display.arguments(dict(key=oa.lists.PENDING, args=dict(display=mode)))
    with pytest.raises(ValueError):
        display.arguments(dict(key=oa._DETAIL, args=dict(display="data")))


@pytest.mark.parametrize("key,args", [
    (oa._HISTORY, {"collection": "sent", "temporal": {"kind": "all"}}),
    (oa._NEXT, {"cursorRef": "a" * 32}),
    (oa._DETAIL, {"rowRef": "a" * 32}),
])
def test_preview_never_accepts_a_detail_capable_read_or_its_cursor(key, args):
    state = dict(limits={"previewOnly": True}, route={"autonomy": True, "oa": True},
                 private={"oa": {"a" * 32: dict(kind="cursorRef", cursor="unrestricted")}})
    with pytest.raises(PermissionError):
        oa.preflight(None, OWNER, None, {"subject": OWNER}, state, key, args)
    with pytest.raises(PermissionError):
        pages.plan(state, key, dict(args, readThrough=True))
