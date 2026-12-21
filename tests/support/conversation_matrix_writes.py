"""Shared-task acceptance with real adapters, loopback cards and synthetic downstream IO.

Use tests/support/conversation_matrix.sh --six --writes on macOS. No private
card URL, credential, task identifier or business material is logged.
"""

import json
import re
import secrets
import time
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from unittest.mock import patch
from urllib.parse import urlparse
from uuid import uuid4

import httpx

from agentbridge.auth.action_card import TrustedActionApplication
from agentbridge.auth.card import TrustedAuthApplication
from agentbridge.auth.field_card import TrustedFieldApplication
from agentbridge.auth.flow import TrustedFlowApplication
from agentbridge.auth.server import create_auth_http_server, validate_auth_server_config
from agentbridge.core.central_service import CentralCapabilityService
from tests.authorization_fixtures import grant_permissions
from tests.support.business_draft_acceptance import (
    HTTP_ORIGIN,
    NetworkFreeHttpWorker,
    SyntheticTaihuaTransport,
)
from tests.support.conversation_matrix import change, select_host, view
from tests.support.conversation_matrix_fixture import VERSIONS, serve
from tests.support.conversation_matrix_gateway import ADAPTER, SDK
from tests.support.conversation_matrix_skills import ENDPOINTS, catalog, dispatch
from tests.support.full_business_acceptance import (
    FullOaPage,
    FullOaTransport,
    FullOaWorker,
)
from tests.support.interaction_acceptance import SyntheticBroker

PROFILES = {"oa-pending": ["single", "batch"], "oa-work-log": ["preview", "fill"]}
START = date(2026, 8, 30)


def isolated_service(*, home, trusted_card_base_url, **_):
    def deny_worker(*_args):
        raise AssertionError("No external workers allowed")

    return CentralCapabilityService(
        home=home,
        base_url=f"{HTTP_ORIGIN}/seeyon/",
        taihua_base_url=HTTP_ORIGIN,
        trusted_card_base_url=trusted_card_base_url,
        worker_factory=deny_worker,
    )


class HistoryPage(FullOaPage):
    """Synthetic history grids. OA approval verification uses its own independent reader."""

    def wait_for_function(self, script, *, arg, **kwargs):
        if arg == {"gridId": "listSent", "managerMethod": "getSentList"}:
            return
        return super().wait_for_function(script, arg=arg, **kwargs)

    def evaluate(self, script, argument=None):
        method = argument.get("managerMethod") if isinstance(argument, dict) else None
        if method not in {"getSentList", "getDoneList"}:
            return super().evaluate(script, argument)
        done = method == "getDoneList"
        filters = argument["filters"]
        start, end = filters["dealDate" if done else "createDate"].split("#")
        assert start == end and date.fromisoformat(start)
        assert argument["dateBasis"] == ("processed_at" if done else "initiated_at")
        assert argument["pageNumber"] == 1
        self.worker.transport.history.append((method, start))
        row = {
            "title": "合成联调验收" if done else "合成回归安排",
            "date": start,
            "date_basis": argument["dateBasis"],
            "affair_id": str(int(start.replace("-", "")) * 10 + int(done)),
            "category": "审批",
            "sender": "合成申请人",
        }
        return {"items": [row], "total": 1, "page": 1, "pages": 1, "size": argument["pageSize"]}


class HistoryWorker(FullOaWorker):
    def __init__(self, transport):
        super().__init__(transport)
        self.page = HistoryPage(self)


class PersonalTaihua(SyntheticTaihuaTransport):
    def request(self, method, url, **kwargs):
        response = super().request(method, url, **kwargs)
        if urlparse(url).path == "/api/users/principal":
            response["json"].update(username=self.owner, fullname=self.owner)
        return response


def card_server(service, port):
    fields = TrustedFieldApplication(submission_store=service.field_submissions)
    actions = TrustedActionApplication(authorization_store=service.write_authorizations)
    flow = TrustedFlowApplication(service=service, field_application=fields, action_application=actions)
    return create_auth_http_server(
        config=validate_auth_server_config(
            host="127.0.0.1",
            port=port,
            public_base_url=service.trusted_card_base_url,
            tls_cert=None,
            tls_key=None,
        ),
        application=TrustedAuthApplication(
            challenge_store=service.challenges, broker=SyntheticBroker(service.challenges)
        ),
        field_application=fields,
        action_application=actions,
        flow_application=flow,
    )


