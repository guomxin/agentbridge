"""Long comment evidence through the real query compiler and isolated read runtime."""

import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agentbridge.database import sources
from agentbridge.database.content import add_evidence, compile_query, plain_text
from agentbridge.database.evidence import prepare_evidence_page, response_chars, text_revision
from agentbridge.database.independent import DatabaseRejected, IndependentDatabase, main, rejection_result
from scripts import verify_database_evidence
from tests.database_fixtures import configured_source
from tests.test_database_source_selection import database_client

CAP = "database.comments.analyze"
SOURCE = "taihua_primary"
WINDOW = dict(start_date="2026-10-01", end_date_exclusive="2026-10-02")
BASE = "https://fixture.invalid"
LONG = "第一阶段完成联调。" * 2000 + "仅末尾的更正"


def comment(cid, text):
    return dict(id=cid, work_log_id=42, log_date="2026-10-01", created_at="2026-10-01 10:12:00",
                fullname="日志作者", commenter="合成评论人", log_content="关联日志", content=text)


def render(args, rows):
    plan = compile_query(CAP, args)
    data = add_evidence(dict(source_id=SOURCE, rows=rows, truncated=False), plan, len(rows))
    return prepare_evidence_page(data, plan, args, BASE)


def next_slice(row):
    return dict(comment_id=row["id"], text_offset=row["next_text_offset"],
                expected_revision=row["source_revision_hash"])


@pytest.mark.parametrize("budget", [4000, 12000])
@pytest.mark.parametrize("format_", ["compact", "full"])
def test_verified_comment_fragments_preserve_tail_whitespace_and_viewer_link(budget, format_):
    args = dict(WINDOW, max_chars=budget, evidence_format=format_, mode="followup")
    body = "<p>  长评论🙂</p>\n\n" + LONG + "\r\n  尾部不能遗漏。 "
    log = "相关背景" * 6000
    parts = []
    offset = 0
    while True:
        source = dict(comment(99, body), log_content=log)
        result = render(args, [source])
        assert response_chars(result) + 64 <= budget
        row, = result["rows"]
        assert not result["has_more"] and not result["content_complete"]
        assert not result["analysis"]["coverage_manifest"][0]["content_complete"]
        assert row["source_revision_hash"] == text_revision(body)
        assert row["log_revision_hash"] == text_revision(log)
        assert row["source_url"].endswith(f"/42?revision={text_revision(log)}#comment-99")
        assert row["log_context_truncated"] and row["text_offset"] == offset
        assert all(p["evidence_id"].startswith("comment:99:paragraph:") for p in row["passages"])
        fragment = "".join(p["text"] for p in row["passages"])
        assert fragment
        parts.append(fragment)
        offset += len(fragment)
        if row["next_text_offset"] is None:
            break
        assert row["next_text_offset"] == offset
        args.update(next_slice(row))
    assert len(parts) > 1 and "".join(parts) == plain_text(body)
    assert offset == len(plain_text(body)) == row["total_text_chars"]


@pytest.mark.parametrize("change", ["edit", "deleted", "other-comment", "other-log"])
def test_content_guard_covers_the_comment_not_the_associated_log(change):
    first = render(WINDOW, [comment(99, LONG)])["rows"][0]
    args = dict(WINDOW, log_id=42, **next_slice(first))
    changed = {
        "edit": [comment(99, LONG + "改动")],
        "deleted": [],
        "other-comment": [comment(100, LONG)],
        "other-log": [dict(comment(99, LONG), work_log_id=43)],
    }[change]
    with pytest.raises(DatabaseRejected, match="DATABASE_CONTENT_CHANGED") as rejected:
        render(args, changed)
    assert "comment_id" in rejection_result(rejected.value)["recovery"]["instruction"]
    amended = render(args, [dict(comment(99, LONG), log_content="关联日志更新")])["rows"][0]
    assert amended["log_revision_hash"] != first["log_revision_hash"]
    assert amended["source_revision_hash"] == first["source_revision_hash"]


def test_query_requires_exact_comment_and_retains_filters_dates_and_capability():
    exact = dict(WINDOW, comment_id="9007199254740993", log_id=42, commenter_id=7,
                 mode="questions", keywords=["筛选"], text_offset=11, expected_revision=text_revision(LONG))
    plan = compile_query(CAP, exact)
    assert "m.id = %s" in plan.statement and "m.id = %s" in plan.count_statement
    assert all(x in plan.params for x in (42, 9007199254740993, 7))
    assert plan.count_params == plan.params and plan.mode == "questions"
    for fault in [
        {"log_id": 42, "text_offset": 0},
        {"commenter_id": 99, "expected_revision": text_revision(LONG)},
        {"comment_id": 99, "text_offset": 1},
        {"comment_id": 99, "text_offset": -2},
        {"comment_id": 99, "text_offset": False},
        {"comment_id": 99, "expected_revision": "bad"},
        {"comment_id": 99, "after": dict(date="2026-10-01", id=44, scope=plan.scope)},
        *({"comment_id": bad} for bad in (0, -1, 2**53, False, "x", "0")),
    ]:
        with pytest.raises(ValueError, match="INVALID_DATABASE_ARGUMENTS"):
            compile_query(CAP, dict(WINDOW, **fault))
    with pytest.raises(ValueError):
        compile_query(CAP, dict(comment_id=99, text_offset=0))
    with pytest.raises(ValueError):
        compile_query("database.logs.query", dict(WINDOW, comment_id=99))
    with pytest.raises(DatabaseRejected, match="INVALID_DATABASE_ARGUMENTS"):
        render(dict(WINDOW, comment_id=99, text_offset=100, expected_revision=text_revision("短评")),
               [comment(99, "短评")])


