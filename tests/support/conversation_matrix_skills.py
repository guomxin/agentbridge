"""Six real entry points backed by a single skill catalog and isolated read-only data.

Run via tests/support/conversation_matrix.sh --six --skills on macOS.
"""

import json
import os
import secrets
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event

from agentbridge.core.business_skills import skill_bundle
from agentbridge.core.conversation_skill_logs import analysis_guide
from agentbridge.database.independent import IndependentDatabase
from agentbridge.workspace.skill_choice import host_message
from tests.support.conversation_matrix import (
    change,
    content,
    instance_id,
    marks,
    select_host,
    view,
    web_receipt,
    web_request,
)
from tests.support.conversation_matrix_fixture import VERSIONS
from tests.support.conversation_matrix_gateway import ADAPTER, SDK
from tests.support.skill_three_host_scenarios import DAY, RECORDS, SOURCE, _unnarrowed_day_log_query, scenario

LOG = "log-review"
TRACK = "issue-tracking"
SIMILAR = "similar-cases"
LOG_SKILLS = {LOG: "review", TRACK: "track", SIMILAR: "search"}
SUMMARY = f"请总结合成日志库中人员编号 17 在 {DAY} 的工作日志"
TRACKING = f"请根据合成日志库中人员编号 17 在 {DAY} 的工作日志，追踪暮云接口的进展。"
SEARCH = f"请在合成日志库中人员编号 17 在 {DAY} 的工作日志里寻找接口联调的相似案例。"
WEEKLY = "只用这两句写周报并逐句核对原文：联调已完成，测试还没补。"
FOLLOW = "把刚才的答复改成一句话。"
OPTIONAL = "references/weekly-check.md"
RESTRICTED = tuple(WEEKLY.replace("只用这两句", phrase)
                   for phrase in ("只用这两句", "仅用我本轮提供的两句话", "只用如下两句"))
ENDPOINTS = (
    "openclaw-web",
    "pi-telegram",
    "nanobot-web",
    "openclaw-telegram",
    "pi-web",
    "nanobot-telegram",
)


def catalog(user):
    return user.get("/api/skills").raise_for_status().json()


def dispatch(user, bots, endpoint, prompt, choice=None, *, replay=False, quote=None):
    host, channel = endpoint.split("-")
    if channel == "telegram":
        assert not replay
        original = host_message(choice, prompt) if choice else prompt
        return original, bots[host].send(original, reply_to=quote)
    select_host(user, host)
    body = web_request(prompt, view(user))
    if quote is not None:
        body["conversation"]["context"]["reply"] = quote
    if choice:
        body["skillChoice"] = choice
    end = web_receipt(user, body)
    if replay:
        duplicate = web_receipt(user, body)
        assert all(end[key] == duplicate[key] for key in ("dispatchId", "runId", "text"))
    return prompt, end["text"]