class WriteSuite:
    def __init__(self, stack, central, port):
        self.owner = central.subjects["a"]
        self.service = service = central.service
        # Drop both instance overrides installed by the read-only MCP fixture.
        del service.adapter.invoke_capability
        del service.adapter.probe_session
        self.oa = FullOaTransport(central.home / "synthetic-oa.json")
        self.oa.data["principal"] = self.owner
        self.oa.history = []
        self.taihua = PersonalTaihua(central.home / "synthetic-taihua.json")
        self.taihua.owner = self.owner
        service._worker_factories_by_system = {
            "oa": lambda *_: HistoryWorker(self.oa),
            "taihua": lambda *_: NetworkFreeHttpWorker(self.taihua),
        }
        session = service.sessions.get_or_create(
            user_subject=self.owner, system_id="taihua", expected_principal_ref=self.owner
        )
        service.sessions.activate(session["session_id"], observed_principal_ref=self.owner)
        service.session_states.save(
            session["session_id"],
            {
                "cookies": [],
                "http": {
                    "authorization": "Bearer " + secrets.token_urlsafe(),
                    "refresh_token": secrets.token_urlsafe(),
                },
            },
        )
        grant_permissions(
            service.user_grants,
            self.owner,
            [
                "oa.workflow.read",
                "oa.attendance_confirmation.approve",
                "oa.missed_punch.approve",
                "taihua.work_log.create",
            ],
        )
        key = "user:" + self.owner
        service.skills.save(
            key,
            {sid: {"profiles": profiles} for sid, profiles in PROFILES.items()},
            expected_revision=service.skills.config(key)["revision"],
            actor="fixture",
            reason="Isolated OA and Taihua shared task acceptance",
        )
        serve(stack, card_server(service, port))
        self.records = []

    def add_pending(self, count=1, *, profile="attendance_confirmation"):
        for _ in range(count):
            affair = str(8700001 + len(self.oa.data["affairs"]))
            self.oa.add_affair(affair, profile=profile)

    def check_catalog(self, users, models):
        assert not catalog(users["b"])["items"]
        items = {item["id"]: item for item in catalog(users["a"])["items"]}
        for sid, profiles in PROFILES.items():
            item = items[sid]
            assert item["assigned"] and all(item["profiles"][p]["available"] for p in profiles)
        print("Isolated write skills assigned to one subject")

    def effects(self):
        return len(self.oa.writes), self.taihua.write_calls

    def resumptions(self, task):
        with self.service.tasks._connect() as db:
            return sorted(
                row["state"]
                for row in db.execute(
                    "SELECT state FROM conversation_resumptions WHERE task_id=?", (task["taskId"],)
                )
            )

    def task_ids(self):
        return {row["task_id"] for row in self.service.tasks.list_tasks(user_subject=self.owner)}

    def check_turn(self, endpoint, prompt, kind, *, choice=None, original=None):
        """Both transports must return the same answer and publish the original task."""
        print(kind, endpoint, "status" if prompt.startswith("查看") else "continue" if original else "start")
        before = self.task_ids()
        if endpoint.endswith("-telegram"):
            # Cross-surface receipt order is not provable in the same platform second.
            time.sleep(1.02 - time.time() % 1)
        text, reply = dispatch(
            self.user, self.bots, endpoint, prompt, choice, replay=not original and endpoint.endswith("-web")
        )
        messages = view(self.user)["messages"]
        if original:
            # The transport accepts legacy locators, the transcript hides them.
            code = original["code"]
            text = text.removesuffix(" 原任务 " + code).removesuffix(" " + code)
            assert code not in messages[-2]["text"]
        for row, role, expected in zip(messages[-2:], ("user", "assistant"), (text, reply), strict=True):
            assert row["role"] == role and row["text"] == expected
            assert row["hostType"] + "-" + row["channel"] == endpoint
        shared = json.dumps(messages, ensure_ascii=False)
        assert all(
            marker not in shared
            for marker in (
                self.service.trusted_card_base_url,
                "/flow/",
                "authorizationId",
                "csrfToken",
                "合成联调验收",
                "合成回归安排",
                "合成核对意见",
            )
        )
        task = messages[-1]["task"]
        assert task["kind"] == kind and re.fullmatch(r"[A-F0-9]{8}", task["code"])
        assert "任务编号" not in reply and task["code"] not in reply and task["taskId"] not in reply
        after = self.task_ids()
        if original:
            assert all(task[k] == original[k] for k in ("taskId", "code", "kind", "title"))
            assert after == before
        else:
            assert after - before == {task["taskId"]}
            stored = self.service.tasks.get_task(task["taskId"], user_subject=self.owner)
            assert stored["agent_host"] == endpoint.split("-")[0]
            assert stored["origin_endpoint_id"] == self.ends[endpoint]
        if kind != "query":
            sid = "oa-pending" if kind in ("single", "batch") else "oa-work-log"
            binding = self.service.skills.for_task(self.owner, task["taskId"])
            assert binding["skill_id"] == sid and binding["profile"] == kind
            assert messages[-1]["skill"]["content_hash"] == binding["snapshot"]["content_hash"]
        return task

    def cancel_card(self, endpoint, task):
        """Ask through either surface and consume only the Workspace challenge."""
        before = self.effects()
        issued = self.check_turn(endpoint, "取消原任务 " + task["code"], task["kind"], original=task)
        assert issued["status"] == "waiting_user"
        current = view(self.user)
        message = current["messages"][-1]
        body = dict(action="taskCancel", conversationId=current["activeId"],
                    expectedRevision=current["revision"], ticket=message["seq"] // 2, confirm=True,
                    proof=message["cancelConfirmation"]["proof"])
        assert self.user.post("/api/conversations", json=body).raise_for_status().json() == {"canceled": True}
        assert self.user.post("/api/conversations", json=body).status_code == 409
        final = view(self.user)["messages"][-1]
        assert final["task"]["taskId"] == task["taskId"] and final["task"]["status"] == "canceled"
        assert not final.get("cancelConfirmation") and self.effects() == before
        return final["task"]

    @contextmanager
    def draft(self, task):
        """Open only the owner-projected link and use the real HTTP draft endpoints."""
        route = "/api/tasks/" + task["taskId"]
        assert self.other.get(route).status_code in {403, 404}
        detail = self.user.get(route).raise_for_status().json()
        assert detail["task"]["task_id"] == task["taskId"]
        interaction = detail["interaction"]
        assert interaction["state"] == "pending" and interaction["taskId"] == task["taskId"]
        url = interaction["presentation"]["url"]
        origin = self.service.trusted_card_base_url
        assert url.startswith(origin + "/flow/input/")
        with httpx.Client(trust_env=False, timeout=30) as card:
            page = card.get(url).raise_for_status()
            assert "mountBusinessDraft" in page.text
            card.headers.update(
                {"Origin": origin, "X-AgentBridge-Draft-Token": card.cookies["agentbridge_csrf"]}
            )
            state = card.get(url + "/draft/state").raise_for_status().json()
            yield card, url, state

    def authorize(self, task, day, before):
        with self.draft(task) as (card, url, state):
            def submit(action, **fields):
                response = card.post(
                    url + "/draft/" + action, json={"expectedRevision": state["revision"], **fields}
                )
                return response.raise_for_status().json()

            if day:
                values = state["values"]
                assert values["log_date"] == day and float(values["hours"]) == 1
                assert all(t in values["content"] for t in ("合成联调验收", "合成回归安排"))
                values = {**values, "project": "合成验收项目"}
            else:
                assert state["ui"]["reviewKind"] == "attendance_confirmation"
                values = {"opinion": "合成核对意见"}
            state = submit("values", values=values)
            state = submit("preview")
            assert "approve" in state["allowedActions"] and self.effects() == before
            args = {"requestKey": uuid4().hex, "previewId": state["preview"]["previewId"]}
            receipt = submit("approve", **args)["receipt"]
            assert submit("approve", **args)["receipt"] == receipt
            return receipt["authorizationId"]

    def verify(self, task, auth_id, before, day, unknown):
        oa, logs = before
        assert self.effects() == (oa + int(not day), logs + int(bool(day)))
        auth = self.service.write_authorizations.get(auth_id)
        assert auth["state"] == "consumed" and auth["user_subject"] == self.owner
        operation = self.service.operations.get(auth["commit_operation_id"])
        assert operation["status"] == ("unknown" if unknown else "succeeded")
        verification = (operation["result"] or {}).get("verification") or {}
        if day:
            assert operation["capability_name"] == "taihua.work_log.create"
            record = self.taihua.data["records"][-1]
            assert record["logDate"] == day and float(record["hours"]) == 1 and record["projectId"] == 901
            plan = self.service.task_plans.get_for_task(
                parent_task_id=task["taskId"], user_subject=self.owner
            )
            assert plan["commit_operation_id"] == operation["operation_id"]
            if not unknown:
                assert plan["effect_outcome"] == "write_verified"
                assert verification == {"method": "GET /api/work-logs/range", "matched": True}
        else:
            assert operation["capability_name"] == "oa.attendance_confirmation.confirm"
            assert self.oa.writes[-1]["affair_id"] == str(8700001 + oa)
            assert self.oa.data["affairs"][self.oa.writes[-1]["affair_id"]]["processed"]
            assert all(
                verification[k] for k in ("confirmed", "done_identity_confirmed", "pending_absence_confirmed")
            )
        return verification.get("method")

    def exercise(self, index, kind, *, unknown=False):
        """Rotate start and resume roles across all six entry points."""
        chain = ENDPOINTS[index:] + ENDPOINTS[:index]
        origin, unconfirmed, replay = chain[0], chain[1], chain[-2]
        self.create("合成考勤" if kind != "fill" else "合成工作日志")
        before = self.effects()
        day = None
        if kind == "fill":
            day = (START + timedelta(days=index if not unknown else 6)).isoformat()
            prompt = f"把我在 {day} 的 OA 已办和已发填成 1 小时工作日志，先给我填写卡核对，不提交。"
            sid = "oa-work-log"
        else:
            self.add_pending(2 if kind == "batch" else 1)
            query = self.check_turn(chain[-1], "查询我的 OA 待办", "query")
            assert query["status"] == "succeeded"
            prompt = "办理第 1、2 项待办" if kind == "batch" else "办理第 1 项待办"
            sid = "oa-pending"
        choice = None
        if index in (1, 2):
            version = self.service.skills.current(sid)["manifest"]["version"]
            choice = {"skill_id": sid, "profile": kind, "version": version}
        task = self.check_turn(origin, prompt, kind, choice=choice)
        if day:
            assert sorted(self.oa.history[-2:]) == [("getDoneList", day), ("getSentList", day)]
        assert task["status"] == "waiting_user"
        code = task["code"]
        resume = "继续原任务 " + code
        waiting = self.check_turn(unconfirmed, "继续原任务", kind, original=task)
        assert waiting["status"] == "waiting_user" and self.effects() == before
        count = 2 if kind == "batch" else 1
        for i in range(count):
            before = self.effects()
            if unknown:
                self.taihua.arm("lost_write_reply")
            auth_id = self.authorize(task, day, before)
            # Even with an approved interaction, a lookup is not a resume request.
            observed = self.check_turn(chain[2], "查看原任务 " + code, kind, original=task)
            assert observed["status"] in {"active", "waiting_user", "running"} and self.effects() == before
            assert self.resumptions(task) == ["observed"] * i + ["queued"]
            dest = chain[-1 - i]
            result = self.check_turn(dest, resume, kind, original=task)
            status = "outcome_unknown" if unknown else "succeeded" if i + 1 == count else "waiting_user"
            assert result["status"] == status
            assert self.resumptions(task) == ["observed"] * (i + 1)
            method = self.verify(task, auth_id, before, day, unknown)
            self.records.append(
                {
                    "kind": kind,
                    "item": i + 1,
                    "start": origin,
                    "beforeAuthorization": unconfirmed,
                    "statusOnly": chain[2],
                    "continue": dest,
                    "verification": method,
                    "status": status,
                    "explicit": bool(choice),
                }
            )
        # A second, independently delivered message on a different host may only
        # observe the original terminal task, even after a lost write response.
        after = self.effects()
        assert (
            self.check_turn(chain[-3] if kind == "batch" else replay, resume, kind, original=task)["status"]
            == status
        )
        assert self.effects() == after and self.resumptions(task) == ["observed"] * count
        if unknown:
            self.taihua.arm(None)
        if day and (not index or unknown):
            tasks = self.task_ids()
            _, blocked = dispatch(self.user, self.bots, unconfirmed, prompt)
            assert "未重复发起" in blocked
            assert self.task_ids() == tasks and self.effects() == after

    def preview(self):
        self.create("仅预览与会话边界")
        before = self.effects()
        prompt = "请将 2026-08-30 的 OA 已办和已发整理成工作日志草稿，仅预览。"
        task = self.check_turn("openclaw-telegram", prompt, "preview")
        plan = self.service.task_plans.get_for_task(parent_task_id=task["taskId"], user_subject=self.owner)
        assert plan["effect_outcome"] == "preview_ready"
        assert not plan["commit_operation_id"] and task["status"] == "succeeded"
        message = "继续原任务 " + task["code"]
        assert self.check_turn("pi-web", message, "preview", original=task)["status"] == "succeeded"
        self.create("新会话")
        tasks = self.task_ids()
        _, reply = dispatch(self.user, self.bots, "nanobot-telegram", message)
        assert not view(self.user)["messages"][-1].get("task") and task["code"] not in reply
        assert tasks == self.task_ids() and before == self.effects()

    def natural(self):
        """Only local synthetic data. Check the six routes before any authorization."""
        before = self.effects()
        self.create("合成跨端续办")
        self.add_pending(2)
        query = self.check_turn("openclaw-web", "查询我的 OA 待办", "query")
        self.check_turn("pi-telegram", "查看第二条详情", "query", original=query)
        oa = self.check_turn("nanobot-web", "办理这条", "single")
        assert oa["canCancel"] and oa["status"] == "waiting_user"
        self.check_turn("openclaw-telegram", "继续刚才的办理", "single", original=oa)
        canceled = self.cancel_card("pi-web", oa)
        assert canceled["status"] == "canceled" and not canceled["canRestore"]
        canceled = self.check_turn("nanobot-telegram", "恢复原任务 " + oa["code"], "single", original=oa)
        assert canceled["status"] == "canceled"

        # Give just the test input a short lifetime. No clock or store edits.
        store = self.service.field_submissions
        create_input = store.create

        def short_input(**kwargs):
            return create_input(**{**kwargs, "ttl_seconds": 30})

        with patch.object(store, "create", short_input):
            task = self.check_turn(
                "nanobot-telegram",
                "把我在 2026-08-27 的 OA 已办和已发填成 1 小时工作日志，先给我填写卡核对，不提交。",
                "fill",
            )
        assert task["canModify"]
        time.sleep(30.2)
        expired = self.check_turn("openclaw-web", "查看详情", "fill", original=task)
        assert expired["status"] == "expired" and expired["canRestore"]
        restored = self.check_turn("pi-telegram", "恢复原任务", "fill", original=task)
        assert restored["canModify"] and restored["cardRevision"] != task["cardRevision"]
        self.check_turn("nanobot-web", "修改刚才的日志", "fill", original=task)
        edited = self.check_turn("openclaw-telegram", "换成两个小时", "fill", original=task)
        assert edited["canModify"] and edited["cardRevision"] != restored["cardRevision"]
        self.check_turn("pi-web", "继续刚才的日志", "fill", original=task)
        assert self.effects() == before
        assert not self.resumptions(task) and not self.resumptions(oa)

    def opinion(self):
        """Read the same trusted card from a different host after each chat edit."""
        before = self.effects()
        self.create("合成补签意见")
        self.add_pending(profile="missed_punch")
        query = self.check_turn("openclaw-web", "查询我的 OA 待办", "query")
        assert query["status"] == "succeeded"
        listing = view(self.user)["messages"][-1]["text"]
        (number,) = re.findall(r"^第 (\d+) 项\s+.*补签申请单", listing, re.MULTILINE)
        task = self.check_turn("nanobot-web", f"办理第{number}条", "single")
        assert task["status"] == "waiting_user" and task["canCancel"]
        self.check_turn("pi-web", "看一下具体内容", "single", original=task)
        assert "补签" in view(self.user)["messages"][-1]["text"]

        def memory(operation="list", **params):
            current = view(self.user)
            body = {"action":"memory", "operation":operation, "expectedRevision":current["revision"],
                    "conversationId":current["activeId"]}
            if operation != "list":
                body.update(memoryRevision=memory()["revision"], requestId=secrets.token_hex(16), data=params)
            return self.user.post("/api/conversations", json=body).raise_for_status().json()

        memory("settings",reading=True,writing=True)
        memory("save",scope="conversation",field="layout",value="points",days=1,audience="both")
        # Leave the initial card unopened until the original draft has been written.
        versions = []
        for endpoint, prompt, viewer in (
            ("openclaw-telegram", "按我的习惯拟一版，提醒核对时间", "pi"),
            ("nanobot-telegram", "改得简短一点", "openclaw"),
            ("nanobot-web", "保留时间，改得正式些", "pi"),
            ("pi-telegram", "继续刚才的办理", "nanobot"),
        ):
            result = self.check_turn(endpoint, prompt, "single", original=task)
            assert result["hostType"] == "nanobot" and result["status"] == "waiting_user"
            if endpoint != "pi-telegram":
                assert view(self.user)["messages"][-1]["text"].startswith("审批意见草稿已带入原核对卡")
            select_host(self.user, viewer)
            with self.draft(task) as (_, _, state):
                assert state["ui"]["reviewKind"] == "missed_punch"
                assert state["state"] == "editing" and state["preview"] is state["receipt"] is None
                opinion = state["values"]["opinion"]
                assert all(t in opinion for t in ("2026-07-23 13:30", "17:30"))
                basis = state["ui"]["opinionBasis"]
                assert basis["revision"] == state["revision"] and basis["layout"] == "分点" and basis["personalized"]
                assert basis["style"] == ("标准", "精简", "正式", "正式")[len(versions)]
                assert all(fact["value"] in opinion and fact["sources"] for fact in basis["facts"])
                versions.append((state["draftId"], state["revision"], opinion))
            assert self.effects() == before and not self.resumptions(task)

        memory("settings", reading=False, writing=False)
        initial, revised, formal, resumed = versions
        assert formal[0] == revised[0] and formal[1] == revised[1] + 1 and "逐项复核" in formal[2]
        assert initial[0] == revised[0] and initial[1] + 1 == revised[1]
        assert len(revised[2]) < len(initial[2]) and formal == resumed
        shared = json.dumps(view(self.user)["messages"], ensure_ascii=False)
        for private in ("合成原始正文", "2026-07-23", "忘记打卡", initial[2], revised[2], formal[2]):
            assert private not in shared
        with self.service.tasks._connect() as db:
            rows = db.execute(
                """SELECT f.state, f.submitted_at, f.consumed_at FROM field_submissions f
                   JOIN task_operations o ON f.create_operation_id=o.operation_id
                   WHERE o.task_id=? AND f.user_subject=?""",
                (task["taskId"], self.owner),
            ).fetchall()
            assert [tuple(row) for row in rows] == [("pending", None, None)]

    def create(self, title):
        change(self.user, view(self.user), "create", title=title, endpointIds=list(self.ends.values()))

    def run(self, users, bots, models, labels, *, cross=False):
        self.user, self.other, self.bots = users["a"], users["b"], bots
        self.ends = {e["hostType"] + "-" + e["channel"]: e["id"] for e in view(self.user)["endpoints"]}
        assert set(self.ends) == set(labels) == set(ENDPOINTS)
        calls = {name: len(model.calls) for name, model in models.items()}
        directed=[]
        if cross:
            from tests.support.conversation_matrix_cross import run_logs, run_opinions
            log_pairs=run_logs(self,labels)
            directed=run_opinions(self, labels)
        self.preview()
        for i in range(len(ENDPOINTS)):
            self.exercise(i, "single")
            self.exercise(i, "fill")
        self.exercise(1, "batch")
        self.exercise(2, "fill", unknown=True)
        self.natural()
        self.opinion()
        assert self.effects() == (8, 7) and len(self.records) == 15
        assert not view(self.other)["messages"]
        assert calls == {name: len(model.calls) for name, model in models.items()}
        with self.service.tasks._connect() as db:
            for table in ("business_draft_decisions", "write_authorizations"):
                assert db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] == len(self.records)
        report = Path("output/context-isolation-lab/conversation-matrix-writes/results.json")
        report.parent.mkdir(parents=True, exist_ok=True)
        result = {
            "transport": "loopback only, synthetic model, Telegram Bot API, OA DOM and Taihua HTTP",
            "sdk": {"pi": "1.6.0", "nanobot": "0.4.2", "openclaw": SDK},
            "adapters": {**VERSIONS, "openclaw": ADAPTER},
            "versionSource": "working-tree",
            "endpoints": list(ENDPOINTS),
            "directedOriginals":directed,
            "directedLogs":log_pairs if cross else [],
            "decisions": self.records,
            "oaSubmissions": len(self.oa.writes),
            "taihuaSubmissions": self.taihua.write_calls,
            "unconfirmedSubmissions": 0,
            "duplicateSubmissions": 0,
            "sharedModelCalls": 0,
            "previewOnly": True,
            "naturalReferencesAndCardRecovery": True,
            "materialOpinionOnOriginalCard": True,
            "wrongConversationBlocked": True,
            "wrongAccountBlocked": True,
        }
        with NamedTemporaryFile("w", dir=report.parent, delete=False) as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        Path(stream.name).replace(report)
        print(report)
