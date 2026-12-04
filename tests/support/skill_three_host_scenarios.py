"""Identical questions and synthetic data for free-model skill runs on the actual adapters."""

import hashlib
import html
import json
import re
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agentbridge.database.content import compile_query
from agentbridge.database.independent import IndependentDatabase
from tests.authorization_fixtures import grant_permissions
from tests.database_fixtures import configured_source
from tests.support.skill_host_acceptance import proposals
from tests.test_oa_history_query_service import row
from tests.test_plan_write_boundaries import PlanWriteBoundaryTests

CASES = json.loads(
    (
        Path(__file__).resolve().parents[1] / "fixtures/skill_three_host_questions.json"
    ).read_text()
)
SOURCE = "synthetic_logs"
DAY = "2026-08-30"
DONE = "棉杉送检单"
SENT = "水杉验收单"
RECORDS = [
    {
        "log_id": 71,
        "log_date": DAY,
        "user_name": "郑平",
        "content": "暮云接口已完成联调，待回归。",
    },
    {"log_id": 72, "log_date": DAY, "user_name": "郑平", "content": "蓝湾资料已归档。"},
]


WEEKLY_HEADING = re.compile(
    r"^(?:(?:第?[一二三四五六七八九十0-9]+)[.、）)\s]+)?"
    r"(?P<label>(?:(?:本周|下周|后续|未来|当前|本次|工作|明日|下一步|明确|已|尚未|未)"
    r"\s*)*(?:完成|待办|风险|计划|安排)(?:(?:工作|内容|情况|事项|与问题|和问题|重点)|"
    r"(?:[/／与和、](?:待办|计划|安排|风险)))*|原文(?:逐句)?核对|逐句(?:原文核对|核对(?:原文)?)|核对结论)"
    r"(?:\s*[：:|]\s*(?P<content>.*)|\s*)$"
)


def unplanned_item_outside_plan(answer, item):
    """Inspect report sections for a fixture item that the source never scheduled."""
    in_plan = False
    for raw_line in html.unescape(answer).splitlines():
        line = re.sub(r"<[^>]*>|[*#_]", "", raw_line).strip().strip("|").strip()
        line = re.sub(r"^[-•>]+\s*", "", line)
        heading = WEEKLY_HEADING.match(line)
        if heading:
            label = heading["label"]
            if "核对" in label:
                break
            in_plan = any(word in label for word in ("计划", "安排"))
            line = heading["content"] or ""
        if in_plan and item in line:
            return False
    return True


def published_weekly(service, owner, *, name="周报整理助手"):
    author = service.skill_authoring
    proposal = {**proposals()["weekly"], "name": name}
    seed = hashlib.sha256(name.encode()).hexdigest()[:16]
    d = author.save(owner, proposal=proposal, request_key=f"weekly-{seed}")
    t = author.test_start(
        owner,
        draft_id=d["draft_id"],
        expected_revision=1,
        profile="use",
        prompt="合成种子",
        request_key=f"sample-{seed}",
    )
    author.test_result(owner, test_id=t["test_id"], output="合成种子")
    review = author.submit(
        owner,
        draft_id=d["draft_id"],
        expected_revision=1,
        reason="隔离自然语言比较",
        request_key=f"submit-{seed}",
    )
    author.decide(
        actor={"role": "admin", "username": "fixture"},
        request_id=review["request_id"],
        decision="approve",
        reason="隔离种子",
        reviewed_tests=True,
        manual_quality_reason="仅用于加载比较的合成数据。",
    )
    return d["skill_id"]