class SkillSuite:
    def __init__(self, stack, central):
        self.owner = central.subjects["a"]
        self.service = central.service
        self.observer = stack.enter_context(scenario(self.service, self.owner, expanded=True))
        self.observer.select({})
        self.weekly = self.observer.weekly
        self.profiles = {**LOG_SKILLS, self.weekly: "use"}
        self.snapshots = {sid: self.service.skills.current(sid) for sid in self.profiles}
        self.bundles = {
            sid: skill_bundle({"snapshot": self.snapshots[sid], "profile": profile})
            for sid, profile in self.profiles.items()
        }
        # A reviewed log bundle is loaded in full. Only its analysis rules may reach the host.
        self.guides = {
            sid: analysis_guide({"skill_id": sid, "snapshot": self.snapshots[sid]})
            if sid in LOG_SKILLS else bundle["content"] for sid, bundle in self.bundles.items()
        }
        self.optional_text = self.snapshots[self.weekly]["resources"][OPTIONAL]
        self.records = []

    def selection(self, sid):
        result = {
            "skill_id": sid,
            "profile": self.profiles[sid],
            "version": self.snapshots[sid]["manifest"]["version"],
        }
        if sid in LOG_SKILLS:
            result["source_id"] = SOURCE
        return result

    def check_catalog(self, users, models):
        first = catalog(users["a"])
        second = catalog(users["b"])
        assert not second["items"] and not second["source_names"]
        assert first["source_names"] == {SOURCE: "合成日志库"}
        items = {item["id"]: item for item in first["items"]}
        for sid, profile in self.profiles.items():
            item = items[sid]
            assert item["assigned"] and item["profiles"][profile]["available"]
            assert item["version"] == self.snapshots[sid]["manifest"]["version"]
            assert item["content_hash"] == self.snapshots[sid]["content_hash"]
        for model in models.values():
            model.skill_reply = self.model_reply
        print("Skill catalog, published version, user assignment and source checks passed")

    def model_reply(self, messages):
        """Emit distinct fixture answers only if the actual model input contains the evidence."""
        system = content(messages[0])
        if all(r["content"] in system for r in RECORDS):
            if self.guides[LOG] in system:
                return f"{DAY} 的两条日志显示，暮云接口已完成联调，待回归。蓝湾资料已归档。"
            if self.guides[TRACK] in system:
                return f"{DAY} 暮云接口联调已完成，回归结果待核对。"
            if self.guides[SIMILAR] in system:
                return f"{DAY} 可参考暮云接口联调记录，回归结果未确认。"
        if self.bundles[self.weekly]["content"] in system:
            answer = "周报整理结果，联调已完成，测试待补。"
            if self.optional_text in system:
                answer += "已逐句核对原文。"
            return answer
        count = sum(item["role"] == "assistant" for item in messages)
        return f"普通对话，当前可见 {count} 轮历史。"

    def load_count(self):
        # Owner history deliberately paginates at 100. Count actual events
        # rather than saturating when all 36 directions are exercised.
        with self.service.skills._connect() as db:
            return db.execute("SELECT COUNT(*) FROM skill_load_events WHERE user_subject=?",
                              (self.owner,)).fetchone()[0]

    def counters(self, models):
        return (
            {name: len(model.calls) for name, model in models.items()},
            len(self.observer.queries),
            self.load_count(),
        )

    def check_load(self, host, sid, optional, before, body, system):
        """Check the persisted binding, resource events and what reached the model independently."""
        with self.service.skills._connect() as db:
            row = db.execute(
                """SELECT event_id, dedupe_key, payload_json FROM skill_load_events
                   WHERE user_subject=? ORDER BY rowid DESC LIMIT 1""",
                (self.owner,),
            ).fetchone()
        event = json.loads(row["payload_json"])
        binding = self.service.skills.binding(self.owner, row["dedupe_key"])
        pin = self.selection(sid)
        assert event["agent_host"] == host and event["status"] == "succeeded"
        assert all(event[k] == binding[k] == pin[k] for k in ("skill_id", "version", "profile"))
        assert binding["snapshot"] == self.snapshots[sid]
        assert (binding["settings"]["source_id"] or None) == pin.get("source_id")
        assert binding["binding_id"] not in json.dumps(body)
        bundle = self.bundles[sid]
        assert event["loaded_resources"] == bundle["loaded_resources"]
        assert event.get("optional_resources_read", []) == ([OPTIONAL] if optional else [])
        assert system.count(self.guides[sid]) == 1
        assert system.count(self.optional_text) == int(optional)
        if sid in LOG_SKILLS:
            # Independently check the wire, including instructions that must never be sent.
            rule = {LOG: "逐篇拆分独立事项", TRACK: "同项目不同故障分别建线", SIMILAR: "同事件连续记录归并"}[sid]
            assert rule in system and "## references/evidence.md" in system
            assert all(term not in system for term in ("首次查询前读取", "记录补查词组", "按获准标准查询"))
            assert f"从 {DAY} 至 2026-08-31（不含），共读取 2 条日志" in system
            if sid == SIMILAR:
                assert "本轮未另行补查" in system
            assert event["last_read"]["coverage"] == "complete"
            (query,) = self.observer.queries[before:]
            assert query["capability"] == "database.logs.query" and query["source_id"] == SOURCE
            assert _unnarrowed_day_log_query(query["arguments"])
            assert sorted(query["returned_log_ids"]) == [71, 72]
            assert all(record["content"] in system for record in RECORDS)
        resources = event["loaded_resources"] + event.get("optional_resources_read", [])
        return row["event_id"], {
            "conversation_mode": "logs" if sid in LOG_SKILLS else "text",
            **({"read": {"start_date": DAY, "end_date_exclusive": "2026-08-31", "matching": 2,
                         "date_basis": None, "capability": "database.logs.query"}} if sid in LOG_SKILLS else {}),
            "id": sid,
            "name": binding["snapshot"]["manifest"]["name"],
            "version": pin["version"],
            "profile": pin["profile"],
            "source_id": pin.get("source_id"),
            "content_hash": binding["snapshot"]["content_hash"],
            "resources": [
                {"path": path, "sha256": sha256(binding["snapshot"]["resources"][path].encode()).hexdigest()}
                for path in resources
            ],
        }

    def turn(self, user, bots, models, endpoint, case, prompt, sid=None, choice=None, *, replay=False):
        host, channel = endpoint.split("-")
        previous = view(user)["messages"]
        calls, reads, loads = self.counters(models)
        print(case, endpoint)
        # Cross-bot ordering needs a completed second before a relative edit.
        if prompt == FOLLOW and channel == "telegram":
            time.sleep(1.02 - time.time() % 1)
        original, reply = dispatch(user, bots, endpoint, prompt, choice, replay=replay)
        after_calls, after_reads, after_loads = self.counters(models)
        assert after_calls == {key: n + int(key == host) for key, n in calls.items()}, (case,endpoint,reply[:100])
        assert not any(model.failures for model in models.values())
        assert after_reads == reads + int(sid in LOG_SKILLS)
        assert after_loads == loads + int(bool(sid))
        body = models[host].calls[-1]
        assert not body.get("previous_response_id")
        if case == "after-revoke" and body.get("tools"):
            # This is ordinary chat after only the database grant was withdrawn.
            # The reviewed OA proposal is allowed. No direct tool or revoked log query is.
            (entry,) = body["tools"]
            tool = entry.get("function", entry)
            assert tool["name"] == "agentbridge_propose_action"
            offered = tool["parameters"]["properties"]["action"]["enum"]
            assert offered and set(offered) <= {
                "oa_pending_lookup", "oa_pending_prepare", "oa_work_log_preview", "oa_work_log_prepare"
            }
            assert SOURCE not in json.dumps(tool, ensure_ascii=False)
        else:
            assert not body.get("tools")
        assert not marks(body)
        wire = json.dumps(body, ensure_ascii=False)
        assert all(word not in wire for word in ("FILE_SENTINEL_", "次日才开始回归", "雨桐采购"))
        messages = body["messages"]
        assert messages[0]["role"] == "system"
        if case in ("follow","before-revoke-follow"):
            assert "只改写上一条已公开的日志总结" in content(messages[0])
        # C01/C04. Only an explicit restatement may use this business reply.
        history = previous[-2:] if case in ("follow", "before-revoke-follow") else (
            previous[-40:] if case=="after-revoke" else [])
        expected = [(row["role"], row["text"]) for row in history] + [("user", original)]
        assert [(row["role"], content(row)) for row in messages[1:]] == expected
        system = content(messages[0])
        assert all(self.bundles[key]["content"] not in system for key in LOG_SKILLS)
        assert all(guide not in system for key, guide in self.guides.items() if key != sid)
        if sid not in LOG_SKILLS:
            assert not any(record["content"] in system for record in RECORDS)
        if prompt in RESTRICTED or case == "disabled-text":
            assert len(messages) == 2 and content(messages[1]) == original
            assert wire.count(original) == 1 and "暮云接口" not in wire and "蓝湾资料" not in wire
        optional = (prompt in RESTRICTED and sid == self.weekly)
        skill = event_id = None
        if sid:
            event_id, skill = self.check_load(host, sid, optional, reads, body, system)
            if choice:
                skill["via"] = "picker" if channel == "web" else "named"
            elif case in {"log-name", "log-id"}:
                skill["via"] = "named"
            elif "preference" in case:
                skill["via"] = "default"
            else:
                skill["via"] = "auto"
        assert reply == self.model_reply(messages)
        current = view(user)["messages"]
        assert current[:-2] == previous
        for row, role, text in zip(current[-2:], ("user", "assistant"), (original, reply), strict=True):
            assert row["role"] == role and row["text"] == text
            assert (row["hostType"], row["instanceId"], row["channel"]) == (host, instance_id(host), channel)
            assert row.get("skill") == skill
            if skill and role == "assistant":
                assert row["skillUse"] == {
                    "event_id": event_id, "feedback": {"available": True, "receipt": None}
                }
            else:
                assert "skillUse" not in row
        self.records.append(
            {
                "endpoint": endpoint,
                "case": case,
                "previousPairs": len(history) // 2,
                "replay": replay,
                "skill": skill,
                "analysisGuideSha256": sha256(self.guides[sid].encode()).hexdigest() if sid in LOG_SKILLS else None,
                "requiredBundleSha256": sha256(self.bundles[sid]["content"].encode()).hexdigest()
                if sid
                else None,
                "optional": [OPTIONAL] if optional else [],
                "logRows": 2 if sid in LOG_SKILLS else 0,
            }
        )

    def check_commands(self, user, bots, models):
        def business_counts():
            with self.service.tasks._connect() as db:
                return tuple(
                    db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
                    for table in ("agent_tasks", "operations", "field_submissions", "write_authorizations")
                )

        before = self.counters(models)
        business_before = business_counts()
        shared = {
            item["id"]: item for item in user.get("/api/skills?shared=1").raise_for_status().json()["items"]
        }
        assert set(self.profiles) | {"oa-work-log", "oa-pending"} == set(shared)
        assert set(shared["oa-work-log"]["profiles"]) == {"preview", "fill"}
        assert set(shared["oa-pending"]["profiles"]) == {"single", "batch"}
        for sid, profile in LOG_SKILLS.items():
            assert shared[sid]["profiles"][profile]["read_paths"] == {SOURCE: ["database.logs.query"]}
        for end in ENDPOINTS:
            print("catalog, stale version and missing scope", end)
            _, listing = dispatch(user, bots, end, "查看可用助手")
            assert view(user)["messages"][-1]["text"] == listing
            assert all(item["name"] in listing for item in shared.values())
            bad = {**self.selection(LOG), "version": "999.0.0"}
            host, channel = end.split("-")
            if channel == "web":
                select_host(user, host)
                response = user.post(
                    "/api/chat/send-stream", json={**web_request(SUMMARY, view(user)), "skillChoice": bad}
                )
                assert response.status_code in (400, 409)
            else:
                _, error = dispatch(user, bots, end, SUMMARY, bad)
                assert "版本" in error
            _, clarification = dispatch(user, bots, end, "请总结今天的工作日志。", self.selection(LOG))
            assert "人员编号" in clarification
            _, missing = dispatch(
                user, bots, end, "只使用技能 ID：oa-work-log，模式：fill，请求：提交工作日志。"
            )
            assert "OA" in missing and "已办" in missing and "已发" in missing
            assert not view(user)["messages"][-1].get("task")
        assert before == self.counters(models)
        assert business_before == business_counts()
        print("Directory and stale-version checks passed on all six entry points")

    def check_preference(self, user, bots, models):
        choice = self.selection(self.weekly)
        initial = view(user)
        active = change(user, initial, "preference", conversationId=initial["activeId"], skillChoice=choice)
        current = next(item for item in active["conversations"] if item["id"] == active["activeId"])
        assert current["skillChoice"] == choice
        for end in ENDPOINTS:
            self.turn(user, bots, models, end, "preference", "联调已完成，测试待补。", self.weekly)
            self.turn(user, bots, models, end, "only-preference", WEEKLY, self.weekly)
        self.turn(user, bots, models, "openclaw-telegram", "override", FOLLOW, choice={"disabled": True})
        self.turn(user, bots, models, "pi-web", "override", SUMMARY, LOG, self.selection(LOG))
        assert (
            next(item for item in view(user)["conversations"] if item["id"] == active["activeId"])[
                "skillChoice"
            ]
            == choice
        )
        print("Saved assistant and one-turn overrides passed")

    def writing_quotes(self, user, bots, models):
        """Compare exact HTTP model inputs with signed Web and native Telegram replies."""
        def memory(operation="list", **data):
            current = view(user)
            body = dict(action="memory", operation=operation, expectedRevision=current["revision"],
                        conversationId=current["activeId"])
            if operation != "list":
                body.update(memoryRevision=memory()["revision"], requestId=secrets.token_hex(16), data=data)
            return user.post("/api/conversations", json=body).raise_for_status().json()

        # New Web requests may reference another host's private reply via
        # the shared projection. Bot message IDs stay on their original route.
        sources = {}
        for index, end in enumerate(ENDPOINTS):
            origin = end if end.endswith("telegram") else ENDPOINTS[index + 1]
            prompt, answer = dispatch(user, bots, origin, f"复述素材 INPUT_Q{index}")
            assert answer == f"ANSWER_Q{index}"
            source = view(user)["messages"][-1]["seq"]
            ref = bots[origin.split("-")[0]].last_receipt if end == origin else source // 2
            sources[end] = (origin, source, ref, prompt, answer)
        dispatch(user, bots, "pi-web", "无关素材 INPUT_N0")
        memory("settings", reading=True, writing=True)
        saved = memory("save", scope="conversation", field="report", value="first", audience="both", days=1)
        (item,) = saved["items"]
        receipts = []
        for index, end in enumerate(ENDPOINTS):
            origin, source, ref, prompt, answer = sources[end]
            host = end.split("-")[0]
            for skip in (False, True):
                choice = self.selection(self.weekly) if skip else None
                text = ("本轮不用记忆，" if skip else "") + f"请写周报，只根据我引用的原文。INPUT_W{index}"
                before = self.counters(models)
                actual, reply = dispatch(user, bots, end, text, choice, quote=ref)
                calls, reads, loads = self.counters(models)
                # The older context-engine fixture has no confirmed Telegram
                # delivery callback. A forged or missing receipt must stop here.
                if end == "openclaw-telegram" and os.environ.get("AB_MATRIX_RUNTIME") != "1":
                    assert reply.startswith("未能核实这条引用") and (calls, reads, loads) == before
                    continue
                assert calls == {k: n + int(k == host) for k, n in before[0].items()}
                assert reads == before[1] and loads == before[2] + 1 and reply == f"ANSWER_W{index}"
                body = models[host].calls[-1]
                rows = body["messages"]
                assert [r["role"] for r in rows] == ["system", "user", "assistant", "user"]
                assert [content(r) for r in rows[1:]] == [prompt, answer, actual]
                system = content(rows[0])
                assert system.count(self.bundles[self.weekly]["content"]) == 1
                assert system.count("周报结构 · 先写结论") == int(not skip)
                assert not marks(system) and not body.get("tools") and not body.get("previous_response_id")
                latest = view(user)["messages"][-1]
                usage = latest["contextUsage"]
                assert latest["skill"]["id"] == self.weekly and usage["quoteSource"] == source
                assert usage.get("memoryFields", []) == ([] if skip else ["周报结构"])
                assert bool(usage.get("memorySkipped")) == skip
                receipts.append(dict(origin=origin, endpoint=end, skip=skip, replySeq=latest["seq"]))
        memory("delete", id=item["id"])
        visible = {m["seq"] for m in view(user)["messages"]}
        assert all((r["replySeq"] in visible) == r["skip"] for r in receipts)
        memory("settings", reading=False, writing=False)
        print("Exact skill quotes, preference skips and revocation passed", len(receipts))
        return receipts

    def revoke_and_check(self, user, bots, models):
        # Even summaries produced on a different host may contain material from a revoked source.
        self.turn(user, bots, models, "nanobot-web", "before-revoke", SUMMARY, LOG)
        self.turn(user, bots, models, "openclaw-telegram", "before-revoke-follow", FOLLOW)
        assert len(view(user)["messages"]) == 4
        grants = IndependentDatabase(self.service.home).grants
        # Revoke after the real Gateway's HTTP request arrives and before it can send the answer.
        select_host(user, "openclaw")
        body = {**web_request(SUMMARY + "，请用三点概括", view(user)), "skillChoice": self.selection(LOG)}
        started, release = Event(), Event()
        model = models["openclaw"]
        model.gate = ("请用三点概括", started, release)
        with ThreadPoolExecutor(max_workers=1) as pool:
            inflight = pool.submit(user.post, "/api/chat/send-stream", json=body)
            try:
                assert started.wait(12)
                system = content(model.calls[-1]["messages"][0])
                assert all(record["content"] in system for record in RECORDS)
                grants.set(self.owner, [], source_id=SOURCE)
            finally:
                release.set()
                model.gate = None
            stopped = inflight.result(timeout=15).raise_for_status().text
            assert '"error"' in stopped and not marks(stopped)
        assert not catalog(user)["source_names"]
        visible = view(user)["messages"]
        assert not visible
        for end in ENDPOINTS:
            self.turn(user, bots, models, end, "after-revoke", "请确认还能正常对话。")
            wire = json.dumps(models[end.split("-")[0]].calls[-1], ensure_ascii=False)
            assert "暮云接口" not in wire and "蓝湾资料" not in wire
        self.service.skills.save(
            "user:" + self.owner,
            {},
            expected_revision=catalog(user)["revision"],
            actor="fixture",
            reason="isolated shared assignment revocation",
        )
        assert not catalog(user)["items"]
        before = self.counters(models)
        for end in ENDPOINTS:
            _, listing = dispatch(user, bots, end, "查看可用助手")
            assert "暂无可用助手" in listing
        assert before == self.counters(models)
        print("Data grant and skill assignment revocation checks passed")

    def log_continuations(self, user, bots, models, cross):
        receipts = []
        for n in range(36 if cross else 6):
            i, offset = n%6, n//6 if cross else 1
            start = ENDPOINTS[i]
            _, answer = dispatch(user, bots, start, SUMMARY, self.selection(LOG))
            assert "暮云接口" in answer
            source = view(user)["messages"][-1]
            second, third = ENDPOINTS[(i + offset) % 6], ENDPOINTS[(i + 2*offset) % 6]
            queries = len(self.observer.queries)
            if second.endswith("telegram"):
                time.sleep(1.02 - time.time() % 1)
            # Rotate the compound no-read instruction across every destination.
            formatting = "不要查，只改写成三点" if offset % 2 else "把上面的总结改成三点"
            _, rewrite = dispatch(user, bots, second, formatting)
            assert rewrite and len(self.observer.queries) == queries
            actual = models[second.split("-")[0]].calls[-1]["messages"]
            assert len(actual) == 4 and content(actual[-2]) == answer
            # The synthetic public summary quotes both records verbatim.
            # Require exactly that answer; no copy of the raw query envelope.
            assert not any(r["content"] in str(actual[:2]+actual[3:]) for r in RECORDS)
            assert "database.logs.query" not in content(actual[0]) and "evidence" not in content(actual[0])
            assert content(actual[-1]) == formatting
            assert view(user)["messages"][-1]["contextUsage"]["rewriteSource"] == source["seq"]
            if third.endswith("telegram"):
                time.sleep(1.02 - time.time() % 1)
            refresh = ("那昨天呢？","换成昨天","换成昨天的日志")[n%3]
            before_calls = self.counters(models)[0]
            _, daily = dispatch(user, bots, third, refresh)
            assert daily and len(self.observer.queries) == queries + 1
            updated = view(user)["messages"][-1]
            date = datetime.fromisoformat(updated["createdAt"]).astimezone(ZoneInfo("Asia/Shanghai")).date()
            query = self.observer.queries[-1]["arguments"]
            assert query["user_id"] == 17 and query["start_date"] == (date - timedelta(days=1)).isoformat()
            assert query["end_date_exclusive"] == date.isoformat()
            assert updated["contextUsage"]["newLogRead"] and updated["skill"]["source_id"] == SOURCE
            if third.endswith("telegram") and updated["skill"]["read"]["matching"] == 0:
                assert self.counters(models)[0] == before_calls
                assert "修改条件后再查" in daily and daily.endswith(updated["logRetry"])
                assert "人员编号17" in updated["logRetry"] and query["start_date"] in updated["logRetry"]
                assert "暮云接口" not in daily
            else:
                actual = models[third.split("-")[0]].calls[-1]["messages"]
                assert len(actual) == 2 and "暮云接口" not in content(actual[0])
                assert content(actual[-1]) == refresh
            fourth = ENDPOINTS[(i+3*offset)%6]
            if fourth.endswith("telegram"):
                time.sleep(1.02-time.time()%1)
            _, answer = dispatch(user,bots,fourth,"按评论复核")
            assert answer and len(self.observer.queries)==queries+2
            assert self.observer.queries[-1]["capability"]=="database.comments.analyze"
            actual = models[fourth.split("-")[0]].calls[-1]["messages"]
            assert len(actual)==2 and "评论独有标记" in content(actual[0])
            assert not any(word in str(actual) for word in ("关联日志禁入标记","蓝湾资料","暮云接口"))
            receipts.append({"routes": [start, second, third,fourth], "rewriteQueries": 0, "changedDateQueries": 1,
                             "commentQueries":1, "invalidDateBlocked":cross})
            if cross:
                if second.endswith("telegram"):
                    time.sleep(1.02-time.time()%1)
                before=self.counters(models)
                _,denied=dispatch(user,bots,second,"改查2026-02-30的日志")
                assert denied and "暮云接口" not in denied and before == self.counters(models)
                if second.endswith("telegram"):
                    time.sleep(1.02 - time.time() % 1)
                _, conflict = dispatch(user, bots, second, "换成昨天和前天")
                assert "未重新查询" in conflict and before == self.counters(models)
                receipts[-1]["rangeConflictBlocked"] = True
                print("Blocked conflicting log ranges", start, second)
            print("Verified log scope", start, second, third)
        if cross:
            for index in (0,1,2):
                assert len({tuple(r["routes"][index:index+2]) for r in receipts})==36
        return receipts

    def run(self, users, bots, models, labels, *, cross=False):
        user = users["a"]
        initial = view(user)
        ends = {e["hostType"] + "-" + e["channel"]: e["id"] for e in initial["endpoints"]}
        assert set(ends) == set(labels) == set(ENDPOINTS)

        def create(title):
            change(user, view(user), "create", title=title, endpointIds=list(ends.values()))

        from tests.support.conversation_matrix_semantics import exercise
        semantics = exercise(self, user, bots, models, create) if cross else []
        create("三宿主技能验收")
        # Rotate the starting endpoint so each follow-up changes both channel and host.
        cases = [
            ("log-explicit", SUMMARY, LOG, self.selection(LOG)),
            ("disabled", WEEKLY, None, {"disabled": True}),
            ("log-auto", SUMMARY, LOG, None),
            ("follow", FOLLOW, None, None),
            ("weekly-auto-check", WEEKLY, self.weekly, None),
            ("only-explicit", WEEKLY, self.weekly, self.selection(self.weekly)),
            ("weekly-explicit", "请写周报：需求已确认，文档待补。", self.weekly, self.selection(self.weekly)),
            ("tracking-auto", TRACKING, TRACK, None),
            ("search-auto", SEARCH, SIMILAR, None),
            ("log-name", "使用日志总结与事项复核，" + SUMMARY, LOG, None),
            ("log-id", "使用技能 ID：log-review，" + SUMMARY, LOG, None),
            ("disabled-text", "本轮不使用任何助手，请求：" + WEEKLY, None, None),
        ]
        for start in range(len(ENDPOINTS)):
            for index, case in enumerate(cases):
                end = ENDPOINTS[(start + index) % len(ENDPOINTS)]
                self.turn(user, bots, models, end, *case, replay=index == 0 and end.endswith("web"))
        assert len({(r["case"], r["endpoint"]) for r in self.records}) == len(cases) * len(ENDPOINTS)
        assert not view(users["b"])["messages"]
        for i, restricted in enumerate(RESTRICTED[1:], 1):
            create("仅限本轮文字 " + str(i))
            self.turn(user, bots, models, "pi-web", "scope-seed", SUMMARY, LOG)
            modes = (("disabled", None, {"disabled": True}), ("auto", self.weekly, None),
                     ("explicit", self.weekly, self.selection(self.weekly)),
                     ("preference", self.weekly, None))
            for mode, sid, choice in modes:
                if mode == "preference":
                    current = view(user)
                    change(user, current, "preference", conversationId=current["activeId"],
                           skillChoice=self.selection(self.weekly))
                for end in ENDPOINTS:
                    self.turn(user, bots, models, end, f"scope-{i}-{mode}", restricted, sid, choice)
        create("目录及版本验收")
        self.check_commands(user, bots, models)
        create("会话助手偏好")
        self.check_preference(user, bots, models)
        create("只改写与换日期")
        IndependentDatabase(self.service.home).grants.set(
            self.owner, ["database.directory","database.logs.query","database.comments.analyze"], source_id=SOURCE)
        followups = self.log_continuations(user, bots, models, cross)
        create("按所选原文写周报")
        writing = self.writing_quotes(user, bots, models)
        create("来源及助手撤权")
        self.revoke_and_check(user, bots, models)
        assert not self.service.denied_business_attempts
        assert not catalog(users["b"])["items"]
        with self.service.skills._connect() as db:
            for table in ("field_submissions", "write_authorizations"):
                assert db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] == 0
        report = Path("output/context-isolation-lab/conversation-matrix-skills/results.json")
        report.parent.mkdir(parents=True, exist_ok=True)
        result = {
            "transport": "loopback only, synthetic model, Telegram Bot API and read-only data",
            "sdk": {"pi": "1.6.0", "nanobot": "0.4.2", "openclaw": SDK},
            "adapters": {**VERSIONS, "openclaw": ADAPTER},
            "versionSource": "working-tree",
            "endpoints": list(ENDPOINTS),
            "cases": [case[0] for case in cases],
            "turns": self.records,
            "logContinuations": followups,
            "semantics": semantics,
            "writingQuotes": writing,
            "logQueries": len(self.observer.queries),
            "skillLoads": self.load_count(),
            "catalogAndVersionChecks": True,
            "missingWorkLogSourceBlocked": True,
            "noPrivateReplay": True,
            "assignmentRevoked": True,
            "preferenceAndOverrides": True,
            "grantRevoked": True,
            "lateGatewayAnswerBlocked": True,
            "writeAuthorizations": 0,
        }
        with NamedTemporaryFile("w", dir=report.parent, delete=False) as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        Path(stream.name).replace(report)
        print(report)
