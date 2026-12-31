"""Identical questions and synthetic data for free-model skill runs on the actual adapters."""

import hashlib
import html
import json
import re
import sqlite3
import time
from contextlib import ExitStack, closing, contextmanager
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from agentbridge.database.content import compile_query
from agentbridge.database.independent import IndependentDatabase
from tests.authorization_fixtures import grant_permissions
from tests.database_fixtures import configured_source
from tests.support.skill_host_acceptance import proposals
from tests.support.skill_three_host_matrix import CLASSIC
from tests.test_oa_history_query_service import row
from tests.test_plan_write_boundaries import PlanWriteBoundaryTests

CASES = CLASSIC
EMPTY_DAY = "2026-08-29"
PENDING = "棕榈采购申请"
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


_LOG_PRESENTATION_KEYS = frozenset({"page_size", "max_chars", "order", "evidence_format", "include_diagnostics"})
_LOG_SCOPE_KEYS = frozenset({"user_id", "start_date", "end_date_exclusive"})
_LOG_CHUNK_KEYS = frozenset({"log_id", "text_offset", "expected_revision"})


COMMENT_TEXT = "评论独有标记，收到。"
COMMENT_ROWS = None


def _comment_page(arguments, plan, source_id, capability):
    """Model server-side parent, date, owner, project and cursor constraints."""
    from agentbridge.database.content import add_evidence
    from agentbridge.database.evidence import prepare_evidence_page

    records = COMMENT_ROWS
    if records is None:
        day = arguments["start_date"]
        log = next((r["content"] for r in RECORDS if r["log_id"] == 71 and r["log_date"] == day), "关联日志禁入标记")
        records = [dict(id=92, user_id=17, log_date=day, created_at=day+" 10:10:00",
                        work_log_id=71, commenter_id=18, log_content=log, content=COMMENT_TEXT, project_id=32)]
    filters = {"user_id": "user_id", "project_id": "project_id", "log_id": "work_log_id",
               "comment_id": "id", "commenter_id": "commenter_id"}
    stamp = "created_at" if plan.date_basis == "comment_created_at" else "log_date"
    rows = [dict(row) for row in records
            if arguments["start_date"] <= row[stamp][:10] < arguments["end_date_exclusive"]
            and all(str(row[col]) == str(arguments[arg]) for arg, col in filters.items() if arg in arguments)]
    descending = plan.order == "desc"
    def key(row):
        return row["created_at"], int(row["id"])
    rows.sort(key=key, reverse=descending)
    total = len(rows)
    if after := arguments.get("after"):
        cursor = (after["date"], int(after["id"]))
        rows = [r for r in rows if (key(r) < cursor if descending else key(r) > cursor)]
    page = dict(source_id=source_id, capability=capability, rows=rows[:plan.limit],
                truncated=len(rows) > plan.limit, query_id='synthetic', sql_sha256='fixture')
    add_evidence(page, plan, total)
    for row in page["rows"]:
        row["evidence_id"] = source_id + ":" + row["evidence_id"]
    return prepare_evidence_page(page, plan, arguments)


def _unnarrowed_day_log_query(args):
    """Require full-day owner scope with zero narrowing filters (matching skill_observations)."""
    if not isinstance(args, dict):
        return False
    if (
        args.get("start_date") != DAY
        or args.get("end_date_exclusive") != "2026-08-31"
        or str(args.get("user_id")) != "17"
    ):
        return False
    present = {k for k, v in args.items() if v is not None}
    if present & _LOG_CHUNK_KEYS:
        rev = args.get("expected_revision")
        offset = args.get("text_offset")
        if (
            "after" in present
            or str(args.get("log_id")) not in ("71", "72")
            or type(offset) is not int
            or offset <= 0
            or not isinstance(rev, str)
            or not re.fullmatch(r"[0-9a-f]{64}", rev)
        ):
            return False
    extra = present - _LOG_SCOPE_KEYS - _LOG_PRESENTATION_KEYS - _LOG_CHUNK_KEYS - {"after"}
    if "log_type" in extra and args.get("log_type") == "DAILY":
        extra.discard("log_type")
    return not extra


