"""One continuous, isolated six-route conversation per starting host. No live downstream."""

import json
import re
import secrets
from hashlib import sha256
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from agentbridge.database.independent import IndependentDatabase
from tests.authorization_fixtures import grant_permissions
from tests.support.conversation_matrix import change, content, select_host, view, web_receipt, web_request
from tests.support.conversation_matrix_skills import LOG, SUMMARY, SkillSuite, dispatch
from tests.support.conversation_matrix_writes import WriteSuite
from tests.support.shared_media_samples import attachment, pdf, picture
from tests.support.skill_three_host_scenarios import COMMENT_TEXT, SOURCE
from tests.test_conversation_lifecycle import expire

COMMENTS = "database.comments.analyze"
ACCESS = ["database.directory", "database.logs.query", COMMENTS]
REPORT = "只用这两句写一份周报。云梯通过验收。松园还在测试。"
STARTS = ("pi", "nanobot", "openclaw")


class Continuity(WriteSuite):
    def __init__(self, stack, central, port, node):
        super().__init__(stack, central, port)
        self.node = node
        # Keep the full OA worker and the separate synthetic database. Do
        # not let the read-only skill fixture replace the OA task adapter.
        adapter, history = self.service.adapter, self.service.oa_history_query_service
        invoke, read = adapter.invoke_capability, history.read_page
        self.skills = SkillSuite(stack, central)
        stack.enter_context(patch.object(adapter, "invoke_capability", invoke))
        stack.enter_context(patch.object(history, "read_page", read))
        grant_permissions(self.service.user_grants, self.owner, [
            "oa.workflow.read", "oa.attendance_confirmation.approve",
            "oa.missed_punch.approve", "taihua.work_log.create",
        ])
        self.grants = IndependentDatabase(self.service.home).grants
        self.grants.set(self.owner, ACCESS, source_id=SOURCE)

    def check_catalog(self, users, models):
        super().check_catalog(users, models)
        self.skills.check_catalog(users, models)
        for model in models.values():
            model.skill_reply = self.reply

    def reply(self, messages):
        """The synthetic model may answer only from materials on its actual wire."""
        question = content(messages[-1])
        prompt = "".join(content(row) for row in messages)
        if "统计周期" in question and "？" in question and "例会" not in question:
            periods = [key for key in ("自然周", "自然月") if key in prompt]
            return "、".join(periods) or "未约定"
        if "改成三点" in question and "暮云接口" in prompt:
            return "一、暮云已联调。二、待回归。三、蓝湾已归档。"
        if COMMENT_TEXT in prompt:
            return "仅凭评论不能确认。"
        if REPORT in prompt:
            return "云梯已验收，松园在测。" if "上一版" in question else "云梯通过验收。松园还在测试。"
        return self.skills.model_reply(messages)

    def state(self):
        result = view(self.user)
        assert result["activeId"] == self.cid
        entry = next(r for r in result["conversations"] if r["id"] == self.cid)
        assert entry["epoch"] == self.epoch and set(entry["endpointIds"]) == set(self.ends.values())
        return result

    def memory(self, operation="list", **data):
        state = self.state()
        body = dict(action="memory", operation=operation, expectedRevision=state["revision"], conversationId=self.cid)
        if operation != "list":
            body.update(memoryRevision=self.memory()["revision"], requestId=secrets.token_hex(16), data=data)
        return self.user.post("/api/conversations", json=body).raise_for_status().json()

    def send(self, n, text, *, choice=None, files=None, model=False):
        end = self.routes[n % 6]
        host, channel = end.split("-")
        before = {k: len(m.calls) for k, m in self.models.items()}
        if channel == "telegram":
            time.sleep(1.02 - time.time() % 1)
        if files:
            assert channel == "web"
            select_host(self.user, host)
            body = web_request(text, self.state())
            reply = web_receipt(self.user, dict(body, attachments=files))["text"]
        else:
            _, reply = dispatch(self.user, self.bots, end, text, choice)
        state = self.state()
        last = state["messages"][-1]
        assert last["role"] == "assistant" and last["text"] == reply
        assert last["hostType"] == host and last["channel"] == channel
        assert all(len(m.calls) == before[k] + int(model and k == host) for k, m in self.models.items())
        self.wire = self.models[host].calls[-1]["messages"] if model else []
        self.record["turns"].append([last["seq"], end, int(model)])
        return last

    def card(self, n, prompt, kind="single", original=None):
        task = self.check_turn(self.routes[n], prompt, kind, original=original)
        last = self.state()["messages"][-1]
        self.record["turns"].append([last["seq"], self.routes[n], 0])
        return task

    def snapshot(self, task):
        with self.draft(task) as (_, _, state):
            assert not state["receipt"] and not state["preview"]
            return state["draftId"], state["revision"], state["values"]

    def menu(self, n):
        answer = self.send(n, "选择事项")["text"]
        assert "只定位" in answer and self.b["code"] not in answer
        line, = [s for s in answer.splitlines() if "原清单第 1 项" in s]
        return "选 " + re.search(r"选 (\d{4})$", line)[1]

    def prepare(self, index):
        self.memory("settings", reading=True, writing=True)
        self.pid = self.memory("createProject", label="星桥")["currentProject"]
        self.week = self.send(0, "项目统计周期约定为自然周。", model=True)["seq"]
        # Identical public names, independent OA identities. Leave item 2 untouched.
        self.keys = [str(9802110 + n + 10 * index) for n in range(3)]
        for key in self.keys:
            self.oa.add_affair(key, profile="missed_punch")
        self.card(0, "查询我的 OA 待办", "query")
        self.a = self.card(1, "办理第三项待办")
        self.card(2, "拟一版审批意见，提醒核对时间", original=self.a)
        self.b = self.card(3, "办理第一项待办")
        self.j = self.card(4, f"把我在 2026-08-2{index+1} 的 OA 已办和已发填成 1 小时工作日志，先给我填写卡核对，不提交。", "fill")
        assert self.j["canModify"]
        self.cards = [self.a, self.b, self.j]
        assert len({t["taskId"] for t in self.cards}) == len({t["cardRevision"] for t in self.cards}) == 3
        self.baseline = [self.snapshot(t) for t in self.cards]
        assert self.baseline[0][2]["opinion"] and not self.baseline[1][2]["opinion"]
        self.card(5, self.menu(5), original=self.b)
        self.composer("begin")
        select_host(self.user, self.routes[2].split("-")[0])
        self.composer("switch")
        print("Distinct A, B and J. Chose B and kept its quoted draft across host change")

    def composer(self, step, cleared=None):
        state = cleared or self.state()
        data = dict(step=step, view=state, a=self.a["code"], b=self.b["code"])
        self.ui.stdin.write(json.dumps(data) + "\n")
        self.ui.stdin.flush()
        while True:
            intents = json.loads(self.ui.stdout.readline())
            if isinstance(intents, list):
                break
            body = intents["request"]
            assert body["action"] in ("present", "taskFocus")
            response = self.user.post("/api/conversations", json=body).raise_for_status().json()
            assert response["recorded"]
            self.ui.stdin.write(json.dumps(response) + "\n")
            self.ui.stdin.flush()
        assert len(intents) == {"begin": 1, "switch": 2, "clear": 0}[step]

    def logs(self):
        queries = self.skills.observer.queries
        n = len(queries)
        first = self.send(0, SUMMARY, choice=self.skills.selection(LOG), model=True)
        assert "暮云接口" in first["text"] and len(queries) == n+1
        assert len(self.wire) == 2 and "补签" not in str(self.wire)
        rewritten = self.send(1, "把上面的总结改成三点", model=True)
        assert len(queries) == n+1 and rewritten["contextUsage"]["rewriteSource"] == first["seq"]
        assert len(self.wire) == 4 and content(self.wire[-2]) == first["text"]
        daily = self.send(2, "那昨天呢？", model=True)
        assert len(queries) == n+2 and daily["contextUsage"]["newLogRead"]
        expected = datetime.fromisoformat(daily["createdAt"]).astimezone(ZoneInfo("Asia/Shanghai")).date()
        args = queries[-1]["arguments"]
        assert args["user_id"] == 17 and args["start_date"] == (expected-timedelta(days=1)).isoformat()
        assert args["end_date_exclusive"] == expected.isoformat() and len(self.wire) == 2
        comments = self.send(3, "按评论复核", model=True)
        assert len(queries) == n+3 and queries[-1]["capability"] == COMMENTS
        assert queries[-1]["arguments"]["start_date"] == args["start_date"]
        assert COMMENT_TEXT in str(self.wire) and all(x not in str(self.wire) for x in ("关联日志禁入标记","暮云接口","蓝湾"))
        self.log_seqs = {r["seq"] for r in [first, rewritten, daily, comments]}
        print("Original log read, rewrite, yesterday and separate comment evidence")

    def documents(self):
        self.month = self.send(4, "更正项目统计周期为自然月，例会是什么时候？", model=True)["seq"]
        first = self.send(5, REPORT, choice=self.skills.selection(self.skills.weekly), model=True)
        assert len(self.wire) == 2
        assert not any(x in str(self.wire) for x in ("补签", "暮云", COMMENT_TEXT, "自然月", "自然周"))
        self.doc = first["document"]["id"]
        assert first["document"]["version"] == 1 and "云梯" in first["text"]
        revised = self.send(0, "把上一版改短", model=True)
        assert revised["document"]["id"] == self.doc and revised["document"]["version"] == 2
        assert len(self.wire) == 4 and content(self.wire[-2]) == first["text"]
        assert "已切回" in self.send(1, f"切回文稿 {self.doc} 第 1 版")["text"]
        self.doc_seq = first["seq"]
        print("Independent correction, two-sentence weekly report and return to root")

    def files(self):
        other = self.memory("createProject", label="星桥")["currentProject"]
        assert other != self.pid and self.send(2, "项目统计周期是什么？", model=True)["text"] == "未约定"
        buffer = [attachment(pdf("OTHER 903", "TARGET 202")), attachment(pdf("OTHER 881", "OTHER 776")),
                  attachment(picture(), "same.png", "image/png"), attachment(picture("EMBER 3479"), "same.png", "image/png")]
        self.send(4, "同名合成材料", files=buffer)
        files = self.state()["messages"][-2]["sharedFiles"]
        assert len(files) == len({f["id"] for f in files}) == 4
        for n, index, page, literal in [(5,0,2,"202"),(0,2,1,"4628")]:
            ask = f"核对第 {files[index]['number']} 个文件第 {page} 页的数字"
            result = self.send(n, ask)
            assert literal in result["text"] and not any(x in result["text"] for x in ("776", "3479", "903"))
            assert result["contextUsage"]["media"]["id"] == files[index]["id"]
        assert "超出" in self.send(1, f"核对第 {files[0]['number']} 个文件第 3 页的数字")["text"]
        self.memory("attach", id=self.pid)
        print("Same-name project and files isolated, missing page refused, no model uploads")

    def fact(self, n, question, answer, sources):
        result = self.send(n, question, model=True)
        usage = result["contextUsage"]
        print("Checked sources", usage["summarySources"], "expected", sources,
              "compacted", usage["compacted"], "answer matches", result["text"] == answer)
        assert result["text"] == answer and usage["summarySources"] == sources
        assert usage["compacted"] and usage["inputBytes"] <= usage["budgetBytes"]
        assert "例会是什么时候" not in str(self.wire) and "自然年" not in str(self.wire)
        self.record.setdefault("facts", []).append([result["seq"],sources])
        return usage

    def compact(self):
        for i in range(27):
            text = f"新星桥{i}项目统计周期约定为自然年。" if i < 5 else f"普通话题交流第{i}轮。"
            self.send(2*(i%3), text, model=True)
        self.fact(1, "项目当前统计周期是什么？", "自然月", [self.month])
        self.fact(2, "项目最初统计周期是什么？", "自然周", [self.week])
        self.fact(3, "项目最初和现在统计周期分别是什么，按沿革列出？", "自然周、自然月", [self.week, self.month])
        saved = self.memory("save", scope="conversation", field="length", value="short", audience="both", days=1)
        self.pref = next(item["id"] for item in saved["items"] if item["field"] == "length")
        use = self.fact(4, "项目当前统计周期是什么？", "自然月", [self.month])
        assert "对话详略" in use["memoryFields"]
        skip = self.fact(5, "本轮不用记忆，项目当前统计周期是什么？", "自然月", [self.month])
        assert skip["memorySkipped"] and not skip.get("memoryFields")
        print("Compaction, current/original/history, opt-in and one-turn skip")

    def recover(self, index):
        ids = self.task_ids()
        self.card(0, "回到刚才第三条，把审批意见改短一点", original=self.a)
        a, b, j = [self.snapshot(t) for t in self.cards]
        prior = self.baseline[0]
        assert a[0] == prior[0] and a[1] == prior[1]+1 and len(a[2]["opinion"]) < len(prior[2]["opinion"])
        assert [b, j] == self.baseline[1:]
        self.card(1, "取消原任务 " + self.b["code"], original=self.b)
        state = self.state()
        last = state["messages"][-1]
        self.old = dict(action="taskCancel", conversationId=self.cid, expectedRevision=state["revision"],
                        ticket=last["seq"]//2, proof=last["cancelConfirmation"]["proof"], confirm=True)
        command = self.menu(3)
        if index % 2:
            self.card(3, command, original=self.b)
        expire(self.service, self.b["taskId"])
        if not index % 2:
            assert "失效" in self.send(3, command)["text"]
        for n, text in enumerate(["取消原任务", "继续刚才的办理"]*2):
            result = self.send(n+4, text)
            assert not result.get("task") and not result.get("cancelConfirmation")
        self.card(5, self.menu(5), original=self.b)
        restored = self.card(2, "恢复原任务", original=self.b)
        self.old["expectedRevision"] = self.state()["revision"]
        assert self.user.post("/api/conversations", json=self.old).status_code == 409
        assert restored["cardRevision"] != self.b["cardRevision"] and restored["canCancel"]
        assert self.snapshot(restored)[0] != b[0] and not self.snapshot(restored)[2]["opinion"]
        assert self.snapshot(self.a) == a and self.snapshot(self.j) == j
        assert self.task_ids() == ids and self.effects() == (0,0)
        print("A edited once, B expired", "after" if index % 2 else "before", "pick, B restored, J unchanged")

    def finish(self):
        self.grants.set(self.owner, [], source_id=SOURCE)
        self.memory("delete", id=self.pref)
        self.restart_workspace()
        self.user, self.other = self.users["a"], self.users["b"]
        rows = {r["seq"]: r for r in self.state()["messages"]}
        assert not self.log_seqs.intersection(rows) and rows[self.doc_seq]["document"]["state"] == "current"
        self.fact(2, "项目当前统计周期是什么？", "自然月", [self.month])
        assert self.doc in self.send(4, "查看文稿版本")["text"]
        command = self.menu(3)
        state = self.state()
        stale = dict(state["context"], reply=self.doc_seq//2)
        cleared = change(self.user, state, "clear", conversationId=self.cid)
        self.epoch += 1
        assert not self.state()["messages"] and not view(self.other)["messages"]
        self.composer("clear", cleared)
        for body in (dict(self.old, expectedRevision=cleared["revision"]),
                     dict(action="present", expectedRevision=cleared["revision"], context=stale)):
            assert self.user.post("/api/conversations", json=body).status_code == 409
        assert "失效" in self.send(3, command)["text"]
        assert self.send(5, "项目统计周期是什么？", model=True)["text"] == "未约定"
        assert not self.send(1, "继续原任务").get("task")
        with self.service.tasks._connect() as db:
            for table in ("write_authorizations","business_draft_decisions"):
                assert not db.execute("SELECT 1 FROM " + table).fetchone()
            assert not db.execute("SELECT 1 FROM field_submissions WHERE submitted_at IS NOT NULL").fetchone()
        for key in self.keys:
            del self.oa.data["affairs"][key]
        self.oa.persist()
        self.grants.set(self.owner, ACCESS, source_id=SOURCE)
        print("Revocation, Workspace restart and epoch clear verified. No authorization or submission")

    def check_wire(self):
        """Separate negative and missing-evidence probes at all three real model boundaries."""
        # The continuity scenarios intentionally create six homonymous
        # projects. These probes require a distinct, unambiguous subject.
        results = []
        for case, statements in (
            ("negative", ("雾松项目交付日约定为周三。", "更正雾松项目交付日为周五。",
                          "雾松项目暂不取消周五交付。", "如果雾松项目交付日改为周四呢？")),
            ("missing", ("雾松项目交付日约定为周一。", "雾松项目交付日约定为周三，雾松项目交付日约定为周五。")),
        ):
            self.create("独立实收核对 " + case)
            self.cid, self.epoch = view(self.user)["activeId"], 1
            self.record = {"turns": []}
            for i, statement in enumerate(statements):
                source = self.send(2 * i, statement, model=True)["seq"]
                if i == 1:
                    correction = source
            for i in range(21):
                self.send(2 * i, "过渡话题第%d轮。" % i, model=True)
            for n in (0, 2, 4):
                question = "雾松项目当前交付日是哪天？请引用记录序号。"
                turn = self.send(n, question, model=True)
                body = "".join(map(content, self.wire))
                assert content(self.wire[-1]) == question
                if case == "negative":
                    assert "更正雾松项目交付日为周五" in body
                    assert turn["contextUsage"]["summarySources"] == [correction]
                    forbidden = ["周三", "周四", "已取消", "暂不取消"]
                else:
                    assert "现有材料不足以确认当前约定" in body
                    forbidden = ["周一", "周三", "周五"]
                assert not any(term in body for term in forbidden)
                results.append([case, self.routes[n], turn["seq"], sha256(body.encode()).hexdigest()])
                print("Verified supplemental payload", case, self.routes[n])
        return results

    def run(self, users, bots, models, labels, *, cross=False):
        self.users, self.models, self.bots = users, models, bots
        self.user, self.other = users["a"], users["b"]
        self.ends = {e["hostType"] + "-" + e["channel"]: e["id"] for e in view(self.user)["endpoints"]}
        assert set(self.ends) == set(labels)
        for i, start in enumerate(STARTS):
            self.routes = [STARTS[(i+n)%3] + ("-telegram" if n%2 else "-web") for n in range(6)]
            self.record = dict(start=start, turns=[], expired="after" if i%2 else "before")
            select_host(self.user, start)
            self.create("隔离贯穿验收 " + start)
            self.cid = view(self.user)["activeId"]
            self.epoch = 1
            print("Continuous thread starting on", start)
            with subprocess.Popen([self.node, "tests/support/conversation_matrix_composer.mjs"],
                    text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as self.ui:
                self.prepare(i)
                self.logs()
                self.documents()
                self.files()
                self.compact()
                self.recover(i)
                self.finish()
                self.ui.stdin.close()
                assert self.ui.wait(timeout=5) == 0
            self.records.append(self.record)
        wires = self.check_wire()
        report = Path("output/context-isolation-lab/conversation-matrix-continuity/results.json")
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps(dict(environment="loopback", restarted="Workspace", runs=self.records, wires=wires,
                                         authorizations=0, submissions=0), indent=2) + "\n")
        print(report)