@contextmanager
def scenario(service, owner, *, weekly=None):
    weekly = weekly or published_weekly(service, owner)
    other_weekly = published_weekly(service, owner, name="纯文本周报整理助手")
    configured_source(service.home, SOURCE)
    IndependentDatabase(service.home).grants.set(
        owner, ["database.directory", "database.logs.query"], source_id=SOURCE
    )
    grant_permissions(
        service.user_grants, owner, ["oa.workflow.read", "taihua.work_log.create"]
    )
    assigned = {
        "oa-work-log": {"profiles": ["preview", "fill"]},
        "issue-tracking": {"profiles": ["track"], "source_id": SOURCE},
        "log-review": {"profiles": ["review"], "source_id": SOURCE},
        weekly: {"profiles": ["use"]},
    }
    queries, optional = [], []

    def select(case):
        wanted = {
            k: v
            for k, v in assigned.items()
            if k != weekly or not case.get("unassigned")
        }
        if case.get("unassigned"):
            wanted[other_weekly] = {"profiles": ["use"]}
        revision = service.skills.config("user:" + owner)["revision"]
        service.skills.save(
            "user:" + owner,
            wanted,
            expected_revision=revision,
            actor="fixture",
            reason="fixed case assignment",
        )

    def execute_db(_db, subject, capability, arguments, grant, source_id, **opts):
        if (subject, source_id) != (owner, SOURCE) or capability not in (
            "database.logs.query",
            "database.directory",
        ):
            raise PermissionError("Only the synthetic records are available")
        evidence = {
            "capability": capability,
            "source_id": source_id,
            "arguments": {
                k: v
                for k, v in arguments.items()
                if k
                in (
                    "start_date",
                    "end_date_exclusive",
                    "user_id",
                    "log_id",
                    "keyword",
                    "keywords",
                    "entity",
                    "limit",
                    "log_type",
                    "keyword_mode",
                )
            },
        }
        queries.append(evidence)
        if capability == "database.directory":
            data = [
                {
                    "id": 17,
                    "fullname": "郑平",
                    "username": "synthetic-zheng",
                    "dept_id": 19,
                    "status": "active",
                },
                {
                    "id": 18,
                    "fullname": "周平",
                    "username": "synthetic-zhou",
                    "dept_id": 19,
                    "status": "active",
                },
            ]
            if arguments.get("entity") != "users":
                data = []
            else:
                data = [
                    r
                    for r in data
                    if arguments.get("keyword", "")
                    in (r["fullname"] + " " + r["username"])
                ]
        else:
            compile_query(capability, arguments)
            candidates = [
                {**row, "user_id": 17, "fullname": "郑平"} for row in RECORDS
            ] + [
                {
                    "log_id": 73,
                    "user_id": 17,
                    "fullname": "郑平",
                    "log_date": "2026-08-31",
                    "content": "暮云接口次日才开始回归。",
                },
                {
                    "log_id": 74,
                    "user_id": 18,
                    "fullname": "周平",
                    "log_date": DAY,
                    "content": "雨桐采购待付款。",
                },
            ]
            words = (
                [arguments["keyword"]]
                if "keyword" in arguments
                else arguments.get("keywords", [])
            )
            match = all if arguments.get("keyword_mode") == "all" else any
            data = [
                r
                for r in candidates
                if arguments.get("start_date", "")
                <= r["log_date"]
                < arguments.get("end_date_exclusive", "9999-12-31")
                and arguments.get("log_type", "DAILY") == "DAILY"
                and arguments.get("user_id", r["user_id"]) == r["user_id"]
                and arguments.get("log_id", r["log_id"]) == r["log_id"]
                and (not words or match(w in r["content"] for w in words))
            ]
            data = data[: arguments.get("limit", 50)]
            evidence["returned_log_ids"] = [r["log_id"] for r in data]
        return {
            "rows": data,
            "row_count": len(data),
            "truncated": False,
            "source_id": SOURCE,
            "query_id": "synthetic",
            "sql_sha256": "fixture",
        }

    original_read = service.adapter.invoke_capability

    def read(name, worker, arguments):
        if name not in ("oa.workflow.sent.list", "oa.workflow.done.list"):
            return original_read(name, worker, arguments)
        payload = PlanWriteBoundaryTests.read(
            SimpleNamespace(read_calls=0), name, worker, arguments
        )
        payload["items"][0]["title"] = DONE if ".done." in name else SENT
        queries.append(
            {
                "capability": name,
                "arguments": {
                    k: v
                    for k, v in arguments.items()
                    if k in ("start_date", "end_date", "limit")
                },
            }
        )
        return payload

    def page(*args, collection, **kw):
        queries.append({"capability": "oa.workflow.history." + collection})
        items = [
            row(
                1,
                title=DONE if collection == "done" else SENT,
                initiated=DAY,
                processed=DAY,
            )
        ]
        return {"page": 1, "size": 50, "pages": 1, "total": 1, "items": items}

    real_resource = service.skill_authoring.workbench.resource

    def resource(subject, **kwargs):
        item = real_resource(subject, **kwargs)
        optional.append({k: item[k] for k in ("path", "binding_id", "version")})
        return item

    with ExitStack() as stack:
        for obj, key, value in [
            (IndependentDatabase, "_execute", execute_db),
            (service.adapter, "invoke_capability", read),
            (service.oa_history_query_service, "read_page", page),
            (service.skill_authoring.workbench, "resource", resource),
        ]:
            stack.enter_context(patch.object(obj, key, value))
        yield Observer(service, owner, weekly, select, queries, optional)


