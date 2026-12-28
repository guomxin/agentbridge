"""N05: reject dependent or invalid groups before making the first read."""
from contextlib import closing
import sqlite3
from unittest.mock import patch

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_operations as operations
from tests.test_native_database_tools import DIRECTORY, EXECUTE, FREE, QUERY, SCHEMA, SQL, WINDOW, _Logs
from tests.test_native_read_routes import PROMPT, PROJECT, SID, client
from tests.test_native_tool_operations import record


def _request(capability, **arguments):
    return EXECUTE, dict(capability=capability, arguments=arguments)


@pytest.fixture
def database(client, monkeypatch):
    with closing(sqlite3.connect(":memory:")) as connection:
        fixture = _Logs(connection)
        monkeypatch.setattr("agentbridge.database.sources.connect",
                            lambda db, config: fixture.connect(db, dict(config, source_id=SID)))
        client.open(PROMPT["B12"])
        yield fixture


def _deny(client, *calls):
    before = client.rows("SELECT * FROM conversation_tool_steps")
    client.check()
    assert client.op("toolStep", **client.batch(*calls)).get("allowed") is False
    assert before == client.rows("SELECT * FROM conversation_tool_steps")


@pytest.mark.parametrize("other", [
    _request(FREE, sql=SQL),
    _request(FREE, sql="SELECT sum(hours) AS total FROM analysis.work_logs"),
])
def test_group_cannot_depend_on_fresh_previews_in_either_order(client, database, other):
    preview = _request(FREE, sql=SQL, dry_run=True)
    _deny(client, preview, other)
    _deny(client, other, preview)
    assert not database.previews and not database.queries


def test_one_preview_cannot_be_consumed_twice_in_one_group(client, database):
    client.call(_request(FREE, sql=SQL, dry_run=True))
    read = _request(FREE, sql=SQL)
    _deny(client, read, read)
    assert len(database.previews) == 1 and not database.queries
    result, profile = client.call(read, (catalog.PROFILE, {}))
    assert sum(row["total"] for row in result["result"]["rows"]) == 14.5
    assert "数据库" in profile["domains"] and database.queries == database.previews


@pytest.mark.parametrize("reverse", [False, True])
def test_prior_read_and_distinct_new_preview_are_independent(client, database, reverse):
    total = "SELECT sum(hours) AS total FROM analysis.work_logs"
    client.call(_request(FREE, sql=SQL, dry_run=True))
    pair = [_request(FREE, sql=SQL), _request(FREE, sql=total, dry_run=True)]
    if reverse:
        pair.reverse()
    answers = client.call(*pair)
    read, preview = reversed(answers) if reverse else answers
    assert read["result"]["rows"]
    assert preview["result"]["dry_run"]
    assert len(database.previews) == 2 and database.queries == database.previews[:1]
    result, = client.call(_request(FREE, sql=total))
    assert result["result"]["rows"] == [{"total": 14.5}]
    assert database.queries == database.previews


@pytest.mark.parametrize("invalid", [
    _request(DIRECTORY, entity="users", include_descendants=True),
    _request(DIRECTORY, entity="departments", dept_id=3),
    _request(DIRECTORY, entity="projects", parent_id=3),
    _request(DIRECTORY, entity="users", after_id="9223372036854775808"),
    _request(SCHEMA, offset=1.0),
])
def test_bad_directory_or_schema_filter_blocks_valid_first_read(client, database, invalid):
    _deny(client, _request(FREE, sql=SQL), invalid)
    assert not database.previews and not database.queries


@pytest.mark.parametrize("reverse", [False, True])
def test_explicit_person_id_is_independent_of_same_group_directory(client, database, reverse):
    people = _request(DIRECTORY, entity="users", keyword="张工")
    logs = _request(QUERY, user_id=17, **WINDOW)
    if reverse:
        selected, candidates = client.call(logs, people)
    else:
        candidates, selected = client.call(people, logs)
    assert len(candidates["result"]["rows"]) == 3
    assert {r["user_id"] for r in selected["result"]["rows"]} == {17}


def test_operations_require_previous_cursor_and_allow_visible_id(client):
    first, last = record(client), record(client)
    client.open("查看我的操作历史")
    page = (operations.LIST, {"limit": 1})
    detail = (operations.GET, {"operation_id": last})
    with patch.object(operations, "_rows", wraps=operations._rows) as read:
        _deny(client, page, (operations.LIST, {"cursor": "unavailable"}))
        read.assert_not_called()
    output, selected = client.call(page, detail)
    assert selected["result"]["operation"]["operation_id"] == last
    next_page = (operations.LIST, {"limit": 1, "cursor": output["result"]["next_cursor"]})
    older, current = client.call(next_page, detail)
    assert older["result"]["items"][0]["operation_id"] == first
    assert current["result"]["operation"]["operation_id"] == last


def test_ordinary_reads_keep_paired_results_and_reject_cross_domain_members(client):
    client.open(PROMPT["B10"])
    search = (PROJECT, {"keyword": "南区"})
    with patch.object(client.service, "invoke", return_value=dict(status="succeeded", result=dict(items=[]))) as read:
        _deny(client, search, ("yuque_document_search", {"query": "南区"}))
        _deny(client, search, ("taihua_session_status", {}))
        read.assert_not_called()
        answers = client.call(search, (PROJECT, {"keyword": "北区"}))
        assert [item["status"] for item in answers] == ["succeeded", "succeeded"]
        assert [call.kwargs["arguments"]["keyword"] for call in read.call_args_list] == ["南区", "北区"]


def test_first_group_already_limits_discovery_to_the_bound_domain(client):
    client.open(PROMPT["B10"])
    with patch.object(client.service, "invoke", return_value=dict(status="succeeded", result=dict(items=[]))):
        before, profile, _, after = client.call(
            ("discover", {"domain": "database"}), (catalog.PROFILE, {}),
            (PROJECT, {"keyword": "南区"}), ("discover", {"domain": "yuque"}),
        )
    assert before["items"] == after["items"] == []
    assert profile["domains"] == ["业务助手", "泰华"]
    same, = client.call(("discover", {"domain": "taihua"}))
    assert PROJECT in {tool["name"] for tool in same["items"]}
