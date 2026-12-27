import json

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_operations as operations
from tests.support.native_tool_scenarios import OWNER, grant_permissions, workspace
from tests.test_native_tool_protocol import Host


@pytest.fixture
def client(tmp_path, monkeypatch):
    with workspace(tmp_path) as lab:
        client = Host(lab, monkeypatch)
        monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, operations=True)]))
        yield client


def record(client, user=OWNER, unknown=False):
    store = client.service.operations
    row, _ = store.create(user_subject=user, capability_name="yuque.document.read",
                          capability_version="1", input_summary={"query": "private-marker"})
    oid = row["operation_id"]
    if unknown:
        store.mark_unknown(oid, code="ERROR", message="private-marker")
    else:
        store.mark_succeeded(oid, {"payload": "private-marker"})
    return oid


def test_status_pagination_and_revocation(client):
    first, foreign, last = record(client), record(client, "other"), record(client, unknown=True)
    client.open("请列出我的操作历史")
    args = {"limit": 1, "system": "yuque", "start_date": "2025-01-01"}
    page, = client.call((operations.LIST, args))
    assert page["result"]["items"][0]["operation_id"] == last
    cursor = page["result"]["next_cursor"]
    page, = client.call((operations.LIST, dict(args, cursor=cursor)))
    assert page["result"]["items"][0]["operation_id"] == first
    assert not page["result"]["next_cursor"]
    good, denied = client.call((operations.GET, dict(operation_id=last)), (operations.GET, dict(operation_id=foreign)))
    assert good["result"]["operation"]["status"] == "unknown"
    assert denied == {"status": "not_found"}
    assert "private-marker" not in json.dumps(client.reply)
    client.finish("操作状态未知，不能重试。")
    assert "操作状态未知，不能重试。" in client.view()
    grant_permissions(client.service.user_grants, OWNER, [])
    assert "操作状态未知，不能重试。" not in client.view()


def test_operations_check_owner_and_domain(client):
    foreign, mine = record(client, "other"), record(client)
    client.open(f"查操作状态 {foreign} 和 {mine}")
    invalid, valid = client.call(*[(operations.GET, dict(operation_id=oid)) for oid in (foreign, mine)])
    assert invalid == {"status": "not_found"}
    assert valid["result"]["operation"]["operation_id"] == mine
    out, = client.call((operations.LIST, {"system": "oa"}))
    assert not out["result"]["items"]


@pytest.mark.parametrize("args", [dict(limit=True), dict(limit=101), dict(system="all"), dict(user="other"),
                                  dict(start_date="2026-12-30", end_date_exclusive="2026-12-30")])
def test_bad_scope(args):
    with pytest.raises(ValueError):
        operations.validate(operations.LIST, args)
