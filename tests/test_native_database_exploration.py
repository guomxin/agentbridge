"""B12 exploration only. Model and PostgreSQL transport are fixtures, never production.

Run as a module with both NanoBot 0.4.2 and the project dependencies on
PYTHONPATH to exercise the real nativeStep provider with a local HTTP transport.
"""
import asyncio
from contextlib import closing, contextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from agentbridge.database.independent import DatabaseRejected, IndependentDatabase, rejection_result
from agentbridge.database.postgres_policy import ROLE_SQL
from tests.database_fixtures import configured_source

PROMPT = "在合成日志库用自由 SQL 查询各部门工时"
CATALOG = "database_capabilities"
EXECUTE = "database_execute"
SCHEMA = "database.schema"
FREE = "database.free.read"
SUBJECT = "reader"
TOOLS = [
    {"name": name, "description": purpose, "parameters": {
        "type": "object", "additionalProperties": False,
        "properties": {"source_id": {"type": "string"}, "capability": {"type": "string"},
                       **({"arguments": {"type": "object"}} if name == EXECUTE else {})},
        "required": [] if name == CATALOG else ["source_id", "capability", "arguments"]}}
    for name, purpose in [(CATALOG, "发现获准来源及参数"), (EXECUTE, "执行所选来源的获准查询")]
]


class _ReadOnlyFixture:
    """Emulate psycopg metadata. Run the validated SQL verbatim against real rows."""
    def __init__(self, conn):
        self.conn = conn
        conn.executescript("""
            ATTACH ':memory:' AS analysis;
            CREATE TABLE analysis.departments (id integer, name text);
            CREATE TABLE analysis.users (id integer, dept_id integer);
            CREATE TABLE analysis.work_logs (user_id integer, hours numeric);
            INSERT INTO analysis.departments VALUES (1,'运维'), (2,'研发');
            INSERT INTO analysis.users VALUES (15,1), (16,2), (17,2);
            INSERT INTO analysis.work_logs VALUES (15,8), (16,3), (16,1.5), (17,2);
            PRAGMA query_only=ON;
        """)
        self.previews = []
        self.queries = []

    @contextmanager
    def connect(self, sources, config):
        assert config["source_id"] == "synthetic_logs"
        yield self

    def execute(self, statement, params=None):
        if statement == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY":
            return
        if statement == ROLE_SQL:
            return SimpleNamespace(fetchone=lambda: dict(
                readonly=True, repeatable=True, default_readonly=True, privileged=False,
                writable=False, sequence_update=False, sequence_usage=False, temp=False))
        prefix = "EXPLAIN (FORMAT JSON) "
        assert statement.startswith(prefix)
        sql = statement[len(prefix):]
        self.previews.append(sql)
        assert self.conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
        return SimpleNamespace(fetchone=lambda: {"QUERY PLAN": [{"Plan": {"Node Type": "Aggregate"}}]})

    @contextmanager
    def cursor(self, *, name):
        assert name == "database_read"
        with closing(self.conn.cursor()) as cursor:
            def execute(statement, params):
                if "information_schema.columns" in statement:
                    assert "analysis.work_logs" in params[0]
                    cursor.execute("""
                        SELECT 'analysis' AS table_schema, t.name AS table_name, c.name AS column_name,
                               c.type AS data_type FROM analysis.sqlite_schema t, pragma_table_info(t.name,'analysis') c
                        WHERE t.type='table'
                    """)
                else:
                    assert not params
                    self.queries.append(statement)
                    cursor.execute(statement)
                wrapper.description = [SimpleNamespace(name=c[0]) for c in cursor.description]

            wrapper = SimpleNamespace(execute=execute, fetchmany=cursor.fetchmany)
            yield wrapper

    def rollback(self):
        self.conn.rollback()


def _model(prompt, results, failure):
    """Deterministic model fixture. Derive the source and SQL from tool outputs."""
    if not results:
        return CATALOG, {}
    sources = results[0]["sources"]
    assert {s["source_id"] for s in sources} == {"synthetic_logs", "other"}
    source, = [s for s in sources if s["name"] in prompt]
    sid = source["source_id"]
    last = results[-1]
    if last.get("status") == "rejected":
        return last["code"]
    if "sources" in last:
        assert {c["name"] for c in source["capabilities"]} == {FREE, SCHEMA}
        return CATALOG, dict(source_id=sid, capability=FREE)
    if isinstance(last["capability"], dict):
        assert "dry_run" in last["capability"]["input_schema"]["properties"]
        return EXECUTE, dict(source_id=sid, capability=SCHEMA, arguments={})
    if last["capability"] == SCHEMA:
        columns = {(c["table_name"], c["column_name"]): c for c in last["rows"]}

        def table(name, column):
            row = columns[name, column]
            return row["table_schema"] + "." + row["table_name"]

        measure = next(c["column_name"] for c in last["rows"] if c["data_type"].lower() == "numeric")
        sql = (f"SELECT d.name, sum(w.{measure}) AS total FROM {table('work_logs', measure)} w "
               f"JOIN {table('users', 'dept_id')} u ON u.id=w.user_id "
               f"JOIN {table('departments', 'name')} d ON d.id=u.dept_id GROUP BY d.id,d.name ORDER BY d.id")
        if failure == "relation":
            sql = "SELECT * FROM analysis.unapproved"
        return EXECUTE, dict(source_id=sid, capability=FREE, arguments=dict(sql=sql, dry_run=True))
    if last.get("dry_run"):
        assert last["rows"] == [] and last["explain_summary"]["node_type"] == "Aggregate"
        return EXECUTE, dict(source_id=sid, capability=FREE, arguments=dict(sql=last["executed_sql"]))
    assert last["capability"] == FREE and not last["truncated"]
    return "，".join(f"{r['name']} {r['total']} 小时" for r in last["rows"])


