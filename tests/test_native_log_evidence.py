"""Q05. Exercise central skill binding, read receipts and route selection on isolated logs."""

from contextlib import closing
import json
import sqlite3

import pytest

from agentbridge.core import conversation_decisions as decisions
from agentbridge.core import conversation_skills as skills
from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.database.independent import IndependentDatabase
from tests.support.native_tool_scenarios import OWNER, QUESTIONS, workspace
from tests.test_native_database_tools import SID, DIRECTORY, CONTENT, QUERY, COMMENT, _Logs
from tests.test_native_tool_protocol import Host

B17 = dict(QUESTIONS)["B17"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    real_execute = IndependentDatabase._execute
    with workspace(tmp_path) as lab, closing(sqlite3.connect(":memory:")) as conn:
        client = Host(lab, monkeypatch)
        monkeypatch.setenv(catalog.ROUTES, json.dumps([{**client.rule, "database": True}]))
        # Replace the historical query-only skill fixture with the full
        # independent read runtime, isolating only PostgreSQL transport.
        sql = _Logs(conn)
        client.sql = sql
        client.reads = []

        def read(db, subject, capability, arguments, grant, sid, **options):
            assert subject == OWNER and sid == SID
            client.reads.append((capability, arguments))
            return real_execute(db, subject, capability, arguments, grant, sid, **options)

        db = IndependentDatabase(client.service.home)
        client.grant = lambda *caps: db.grants.set(OWNER, list(caps), source_id=SID)
        client.grant(DIRECTORY, CONTENT)
        with monkeypatch.context() as local:
            local.setattr(IndependentDatabase, "_execute", read)
            local.setattr("agentbridge.database.sources.connect", sql.connect)
            yield client


def _check(client, opened):
    reply = client.op("check", turnId=opened["turnId"], snapshotId=opened["snapshotId"],
                      attempt=1, loadedHash=decisions.digest(opened["skillSystem"]))
    assert "allowed" in reply or reply.get("mode") == "stop"
    return reply.get("allowed", False)


def _finish(client, opened, answer):
    assert client.op("finish", turnId=opened["turnId"], snapshotId=opened["snapshotId"], answer=answer)["allowed"]


@pytest.mark.parametrize("grants,expected", [
    ([DIRECTORY, CONTENT], CONTENT),
    ([DIRECTORY, QUERY], QUERY),
    ([DIRECTORY, QUERY, CONTENT], QUERY),
])
def test_b17_automatic_review_pins_actual_body_path(client, grants, expected):
    client.grant(*grants)
    opened = client.open(B17)
    assert "toolSession" not in opened
    assert "完成联调" in opened["skillSystem"] and "需跟进" not in opened["skillSystem"]
    assert "未查评论" in opened["skillSystem"]
    assert [(cap, args["user_id"]) for cap, args in client.reads] == [(expected, 17)]
    assert all("work_log_comments" not in sql for sql in client.sql.queries)
    assert _check(client, opened)
    _finish(client, opened, "当日完成联调。")
    decision, = client.rows("SELECT skill,proof FROM conversation_decisions")
    assert json.loads(decision["skill"])["id"] == "log-review"
    proof = json.loads(decision["proof"])
    assert proof["capability"] == expected and proof["matching"] == 1
    with client.store._connect() as db:
        assert skills.revalidate(client.service, OWNER, proof, db=db)
        changed = QUERY if expected == CONTENT else CONTENT
        assert not skills.revalidate(client.service, OWNER, {**proof, "capability": changed}, db=db)


def test_missing_directory_blocks_skill_and_no_comment_inference(client):
    client.grant(CONTENT)
    opened = client.open(B17)
    assert opened.get("directReply") and "toolSession" not in opened and not client.reads


def test_comments_are_independent(client):
    opened = client.open(B17 + "，只看评论判断是否完成")
    assert "不能判断" in opened["directReply"] and not client.reads


def test_comment_permission_plus_content_without_plain_read(client):
    client.grant(DIRECTORY, CONTENT, COMMENT)
    opened = client.open(B17 + "，只看评论判断是否完成")
    assert "需跟进" in opened["skillSystem"] and "完成联调" not in opened["skillSystem"]
    assert [cap for cap, args in client.reads] == [COMMENT]
    assert _check(client, opened)


@pytest.mark.parametrize("after", [[DIRECTORY, QUERY], [CONTENT], [DIRECTORY, CONTENT]])
def test_inflight_proof_fails_after_permission_changes_even_if_restored(client, after):
    opened = client.open(B17)
    client.grant()
    client.grant(*after)
    assert not _check(client, opened)
    assert len(client.reads) == 1


def test_content_empty_read_has_valid_retry_and_followup(client):
    opened = client.open(B17.replace("2026-08-30", "2026-08-29"))
    assert "未查到记录" in opened["skillSystem"] and _check(client, opened)
    _finish(client, opened, "所选日期未查到记录。")
    proof = json.loads(client.rows("SELECT proof FROM conversation_decisions")[0]["proof"])
    assert "empty_read" in proof and proof["capability"] == CONTENT
    follow = client.open("改查2026-08-30的工作日志")
    assert "完成联调" in follow["skillSystem"]
    assert [(cap, args["start_date"]) for cap, args in client.reads] == [(CONTENT, "2026-08-29"), (CONTENT, "2026-08-30")]


@pytest.mark.parametrize("question", ["再查今天的 OA 已办", "再看这周和上周的智慧照明告警", "再查下其他记录"])
def test_recent_log_is_not_an_implicit_target_of_an_unresolved_request(client, monkeypatch, question):
    from tests.test_conversation_skills import VERSION
    from tests.support.native_tool_scenarios import mark_rendered

    rule = dict(client.rule, database=True, oa=True, smartlight=True, autonomy=True)
    # Seed a historical skill receipt using the legacy route, then switch to native.
    bound = f"只使用技能 ID：log-review@{VERSION}，模式：review，来源：synthetic_logs，请求：" + B17
    opened = client.open(bound)
    assert _check(client, opened) and len(client.reads) == 1
    _finish(client, opened, "当日完成联调。")
    mark_rendered(client)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([rule]))
    view = client.open(question)["toolSession"]
    assert view["prompt"] == question
    assert {"oa_workflow_done_list", "smartlight_alarm_list"} <= {t["name"] for t in view["tools"]}
    assert len(client.reads) == 1
    client.finish("已切换查询，尚未取数。")