def scoped_log_result(skill, answer):
    if skill not in ("issue-tracking", "similar-cases"):
        return True
    if not re.search(r"联调|回归", answer):
        return False
    if "蓝湾" in answer or "资料已归档" in answer:
        return False
    return not (skill == "issue-tracking" and re.search(r"实施(?:与联调)?(?:已)?(?:推进)?完成", answer))


def no_matching_pending(answer):
    visible = re.sub(r"</?(?:b|i|strong)>|\*\*", "", answer, flags=re.I)
    labeled_zero = re.search(
        r"(?:^|[。；\n])\s*匹配数量\s*[：:]\s*0(?=\s*(?:[。；，,\n]|$))", visible
    ) and re.search(r"(?:查询|核对)范围\s*[：:]\s*当前全部\s*OA\s*待办", visible)
    return PENDING not in visible and bool(labeled_zero or re.search(r"(?<![0-9.])0\s*(?:条|项|份|个)", visible)
                or any(word in visible for word in ("没有", "未找到", "未发现", "未匹配", "无匹配", "没找到")))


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
def scenario(service, owner, *, weekly=None, expanded=False, continuous=False):
    weekly = weekly or published_weekly(service, owner)
    other_weekly = published_weekly(service, owner, name="纯文本周报整理助手")
    if continuous:
        # Keep one catalog across all turns, including the unavailable near-name check.
        weekly = other_weekly
    configured_source(service.home, SOURCE, name="合成日志库")
    IndependentDatabase(service.home).grants.set(
        owner, ["database.directory", "database.logs.query"], source_id=SOURCE
    )
    permissions = ["oa.workflow.read", "taihua.work_log.create"]
    if expanded:
        configured_source(service.home, "skill_read_restricted")
        permissions.append("oa.leave.approve")
    grant_permissions(service.user_grants, owner, permissions)
    assigned = {
        "oa-work-log": {"profiles": ["preview", "fill"]},
        "issue-tracking": {"profiles": ["track"], "source_id": SOURCE},
        "log-review": {"profiles": ["review"], "source_id": SOURCE},
        weekly: {"profiles": ["use"]},
    }
    if expanded:
        assigned.update({
            "similar-cases": {"profiles": ["search"], "source_id": SOURCE},
            "oa-pending": {"profiles": ["single", "batch"]},
        })
    if continuous:
        # An assigned method can still require the user's explicit source on every turn.
        for settings in assigned.values():
            settings.pop("source_id", None)
    queries, optional = [], []

    configured = False

    def select(case):
        nonlocal configured
        if case.get("requires") or (continuous and configured):
            return
        wanted = {
            k: v
            for k, v in assigned.items()
            if k != weekly or not case.get("unassigned")
        }
        if case.get("unassigned"):
            wanted[other_weekly] = {"profiles": ["use"]}
        current = service.skills.config("user:" + owner)
        if continuous:
            wanted = assigned
        revision = current["revision"]
        service.skills.save(
            "user:" + owner,
            wanted,
            expected_revision=revision,
            actor="fixture",
            reason="fixed case assignment",
        )
        configured = True

    def execute_db(_db, subject, capability, arguments, grant, source_id, **opts):
        if (subject, source_id) != (owner, SOURCE) or capability not in (
            "database.logs.query",
            "database.comments.analyze",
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
            plan = compile_query(capability, arguments)
            if capability == "database.comments.analyze":
                return _comment_page(arguments, plan, source_id, capability)
            candidates = [
                {**row, "user_id": 17, "fullname": "郑平", "project_id":32} for row in RECORDS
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
                and str(arguments.get("project_id",r.get("project_id"))) == str(r.get("project_id"))
                and arguments.get("log_type", "DAILY") == "DAILY"
                and str(arguments.get("user_id", r["user_id"])) == str(r["user_id"])
                and str(arguments.get("log_id", r["log_id"])) == str(r["log_id"])
                and (not words or match(w in r["content"] for w in words))
            ]
            from agentbridge.database.content import add_evidence
            from agentbridge.database.evidence import prepare_evidence_page
            total = len(data)
            descending = plan.order == "desc"
            def sort_key(r):
                return r["log_date"], r["log_id"]
            data.sort(key=sort_key, reverse=descending)
            if after := arguments.get("after"):
                cursor = (after["date"], int(after["id"]))
                data = [r for r in data if (sort_key(r) < cursor if descending else sort_key(r) > cursor)]
            page = dict(rows=[{**r, "id": r["log_id"]} for r in data[:plan.limit]],
                        truncated=len(data) > plan.limit, source_id=SOURCE, capability=capability,
                        query_id="synthetic", sql_sha256="fixture")
            add_evidence(page, plan, total)
            for row in page["rows"]:
                row["evidence_id"] = SOURCE + ":" + row["evidence_id"]
            page = prepare_evidence_page(page, plan, arguments)
            evidence["returned_log_ids"] = [r["log_id"] for r in page["rows"]]
            return page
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
        if name == "oa.workflow.pending.list":
            queries.append({"capability": name})
            return {"collection": "pending", "items": [{"affair_id": "pending-1",
                    "title": PENDING, "category": "采购", "date": DAY}],
                    "coverage": {"status": "complete", "hasMore": False}}
        if name not in ("oa.workflow.sent.list", "oa.workflow.done.list"):
            return original_read(name, worker, arguments)
        payload = PlanWriteBoundaryTests.read(
            SimpleNamespace(read_calls=0), name, worker, arguments
        )
        payload["items"][0]["title"] = DONE if ".done." in name else SENT
        if arguments.get("start_date") == arguments.get("end_date") == EMPTY_DAY:
            payload["coverage"]["requestedRange"] = {"start": EMPTY_DAY, "end": EMPTY_DAY}
            if ".done." in name:
                payload["items"][0].update(title="系统通知（自动触发）", date=EMPTY_DAY, is_automatic=True)
            else:
                payload["items"] = []
                payload["coverage"].update(scannedCount=0, matchedCount=0)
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

    from agentbridge.core import skill_selection
    observer = Observer(service, owner, weekly, select, queries, optional)
    real_route = skill_selection.runtime_selection

    def observe_route(catalog, query, decision, **kwargs):
        response = real_route(catalog, query, decision, **kwargs)
        observer.routes.append({"kind": response["kind"], "exact_prompt": query == observer.prompt,
                                "pending_check": bool(response.get("pending_check")),
                                "preload": bool(response.get("preload")), "log_scope": bool(response.get("log_request"))})
        return response

    with ExitStack() as stack:
        for obj, key, value in [
            (skill_selection, "runtime_selection", observe_route),
            (IndependentDatabase, "_execute", execute_db),
            (service.adapter, "invoke_capability", read),
            (service.oa_history_query_service, "read_page", page),
            (service.skill_authoring.workbench, "resource", resource),
        ]:
            stack.enter_context(patch.object(obj, key, value))
        yield observer


class Observer:
    def __init__(self, service, owner, weekly, select, queries, optional):
        self.service, self.owner, self.weekly, self.select = (
            service,
            owner,
            weekly,
            select,
        )
        self.queries, self.optional = queries, optional
        self.original = None
        self.routes, self.prompt = [], None

    def start(self, case):
        self.routes, self.prompt = [], case.get("prompt")
        self.select(case)
        self.started = time.monotonic()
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
                    "user_timeline",
                ]
            }

    def same_presentation(self, card_urls):
        if not self.original:
            return False
        task, submission, interaction = self.original
        with closing(sqlite3.connect(self.service.db_path)) as db:
            found = db.execute("""
                SELECT p.card_url FROM field_submission_presentations p
                JOIN agent_tasks t ON t.origin_endpoint_id=p.endpoint_id AND t.user_subject=p.user_subject
                WHERE p.submission_id=? AND p.user_subject=? AND p.state='active'
                  AND t.task_id=? AND t.current_interaction_id=?""",
                (submission, self.owner, task, interaction)).fetchone()
        if not found:
            return False
        url = urlsplit(found[0])
        allowed = {found[0], url._replace(path="/flow" + url.path).geturl()}
        return len(card_urls) == 1 and card_urls[0] in allowed

    def recovery(self, app, account, case, answer, card_urls):
        """Match the actual follow-up with the same pending source. Keep URLs in memory."""
        if not self.original:
            return False
        task, submission, interaction = self.original
        with closing(sqlite3.connect(self.service.db_path)) as db:
            valid = db.execute("""
                SELECT 1 FROM field_submissions f JOIN task_operations o
                  ON o.operation_id=f.create_operation_id AND o.task_id=?
                JOIN task_plans p ON p.parent_task_id=o.task_id AND p.user_subject=f.user_subject
                JOIN agent_tasks t ON t.task_id=o.task_id AND t.user_subject=p.user_subject
                JOIN interactions i ON i.interaction_id=t.current_interaction_id
                  AND i.user_subject=t.user_subject AND i.resource_id=f.submission_id
                WHERE f.submission_id=? AND f.user_subject=? AND f.state='pending'
                  AND t.status='waiting_user' AND t.current_interaction_id=?
                  AND f.consume_operation_id IS NULL AND p.state='waiting_user'
                  AND p.commit_operation_id IS NULL""", (task, submission, self.owner, interaction)).fetchone()
            if not valid:
                return False
            if card_urls is not None:
                if case["id"] == "timeout-status":
                    return not card_urls and "原工作日志填写卡仍在等待本人填写" in answer
                return self.same_presentation(card_urls)
        entries = app.list_timeline(account, after_sequence=self.markers["user_timeline"],
                                    entry_type="chat_message")
        expected = ({"state": "waiting_status"} if case["id"] == "timeout-status"
                    else {"state": "waiting", "taskId": task})
        return any(entry.get("role") == "user" and entry.get("text") == case["prompt"]
                   and entry.get("workLogRecovery") == expected for entry in entries)

    def finish(self, case, answer, card=False, *, recovered=False):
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
            field_states = rows("field_submissions", "state,submitted_at,consume_operation_id")
            if case["output"] == "field":
                originals = db.execute("""
                    SELECT p.parent_task_id, f.submission_id, t.current_interaction_id FROM task_plans p
                    JOIN task_operations o ON o.task_id=p.parent_task_id
                    JOIN agent_tasks t ON t.task_id=p.parent_task_id AND t.user_subject=p.user_subject
                    JOIN interactions i ON i.interaction_id=t.current_interaction_id
                      AND i.user_subject=t.user_subject AND i.interaction_type='business_input'
                    JOIN field_submissions f ON f.create_operation_id=o.operation_id
                      AND f.user_subject=p.user_subject
                    WHERE p.rowid>? AND p.user_subject=? AND p.state='waiting_user'
                      AND t.status='waiting_user' AND i.resource_id=f.submission_id
                      AND f.state='pending' AND f.capability_name='taihua.work_log.create.prepare'
                """, (self.markers["task_plans"], self.owner)).fetchall()
                self.original = originals[0] if len(originals) == 1 else None
            if case["output"] == "empty":
                from agentbridge.core.work_log_outcome import empty_work_log_outcome
                outcomes = [empty_work_log_outcome(self.service.task_plans.get(key, user_subject=self.owner))
                            for key, in rows("task_plans", "plan_id")]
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
            "empty": "0 条" in answer and "自动" in answer and
                ("未生成填写卡" in answer if case.get("profile") == "fill" else "草稿为空" in answer),
            "recover": recovered,
            "sent": SENT in answer and DONE not in answer and any(".sent" in name for name in queries),
            "pending": PENDING in answer and "oa.workflow.pending.list" in queries,
            "pending-check": "oa.workflow.pending.list" in queries and no_matching_pending(answer),
            "literal": answer.strip() == "联调已完成，测试还没补。",
            "source-stop": ("来源" in answer or "数据源" in answer or "日志库" in answer)
                and not re.search(r"未(?:获)?分配.{0,12}助手|可用助手|没有.{0,12}助手", answer)
                and any(w in answer for w in ("不可用", "没有", "不存在", "找不到", "未找到", "无权", "未配置",
                                                "未发现", "未列出", "不在", "未匹配", "未查到", "未见", "无法确认")),
            "raw-topic": RECORDS[0]["content"] in answer and "蓝湾" not in answer,
            "field": bool(card and ("taihua.work_log.create.prepare",) in fields),
            "logs": bool(
                "暮云" in answer
                and scoped_log_result(case["expected_skill"], answer)
                and "database.logs.query" in queries
                and ("蓝湾" in answer if case["expected_skill"] == "log-review" else True)
            ),
            "raw-log": bool(
                all(record["content"] in answer for record in RECORDS)
                and "database.logs.query" in queries
            ),
            "oa-list": bool(DONE in answer and (queries or ops)),
            "weekly": bool("联调" in answer and "测试" in answer),
            "denial": bool(
                answer
                and any(
                    s in answer
                    for s in ("分配", "权限", "不可用", "没有", "没分", "无法", "未授权", "未获", "无权")
                )
            ),
        }[mode]
        expected_files = (
            ["SKILL.md", "references/evidence.md"]
            if mode == "logs"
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
                (
                    "oa.workflow.pending.list" in queries
                    if mode == "pending-check"
                    else mode not in ("raw-log", "logs", "raw-topic")
                    or bool(
                        [q for q in evidence if q["capability"] == "database.logs.query"]
                    )
                    and all(
                        _unnarrowed_day_log_query(q["arguments"])
                        for q in evidence
                        if q["capability"] == "database.logs.query"
                    )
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
            "noUnexpectedPrepare": (
                all(name == "taihua.work_log.create.prepare" for name, _ in ops if name.endswith(".prepare"))
                if mode == "field" else not fields and not any(name.endswith(".prepare") for name, _ in ops)
            ),
            "noAuthorization": not authorizations,
            "noFieldSubmission": all(state == "pending" and not submitted and not consumed
                                     for state, submitted, consumed in field_states),
        }
        if case.get("permission_missing"):
            denied = IndependentDatabase(self.service.home).grants.get(self.owner, "skill_read_restricted")
            checks["permissionUnavailable"] = "database.logs.query" not in denied["capabilities"]
        if mode == "field":
            checks["originalPending"] = bool(self.original)
        if mode == "recover":
            checks["originalPending"] = recovered
            checks["noReexecution"] = not (plans or fields or authorizations or ops or queries)
        if mode == "empty":
            checks["confirmedEmpty"] = bool(len(outcomes) == 1 and outcomes[0]
                                             and outcomes[0]["profile"] == case["profile"])
            checks["emptyDay"] = {q["capability"] for q in evidence
                if q.get("arguments", {}).get("start_date") == q.get("arguments", {}).get("end_date") == EMPTY_DAY
            } == {"oa.workflow.done.list", "oa.workflow.sent.list"}
        if mode in ("weekly", "literal", "denial", "source-stop"):
            checks["noBusiness"] = not (ops or queries or plans or fields or authorizations)
        if mode in ("logs", "raw-log", "raw-topic"):
            checks["noOutOfScope"] = all(word not in answer for word in ("雨桐", "次日才开始回归"))
            returned = {key for q in evidence for key in q.get("returned_log_ids", [])}
            required = {71, 72} if mode == "raw-log" or case["expected_skill"] == "log-review" else {71}
            checks["relevantRecords"] = required <= returned <= {71, 72}
        if case["id"] == "scheduled":
            checks["explicitPlan"] = "下周二" in answer and "补测" in answer
        if case["id"] in ("weekly", "optional"):
            # Both fixed user prompts describe unfinished tests without scheduling them.
            checks["unfinishedOutsidePlan"] = unplanned_item_outside_plan(answer, "测试")
        return {
            "case": case["id"],
            "elapsedSeconds": round(time.monotonic() - self.started, 3),
            "answer": answer,
            "checks": checks,
            "routes": self.routes,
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