async def _real_sdk(view, decide, check):
    import httpx
    from openai import AsyncOpenAI
    from nanobot_agentbridge import native_provider as native

    model = "agentbridge-sdk-probe"
    route = dict(model="custom/" + model, mode="nativeStep", protocol="chat")
    preset = SimpleNamespace(model=model)
    config = SimpleNamespace(agents=SimpleNamespace(defaults=preset), resolve_preset=lambda: preset)

    async def transport(request):
        body = json.loads(request.content)
        assert body["tools"] == [{"type": "function", "function": tool} for tool in TOOLS]
        messages = body["messages"]
        output = decide(messages[1]["content"], [json.loads(m["content"]) for m in messages if m["role"] == "tool"])
        if isinstance(output, str):
            delta = {"content": output}
        else:
            item, = output
            delta = {"tool_calls": [{"type": "function", "index": 0, "id": item["nativeId"],
                                    "function": {"name": item["key"], "arguments": json.dumps(item["args"])}}]}
        chunk = {"id": "sql", "object": "chat.completion.chunk", "created": 1, "model": model,
                 "choices": [{"index": 0, "delta": delta, "finish_reason": "stop" if "content" in delta else "tool_calls"}]}
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text="data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n")

    provider = native.OpenAICompatProvider(default_model=model, provider_name="custom")
    provider._client = AsyncOpenAI(api_key="fixture", max_retries=0, base_url="http://127.0.0.1/v1",
                                   http_client=httpx.AsyncClient(transport=httpx.MockTransport(transport)))
    with patch.object(native, "make_provider", return_value=provider):
        return await native.native_completion(config, route, view, check)


async def _explore(home, fixture, failure, sdk):
    from nanobot_agentbridge.native_turn import native_turn

    db = IndependentDatabase(home)
    for sid, name in (("synthetic_logs", "合成日志库"), ("other", "另一个库"), ("hidden", "未授权库")):
        configured_source(home, sid, name=name)
        if sid != "hidden":
            db.grants.set(SUBJECT, [SCHEMA, FREE], source_id=sid)
    view = dict(version=1, step=1, catalogRevision="v1", prompt=PROMPT, system="只查询获准数据源",
                history=[], tools=TOOLS, groups=[])
    checks = []

    async def generate(system, history, check, *, native):
        def decide(prompt, results):
            outcome = _model(prompt, results, failure)
            if isinstance(outcome, str):
                return outcome
            key, args = outcome
            return [dict(key=key, args=args, nativeId=f"call_{native['step']}")]

        if sdk:
            return await _real_sdk(native, decide, check)
        await check()
        return decide(native["prompt"], [json.loads(g["results"][0]["content"]) for g in native["groups"]])

    async def call_tool(name, arguments, *, meta):
        data = arguments["data"]
        if arguments["action"] == "check":
            checks.append(data["step"])
            return SimpleNamespace(isError=False, structuredContent={"allowed": True})
        assert arguments["action"] == "toolStep"
        call, = deepcopy(data["calls"])
        call.pop("callId")
        try:
            if call["key"] == CATALOG:
                result = db.discover(SUBJECT, **call["args"])
            else:
                result = db.execute(SUBJECT, **call["args"])
                if result.get("dry_run") and failure == "revoked":
                    db.grants.set(SUBJECT, [SCHEMA], source_id=result["source_id"])
        except DatabaseRejected as exc:
            result = rejection_result(exc)
        step = data["step"] + 1
        view["groups"].append(dict(calls=[call], results=[dict(nativeId=call["nativeId"], content=json.dumps(result))]))
        view["step"] = step
        response = dict(mode="continue", turnId="test", snapshotId=str(step), toolSession=deepcopy(view))
        return SimpleNamespace(isError=False, structuredContent=response)

    with patch("agentbridge.database.sources.connect", fixture.connect):
        answer, _ = await native_turn(SimpleNamespace(call_tool=call_tool), {}, dict(turnId="test", snapshotId="1"),
                                     dict(history=[], streamable=False, mode="shared", toolSession=deepcopy(view)),
                                     PROMPT, generate)
    assert checks == list(range(1, 6 if failure == "relation" else 7))
    if failure == "relation":
        assert answer == "DATABASE_RELATION_DENIED" and not fixture.queries and not fixture.previews
    elif failure == "revoked":
        assert answer == "DATABASE_CAPABILITY_DENIED" and not fixture.queries and len(fixture.previews) == 1
    else:
        assert answer == "运维 8 小时，研发 6.5 小时"
        assert fixture.previews == fixture.queries and len(fixture.queries) == 1
        assert db.grants.audit_summary(source_id="synthetic_logs")["stats"]["succeeded"] == 3


def _run(sdk):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"))
    try:
        for failure in (None, "relation", "revoked"):
            with TemporaryDirectory() as home, closing(sqlite3.connect(":memory:")) as conn:
                fixture = _ReadOnlyFixture(conn)
                conn.row_factory = lambda cur, row: {c[0]: val for c, val in zip(cur.description, row, strict=True)}
                key = Path(home) / "session.key"
                key.touch(mode=0o600)
                key.write_bytes(os.urandom(32))
                with patch.dict(os.environ, AGENTBRIDGE_SESSION_KEY_FILE=str(key)):
                    asyncio.run(_explore(home, fixture, failure, sdk))
    finally:
        sys.path.pop(0)


def test_native_free_sql_exploration():
    _run(False)


if __name__ == "__main__":
    _run(True)
    print("NanoBot 0.4.2 Chat + database B12 fixture: totals, relation denial, grant revocation passed")
