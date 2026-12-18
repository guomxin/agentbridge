"""Contract tests for the shared NanoBot/Pi current-turn selection and log reader."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import sys
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.types import CallToolResult

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"))
from nanobot_agentbridge.skill_context import skill_context, selection_request
from nanobot_agentbridge.skill_scope import SkillRun

CATALOG = "agentbridge_skill_catalog"
GET = "agentbridge_skill_get"
READ = "database_execute"
RESOURCE = "agentbridge_skill_authoring"
CHECK = "database_capabilities"
TOOLS = {CATALOG, GET, READ, RESOURCE, CHECK}
SOURCE = "personal"
LOG = "database.logs.query"
REFERENCE = "references/details.md"
SCOPE = dict(source_id=SOURCE, start_date="2025-07-05", end_date_exclusive="2025-07-06", owner_id="43")
PIN = dict(skill_id="reader", profile="review", expected_version="3")
META = {"io.agentbridge/task": {"taskId": "original", "coordinatorLeaseVersion": 2}}


def page(identity=44, *, text="本轮原文", complete=True, total=1, more=False, **fields):
    return {"status": "succeeded", "source_id": SOURCE, "capability": LOG, "coverage": "page",
            "total_matching": total, "returned": 1, "truncated": more, "has_more": more,
            "next_cursor": {"date": SCOPE["start_date"], "id": str(identity), "scope": "b"*64} if more else None,
            "content_complete": complete,
            "rows": [dict(id=identity, log_date=SCOPE["start_date"], user_id=43, content_complete=complete,
                          passages=[{"text": text, "evidence_id": f"log:{identity}:1"}], **fields)]}


class Central:
    def __init__(self):
        self.route = dict(schema="agentbridge.skill-routing.v1", kind="ordinary", preload=dict(PIN),
                           log_request=dict(SCOPE), context="本轮候选")
        self.item = dict(id="reader", assigned=True, version="3", status="enabled",
                         profiles={"review": {"available": True, "sources": [SOURCE], "read_paths": {SOURCE: [LOG]}}})
        self.payload = {"status": "succeeded", "skill_id": "reader", "profile": "review", "version": "3",
                        "binding_id": "pinned", "settings": {"source_id": SOURCE},
                        "execution": {"capabilities": [LOG], "effects": ["read"]},
                        "loaded_resources": ["SKILL.md", "references/notes.md"],
                        "content": "主说明及本轮必读依据", "optional_resources": [REFERENCE]}
        self.decision = {"status": "ordinary"}
        self.calls = []
        self.pages = [page()]
        self.observe = Mock(host_meta={"registered": "host"})
        self.verify = AsyncMock()

    async def call_tool(self, name, args, *, meta=None):
        self.calls.append((name, args, meta))
        if name == CATALOG:
            value = {"items": [self.item], "exclusive_selection": self.decision, "routing": self.route}
        elif name == GET:
            value = self.payload
        elif name == RESOURCE:
            value = {"binding_id": "pinned", "path": REFERENCE, "version": "3", "content": "本轮可选依据"}
        elif name == READ:
            value = self.pages.pop(0)
        elif name == CHECK:
            value = {"sources": [{"source_id": SOURCE, "capabilities": [{"name": LOG}]}]}
        else:
            raise AssertionError(name)
        if isinstance(value, Exception):
            raise value
        return CallToolResult(content=[], structuredContent=value)

    async def turn(self, question="只总结我的当日日志", tools=TOOLS):
        run = SkillRun(self, AsyncMock(return_value=deepcopy(META)))
        instructions = await skill_context(self, request=selection_request(question), prompt=question, skill_run=run,
                                           available=tools, tracker=self.observe, verify=self.verify)
        return run, instructions

    @property
    def names(self):
        return [x[0] for x in self.calls]


def test_repeated_question_pins_a_fresh_load_and_read_per_turn_then_direct_has_no_skill():
    async def exercise():
        session = Central()
        session.route["kind"] = "selected"
        session.decision = {"status": "selected", "id": "reader", "version": "3"}
        session.pages += [page(text="第二次结果"), page(text="原文结果")]
        for number, phrase in enumerate(("本轮原文", "第二次结果")):
            run, context = await session.turn("只使用技能 ID：reader，请求：按本人当日记录复核")
            assert "主说明及本轮必读依据" in context and "references/notes.md" in context
            assert run.exclusive_id == "reader" and phrase in run.turn_material
            assert json.loads(run.turn_material)["user_id"] == SCOPE["owner_id"]
            if number:
                assert "本轮原文" not in run.turn_material
            assert not run.permits(GET) and not run.permits(READ)
            assert (await run.call(GET, PIN)).isError
            assert "按本人当日记录复核" in session.calls[-3][1]["selection_request"]
            _, load, identity = session.calls[-2]
            assert load == {**PIN, "source_id": SOURCE} and identity == META
            _, request, meta = session.calls[-1]
            assert meta == {**META, "agentbridge/skill": {"bindingId": "pinned"}}
            assert request["arguments"] == {"start_date": SCOPE["start_date"], "end_date_exclusive": SCOPE["end_date_exclusive"],
                                            "user_id": 43, "max_chars": 14000}
        session.route.pop("preload")
        session.route["kind"] = "direct"
        session.decision = {"status": "ordinary"}
        direct, context = await session.turn("只读原文")
        assert not direct.binding and direct.without_skills and "原文结果" in direct.turn_material
        assert "主说明" not in context and session.calls[-1][2] == META
        assert session.names == [CATALOG, GET, READ] * 2 + [CATALOG, READ]
        assert session.observe.observe_read.call_count == 3
        assert session.verify.await_count == 10
    asyncio.run(exercise())


def test_weekly_fixed_reference_must_be_explicit_and_same_binding():
    session = Central()
    session.route.pop("log_request")
    session.route["optional_resource"] = REFERENCE
    session.payload["settings"] = {}
    session.payload["execution"] = {"effects": [], "capabilities": []}
    run, text = asyncio.run(session.turn())
    assert "本轮可选依据" in text and session.names == [CATALOG, GET, RESOURCE]
    assert session.calls[-1][1] == {"action": "resource", "data": {"binding_id": "pinned", "path": REFERENCE}}
    assert run.binding == "pinned" and not run.permits(GET)
    session.route["optional_resource"] = "references/other.md"
    failed, text = asyncio.run(session.turn())
    assert failed.exclusive_stop and not text and session.names.count(RESOURCE) == 1


def test_only_permission_check_never_queries_logs():
    session = Central()
    session.route = {k: v for k, v in session.route.items() if k in ("schema", "context")}
    session.route.update(kind="direct", permission_check={"source_id": SOURCE})
    run, _ = asyncio.run(session.turn())
    assert session.names == [CATALOG, CHECK] and LOG in run.turn_material and not run.permits(READ)
    assert session.calls[-1][2] == session.observe.host_meta


@pytest.mark.parametrize("bad", ["unassigned", "disabled", "source", "owner", "date", "mode", "version",
                                 "forbidden", "unknown_load", "mismatch", "direct", "denied", "missing_tool"])
def test_invalid_scope_or_failed_load_never_runs_an_unbound_query(bad):
    c = Central()
    tools = TOOLS
    if bad == "unassigned":
        c.item["assigned"] = False
    elif bad == "disabled":
        c.item["status"] = "disabled"
    elif bad == "source":
        c.route["log_request"]["source_id"] = "other"
    elif bad == "owner":
        c.route["log_request"]["owner_id"] = ""
    elif bad == "date":
        c.route["log_request"]["end_date_exclusive"] = "2025-07-08"
    elif bad == "mode":
        c.route["preload"]["profile"] = "fill"
    elif bad == "version":
        c.route["preload"]["expected_version"] = "4"
    elif bad == "forbidden":
        c.route["kind"] = "disabled"
    elif bad == "unknown_load":
        c.payload = TimeoutError("private")
    elif bad == "mismatch":
        c.payload["settings"]["source_id"] = "other"
    elif bad == "direct":
        c.route["kind"] = "direct"
    elif bad == "denied":
        c.payload["execution"]["capabilities"] = []
    elif bad == "missing_tool":
        tools = TOOLS - {READ}
    run, text = asyncio.run(c.turn(tools=tools))
    assert run.exclusive_stop and not text and not run.turn_material and not run.permits(READ)
    assert READ not in c.names and c.names.count(GET) <= 1 and "private" not in run.exclusive_stop


def test_log_pages_and_fragments_preserve_ownership_and_revision():
    c = Central()
    revision = "a" * 64
    c.pages = [page(text="前半", complete=False, total=2, more=True, source_revision_hash=revision,
                    text_offset=0, next_text_offset=2, total_text_chars=4),
               page(text="后半", complete=False, source_revision_hash=revision,
                    text_offset=2, next_text_offset=None, total_text_chars=4),
               page(43, text="另一条", total=2)]
    run, _ = asyncio.run(c.turn())
    logs = json.loads(run.turn_material)["logs"]
    assert [r["content"] for r in logs] == ["前半后半", "另一条"]
    first, second, third = [args["arguments"] for name, args, _ in c.calls if name == READ]
    assert second == {**first, "log_id": 44, "text_offset": 2, "expected_revision": revision}
    assert third == {**first, "after": {"date": SCOPE["start_date"], "id": "44", "scope": "b"*64}}


@pytest.mark.parametrize("issue", ["another_owner", "another_day", "another_source", "repeated_page", "changed_count",
                                   "truncated", "incomplete", "other_revision", "oversize", "denied", "timeout", "no_total"])
def test_incomplete_or_conflicting_pages_cannot_supply_context(issue):
    c = Central()
    first = page(total=2, more=True)
    tail = page(43, total=2)
    c.pages = [first, tail]
    if issue == "another_owner":
        tail["rows"][0]["user_id"] += 1
    elif issue == "another_day":
        tail["rows"][0]["log_date"] = SCOPE["end_date_exclusive"]
    elif issue == "another_source":
        tail["source_id"] = "another"
    elif issue == "repeated_page":
        tail["rows"][0]["id"] = 44
    elif issue == "changed_count":
        tail["total_matching"] = 3
    elif issue == "truncated":
        first["next_cursor"] = None
    elif issue == "incomplete":
        tail["content_complete"] = False
    elif issue == "other_revision":
        c.pages = [page(complete=False, next_text_offset=1, total_text_chars=2, source_revision_hash="a"*64),
                   page(complete=False, text_offset=1, next_text_offset=None, total_text_chars=2,
                        source_revision_hash="b"*64)]
    elif issue == "oversize":
        tail["rows"][0]["passages"][0]["text"] = "过长" * 33000
    elif issue == "no_total":
        del tail["total_matching"]
    elif issue == "denied":
        c.pages = [{"status": "rejected"}]
    elif issue == "timeout":
        c.pages = [TimeoutError("private")]
    run, context = asyncio.run(c.turn())
    assert run.exclusive_stop and not context and not run.turn_material
    assert c.names.count(GET) == 1 and c.names.count(READ) <= 2


@pytest.mark.parametrize("skill_id,profile", [
    (None, None), ("issue-tracking", "track"), ("log-review", "review"), ("similar-cases", "search")
])
def test_scoped_delivery_guidance_keeps_the_full_evidence_for_internal_matching(skill_id, profile):
    async def exercise():
        session = Central()
        if skill_id:
            session.route["preload"].update(skill_id=skill_id, profile=profile)
            session.item["id"] = skill_id
            session.item["profiles"] = {profile: session.item["profiles"]["review"]}
            session.payload.update(skill_id=skill_id, profile=profile)
        else:
            session.route.pop("preload")
            session.route["kind"] = "direct"
        text = "出站请求已恢复。\n采购合同已签。"
        session.pages = [page(text=text)]
        run, instructions = await session.turn("限本人当日日志，只看外部调用故障。")
        assert not run.exclusive_stop
        assert json.loads(run.turn_material)["logs"][0]["content"] == text
        assert session.names.count(READ) == 1
        assert ("逐字保留" in instructions) == (skill_id is None)
        assert ("排除项只计数" in instructions) == bool(skill_id)
        assert ("只引用与本题相关的段落" in instructions) == bool(skill_id)
        for rule in ("目标事项本身不算独立案例", "只问其他案例", "不再展开",
                     "仅当用户要求借鉴时，即使没有独立案例", "目标事项明确记载的步骤",
                     "未验证的效果", "借鉴依据不足", "不虚构案例或措施"):
            assert (rule in instructions) == (skill_id == "similar-cases")
        assert ("措辞不同" in instructions) == bool(skill_id)
    asyncio.run(exercise())


@pytest.mark.parametrize("stamp,ok", [("2025-06-30", True), ("2025-07-06", True),
                                       ("2025-07-07", False), ("2025-06-31", False)])
def test_week_pages_keep_exclusive_end_and_validate_every_row(stamp, ok):
    c = Central()
    c.route["log_request"].update(start_date="2025-06-30", end_date_exclusive="2025-07-07")
    c.pages = [page(total=2, more=True), page(identity=45, total=2)]
    c.pages[-1]["rows"][0]["log_date"] = stamp
    run, _ = asyncio.run(c.turn())
    if ok:
        proof = json.loads(run.turn_material)
        assert proof["count"] == 2 and proof["end_date_exclusive"] == "2025-07-07"
        assert "date" not in proof
    else:
        assert run.exclusive_stop and not run.turn_material
