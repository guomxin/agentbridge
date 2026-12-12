from contextlib import closing
import json
import sqlite3
from uuid import uuid4

from agentbridge.core.skill_observations import read_scope_digest, task_read_receipt
from agentbridge.database.independent import IndependentDatabase
from tests.database_fixtures import configured_source


CAP = "database.logs.query"
FILTER = dict(user_id="10923845", start_date="2026-11-30", end_date_exclusive="2026-12-01")
RESULT = dict(source_id="test_logs", capability=CAP, query_id="receipt", sql_sha256="00",
              coverage="page", returned=1, total_matching=1, has_more=False, truncated=False, content_complete=True,
              rows=[{"user_id": 10923845, "content": "private body", "log_date": "2026-11-30"}])


def test_verified_task_read_stores_minimal_audit_without_skill(tmp_path, monkeypatch):
    configured_source(tmp_path, "test_logs")
    runtime = IndependentDatabase(tmp_path)
    runtime.grants.set("actor", [CAP], source_id="test_logs")
    monkeypatch.setattr(runtime, "_execute", lambda *a, **kw: RESULT)
    task = uuid4().hex
    for key in (None, task):
        assert runtime.execute("actor", CAP, FILTER, "test_logs", read_task_id=key) == RESULT
    with closing(sqlite3.connect(runtime.grants.path)) as db:
        audits = list(db.execute("SELECT details FROM database_audit WHERE subject=? AND capability=? ORDER BY rowid",
                                 ("actor", CAP)))
    plain, scoped = (json.loads(row[0]) for row in audits)
    assert "readPage" not in plain
    page = scoped["readPage"]
    assert page["matchedRows"] and not page["narrowed"] and page["coverage"] == "complete"
    for word in ("private body", "10923845", "2026-11-30", task, "user_id"):
        assert word not in json.dumps(page)
    def fingerprint(t=task, source="test_logs", owner="10923845", end="2026-12-01"):
        return read_scope_digest(t, source, owner, "2026-11-30", end)
    assert page["scopeSha256"] == fingerprint()
    for change in (dict(t=uuid4().hex), dict(source="other"), dict(owner=42), dict(end="2026-12-02")):
        assert page["scopeSha256"] != fingerprint(**change)


def test_incomplete_and_narrowed_reads_do_not_prove_day():
    def check(args=FILTER, **changes):
        return task_read_receipt("test", CAP, "test_logs", args, {**RESULT, **changes})
    assert not check(source_id="other")
    assert not check(capability="database.directory")
    assert not check(dict(user_id=3))
    assert not check(returned=2)
    assert check({**FILTER, "keyword": "private"})["readPage"]["narrowed"]
    assert check(has_more=True)["readPage"]["coverage"] == "partial"
    assert check(content_complete=False)["readPage"]["coverage"] == "partial"
    assert not check(rows=[{"user_id": 3, "log_date": "2026-11-30"}])["readPage"]["matchedRows"]
    assert not check(rows=[{"user_id": 10923845, "log_date": "2026-12-01"}])["readPage"]["matchedRows"]