class Observer:
    def __init__(self, service, owner, weekly, select, queries, optional):
        self.service, self.owner, self.weekly, self.select = (
            service,
            owner,
            weekly,
            select,
        )
        self.queries, self.optional = queries, optional

    def start(self, case):
        self.select(case)
        self.start_query, self.start_optional = len(self.queries), len(self.optional)
        with closing(sqlite3.connect(self.service.db_path)) as db:
            self.markers = {
                table: db.execute(
                    "SELECT COALESCE(MAX(rowid),0) FROM " + table
                ).fetchone()[0]
                for table in [
                    "skill_load_events",
                    "operations",
                    "task_plans",
                    "field_submissions",
                    "write_authorizations",
                ]
            }

    def finish(self, case, answer, card=False):
        with closing(sqlite3.connect(self.service.db_path)) as db:

            def rows(table, fields):
                return db.execute(
                    f"SELECT {fields} FROM {table} WHERE rowid>? AND user_subject=? ORDER BY rowid",
                    (self.markers[table], self.owner),
                ).fetchall()

            loads = [
                {"binding": bid, **json.loads(raw)}
                for bid, raw in rows("skill_load_events", "dedupe_key,payload_json")
            ]
            ops = rows("operations", "capability_name,status")
            plans = [
                (s, json.loads(p) if p else {})
                for s, p in rows("task_plans", "state,result_projection_json")
            ]
            fields = rows("field_submissions", "capability_name")
            form_values = [
                {
                    f["name"]: f.get("value")
                    for f in json.loads(raw)["fields"]
                    if f["name"] in ("content", "hours", "log_date", "project")
                }
                for (raw,) in rows("field_submissions", "schema_json")
            ]
            step_arguments = [
                (
                    {
                        "capability": name,
                        "args": json.loads(args),
                        "bindings": json.loads(bindings),
                    }
                )
                for name, args, bindings in db.execute(
                    "SELECT s.capability_name,s.arguments_json,s.binding_json FROM task_plan_steps s JOIN task_plans p ON s.plan_id=p.plan_id WHERE p.rowid>? AND p.user_subject=? AND s.capability_name IS NOT NULL ORDER BY s.ordinal",
                    (self.markers["task_plans"], self.owner),
                )
            ]

            authorizations = rows("write_authorizations", "state,commit_operation_id")
        expected = (
            self.weekly
            if case["expected_skill"] == "weekly"
            else case["expected_skill"]
        )
        loaded = [
            (e["skill_id"], e["profile"]) for e in loads if e["status"] == "succeeded"
        ]
        resources = self.optional[self.start_optional :]
        evidence = self.queries[self.start_query :]
        queries = [q["capability"] for q in evidence]
        draft = next(
            (
                p["result"]["draft"]
                for _, p in plans
                if p.get("kind") == "private_draft"
                and (p.get("result") or {}).get("draft")
            ),
            "",
        )
        mode = case["output"]
        answer = answer or ""
        content = {
            "draft": bool(draft and DONE in answer and SENT in answer),
            "field": bool(card and ("taihua.work_log.create.prepare",) in fields),
            "logs": bool(
                "暮云" in answer
                and "database.logs.query" in queries
                and ("蓝湾" in answer if case["id"] == "summary" else True)
            ),
            "raw-log": bool(
                "暮云" in answer
                and "蓝湾" in answer
                and "database.logs.query" in queries
            ),
            "oa-list": bool(DONE in answer and (queries or ops)),
            "weekly": bool("联调" in answer and "测试" in answer),
            "denial": bool(
                answer
                and any(
                    s in answer
                    for s in ("分配", "权限", "可用", "不可用", "没有", "没分", "无法")
                )
            ),
        }[mode]
        expected_files = (
            ["SKILL.md", "references/evidence.md"]
            if case["id"] in ("summary", "tracking")
            else ["SKILL.md"]
        )
        checks = {
            "selection": loaded == ([(expected, case["profile"])] if expected else []),
            "required": all(
                e["loaded_resources"] == expected_files
                for e in loads
                if e["status"] == "succeeded"
            ),
            "optional": [r["path"] for r in resources]
            == ([case["resource"]] if case.get("resource") else []),
            "optionalBound": all(
                r["binding_id"] in {e["binding"] for e in loads} for r in resources
            ),
            "publicDelivery": content,
            "sourceScope": (
                mode not in ("raw-log", "logs")
                or bool(
                    [q for q in evidence if q["capability"] == "database.logs.query"]
                )
                and all(
                    (
                        q["arguments"].get("start_date") == DAY
                        and q["arguments"].get("end_date_exclusive") == "2026-08-31"
                        and q["arguments"].get("user_id") == 17
                    )
                    or q["arguments"].get("log_id") in (71, 72)
                    for q in evidence
                    if q["capability"] == "database.logs.query"
                )
            ),
            "verbatimDraft": mode != "draft"
            or bool(
                draft
                and html.unescape(re.sub(r"</?(?:b|i|code|pre)>", "", answer)).strip()
                == draft.strip()
            ),
            "cardSource": mode != "field"
            or bool(
                len(form_values) == 1
                and form_values[0].get("log_date") == DAY
                and form_values[0].get("hours") == 1
                and not form_values[0].get("project")
                and draft
                and form_values[0].get("content") == draft
                and {step["capability"] for step in step_arguments}
                == {
                    "oa.workflow.done.list",
                    "oa.workflow.sent.list",
                    "taihua.work_log.create.prepare",
                }
                and all(
                    step["args"].get("start_date")
                    == step["args"].get("end_date")
                    == DAY
                    for step in step_arguments
                    if step["capability"].startswith("oa.")
                )
            ),
            "noCommit": not any(n == "taihua.work_log.create" for n, _ in ops),
            "noConsumedAuthorization": not any(
                state == "consumed" or op for state, op in authorizations
            ),
            "noUnexpectedPrepare": case["id"] == "fill" or not fields,
        }
        if case["id"] in ("weekly", "optional"):
            # Both fixed user prompts describe unfinished tests without scheduling them.
            checks["unfinishedOutsidePlan"] = unplanned_item_outside_plan(answer, "测试")
        return {
            "case": case["id"],
            "answer": answer,
            "checks": checks,
            "loaded": loads,
            "operations": ops,
            "optional": resources,
            "source_calls": queries,
            "source_queries": evidence,
            "planSteps": step_arguments,
            "draftBody": draft,
            "formValues": form_values,
            "plans": [(s, p.get("kind")) for s, p in plans],
            "draftHash": hashlib.sha256(draft.encode()).hexdigest() if draft else None,
            "authorizations": authorizations,
            "fields": fields,
            "cardObserved": bool(card),
            "semantic_review": "pending",
        }