@pytest.fixture
def comments_db(monkeypatch):
    rows = [comment(99, LONG), comment(100, "第二条独立评论。" * 2300 + "结论不同")]
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.description = [SimpleNamespace(name=k) for k in rows[0]]

    def select(sql, params):
        if "m.id = %s" in sql:
            assert params[-1] in (99, 100)
            return [r for r in rows if r["id"] == params[-1]]
        assert "FROM analysis.work_log_comments" in sql
        return rows

    def execute(sql, params=None):
        answer = MagicMock()
        if "total_matching" in sql:
            answer.fetchone.return_value = dict(total_matching=len(select(sql, params)))
        return answer

    def query(sql, params):
        selected = select(sql, params)
        if "(m.created_at,m.id) >" in sql:
            selected = [r for r in selected if r["id"] > params[-1]]
        cursor.fetchmany.side_effect = [[dict(item)] for item in selected] + [[]]

    cursor.execute.side_effect = query
    connection.execute.side_effect = execute
    connect = MagicMock()
    connect.return_value.__enter__.return_value = connection
    monkeypatch.setattr(sources, "connect", connect)
    monkeypatch.setattr(sources, "check_role", lambda _: None)
    return rows, connect


@pytest.fixture
def reader(tmp_path, comments_db):
    configured_source(tmp_path)
    runtime = IndependentDatabase(tmp_path, original_base_url=BASE)
    runtime.grants.set("reader", [CAP], source_id=SOURCE)
    return runtime, *comments_db


def test_mcp_and_cli_resume_the_same_evidence_under_the_same_grant(
    database_client, comments_db, tmp_path, monkeypatch, capsys,
):
    runtime, _, call = database_client
    runtime.grants.set("reader", [CAP], source_id=SOURCE)
    request = dict(source_id=SOURCE, capability=CAP)
    schema = call("database_capabilities", request)["structuredContent"]
    assert "comment_id" in schema["capability"]["input_schema"]["properties"]

    def execute(arguments, subject="reader"):
        return call("database_execute", dict(request, arguments=arguments), subject=subject)["structuredContent"]

    first = execute(WINDOW)["rows"][0]
    args = dict(WINDOW, **next_slice(first))
    assert execute(args, subject="other")["code"] == "DATABASE_CAPABILITY_DENIED"
    page = execute(args)
    assert page["status"] == "succeeded" and len(page["rows"]) == 1
    assert page["rows"][0]["text_offset"] == first["next_text_offset"]
    path = tmp_path / "arguments.json"
    path.write_text(json.dumps(args))
    monkeypatch.setattr(sys, "argv", ["independent", "execute", "--home", str(tmp_path), "--subject", "reader",
                                     "--source-id", SOURCE, "--capability", CAP, "--arguments-file", str(path)])
    main()
    cli_page = json.loads(capsys.readouterr().out)
    assert cli_page["rows"][0]["passages"] == page["rows"][0]["passages"]
    runtime.grants.set("reader", [], source_id=SOURCE)
    assert execute(args)["code"] == "DATABASE_CAPABILITY_DENIED"


def test_permission_rechecked_on_each_fragment_and_no_log_grant_needed(reader):
    runtime, rows, connect = reader
    schema = runtime.discover("reader", SOURCE, CAP)["capability"]["input_schema"]
    assert "comment_id" in schema["properties"] and "comment_id" in schema["properties"]["text_offset"]["description"]
    first = runtime.execute("reader", CAP, WINDOW, SOURCE)
    assert first["has_more"] and len(first["rows"]) == 1
    row = first["rows"][0]
    assert row["id"] == 99 and row["source_revision_hash"] == text_revision(rows[0]["content"])
    args = dict(WINDOW, **next_slice(row))
    second = runtime.execute("reader", CAP, args, SOURCE)
    assert second["rows"][0]["text_offset"] == row["next_text_offset"]
    rows[0]["content"] += "第三版"
    with pytest.raises(DatabaseRejected, match="DATABASE_CONTENT_CHANGED"):
        runtime.execute("reader", CAP, args, SOURCE)
    runtime.grants.set("reader", ["database.logs.query"], source_id=SOURCE)
    count = connect.call_count
    with pytest.raises(DatabaseRejected, match="DATABASE_CAPABILITY_DENIED"):
        runtime.execute("reader", CAP, args, SOURCE)
    assert connect.call_count == count


def test_revocation_during_fetch_blocks_delivery_of_the_next_fragment(reader):
    runtime, _, connect = reader
    first = runtime.execute("reader", CAP, WINDOW, SOURCE)["rows"][0]
    cursor = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
    select = cursor.execute.side_effect

    def revoke(sql, params):
        select(sql, params)
        runtime.grants.set("reader", [], source_id=SOURCE)

    cursor.execute.side_effect = revoke
    with pytest.raises(DatabaseRejected, match="DATABASE_AUTHORIZATION_CHANGED"):
        runtime.execute("reader", CAP, dict(WINDOW, **next_slice(first)), SOURCE)


@pytest.mark.parametrize("budget", [4000, 12000])
def test_command_verifies_both_comments_independently_without_leaking_text(reader, tmp_path, monkeypatch, capsys, budget):
    monkeypatch.setattr(sys, "argv", ["verify_database_evidence.py", "--capability", CAP, "--home", str(tmp_path),
                                     "--source-id", SOURCE, "--subject", "reader", "--base-url", BASE,
                                     "--date", WINDOW["start_date"], "--max-chars", str(budget)])
    verify_database_evidence.main()
    report = capsys.readouterr().out
    assert "联调" not in report and "关联日志" not in report
    result = json.loads(report)
    assert result["comments"] == result["fragmented_comments"] == result["comment_revisions_verified"] == 2
    assert result["pages"] == 2 and result["max_response_chars"] <= budget
