"""Common route regression. Synthesized calls exercise the real turn queue, not a live model."""
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from agentbridge.core import conversation_tool_catalog as catalog
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.native_tool_scenarios import OWNER, mark_rendered
from tests.test_native_cross_endpoint import ENDS, ROUTE, _finish, _hash, conversation
from tests.test_native_multisource import SEARCH, READ, _group

ROOT = Path(__file__).resolve().parents[1]
REPAIRS = "smartlight_maintenance_record_list"
QUESTION = ("查询智慧照明 RTU 型号，按型号查语雀安装手册，列出候选文档，逐份阅读后比较安装要求，"
            "核对首份版本，再回查照明维修记录，核对设备是否有维修。")
FOLLOWUP = "只复核刚才已有的结果，告诉我维修记录的检修日期。"


def _route(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "integrations/nanobot-agentbridge"))
    extra = dict(smartlight=True, links=True, navigation=True)
    rows = json.loads(os.environ[catalog.ROUTES])
    rules = [{k: v for k, v in row.items() if k != "subject"} | extra for row in rows]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(dict(version=2, subjects=[OWNER, "synthetic-other"], routes=rules)))


def _openclaw(requests):
    """Replay every checked snapshot through the actual JS projector in one process."""
    node = shutil.which("node")
    if not node:
        pytest.skip("OpenClaw projection needs Node.js")
    program = """
        import assert from 'node:assert/strict';
        import { readFileSync } from 'node:fs';
        import { nativeRequest } from './integrations/openclaw-agentbridge/lib/conversation-native.js';
        const {requests, model, protocol} = JSON.parse(readFileSync(0, 'utf8'));
        for (const [view, expected] of requests) {
            const {body, proof} = nativeRequest(view, view.prompt, model, protocol);
            assert.deepEqual(proof, expected);
            const {messages} = JSON.parse(body);
            const calls = messages.flatMap(m => m.tool_calls ?? []).map(call => call.id);
            assert.deepEqual(calls, messages.filter(m => m.role === 'tool').map(m => m.tool_call_id));
            assert.deepEqual(calls, view.groups.flatMap(g => g.calls.map(c => c.nativeId)));
        }
    """
    subprocess.run([node, "--input-type=module", "-e", program], cwd=ROOT, timeout=30, check=True,
                   input=catalog.encode(dict(requests=requests, **ROUTE)))


class Host:
    """Use only the tools and result bytes returned over the shared protocol."""
    def __init__(self, session, endpoint, prompt, *, turn_limits=None):
        self.service, self.start, self.visible = session
        self.endpoint = endpoint
        self._op, self.view = self.start(endpoint, prompt, turn_limits=turn_limits)
        self.prompt, self.previous, self.step = prompt, None, 1
        self.requests = []

    def op(self, action, **data):
        from nanobot_agentbridge.native_turn import _encoded, _validate_view
        if action == "check":
            view = self.view["toolSession"]
            _, _, payload = _validate_view(view, self.prompt, self.step, self.previous, False)
            proof = dict(step=self.step, catalogRevision=view["catalogRevision"],
                         loadedHash=_hash(view["system"]), payloadDigest=_hash(payload.decode()))
            assert proof.items() <= data.items()
            if self.endpoint.startswith("openclaw-"):
                self.requests.append((view, proof))
        elif action == "toolStep":
            self.previous = _encoded([{k: v for k, v in call.items() if k != "callId"} for call in data["calls"]])
            self.step += 1
        return self._op(action, **data)

    def call(self, name, **args):
        if name not in {t["name"] for t in self.view["toolSession"]["tools"]}:
            assert name != "describe"
            self.call("describe", keys=[name])
            assert name in {t["name"] for t in self.view["toolSession"]["tools"]}
        self.view, (out,) = _group(self.op, self.view, (name, args))
        return out

    def read(self, ref):
        offset, chunks = 0, []
        while True:
            page = self.call("read_result", resultRef=ref, offset=offset)
            assert page["offset"] == offset and page["resultRef"] == ref
            chunks.append(page["text"])
            if page["nextOffset"] is None:
                break
            assert page["nextOffset"] > offset
            offset = page["nextOffset"]
        return json.loads("".join(chunks))

    def result(self, name, **args):
        output = self.call(name, **args)
        if "text" in output:
            output = self.read(output["resultRef"])
        assert output.get("status") == "succeeded", output
        return output["result"]

    def present(self, text):
        _finish(self.op, self.view, text)
        if self.endpoint.startswith("openclaw-"):
            assert len(self.requests) == self.step
            _openclaw(self.requests)
        if self.endpoint.endswith("web"):
            mark_rendered(SimpleNamespace(store=self.service.workspace, reply=self.view))
        else:
            assert self.op("present", answerHash=_hash(text), messageIds=[self.start.next_message()],
                           complete=True, presentationVersion=2, partCount=1)["allowed"]
        assert self.visible()[-1] == text


def _source(service, monkeypatch, endpoint, model, matching, last_page):
    calls = []
    session = service.sessions.get_or_create(user_subject=OWNER, system_id="smartlight", expected_principal_ref=OWNER)
    service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
    manuals = [dict(id=700+i, title="安装手册") for i in range(12)]
    if matching != 11:
        manuals.reverse()
    matched = manuals[matching - 1]["id"]

    def invoke(**kw):
        assert kw["user_subject"] == OWNER and kw["origin_endpoint_id"] == endpoint
        name, args = kw["capability_name"], kw["arguments"]
        calls.append((name, args))
        if name == "smartlight.rtu.status.list":
            result = dict(page=1, size=1, items=[dict(id=17, model=model, code="RT17")])
        elif name == "yuque.document.search":
            assert args == {"query": model}
            result = dict(items=manuals)
        elif name == "yuque.document.read":
            doc = next(d for d in manuals if str(d["id"]) == args["document"])
            # The revision of the first document is beyond the first projected page.
            body = ("屏蔽层必须可靠接地。" * 500 if doc == manuals[0] else "检查出线。" * 570)
            body += f"{model} 要求预留 48 厘米。" if doc["id"] == matched else "已废止。"
            result = dict(document=doc, content=body + f"修订号 V{doc['id']}")
        else:
            assert name == "smartlight.maintenance_record.list"
            page = args["page"]
            result = dict(page=page, size=1, total=last_page, items=[
                dict(recordId=900+page, deviceCode="RT17" if page == last_page else "RT99",
                     overhauledAt="2026-12-24" if page == last_page else "2026-12-09")])
        return dict(status="succeeded", result=result)

    monkeypatch.setattr(service, "invoke", invoke)
    return calls, matched


@pytest.mark.parametrize("endpoint", ENDS)
def test_chain_keeps_evidence_after_eviction_and_handoff(conversation, monkeypatch, endpoint):
    service, start, visible = conversation
    _route(monkeypatch)
    model, matching, last_page = "MX17", 11, 2
    calls, matched = _source(service, monkeypatch, endpoint, model, matching, last_page)
    host = Host(conversation, endpoint, QUESTION)
    assert model not in str(host.view)
    source = host.call(READ, page=1, size=1)
    rtu, = source["result"]["items"]
    candidates = host.result(SEARCH, query=rtu["model"])["items"]
    assert len(candidates) == 12
    documents = []
    for item in candidates:
        output = host.call("yuque_document_read", document=str(item["id"]))
        if not documents:
            first_step = host.view["toolSession"]["step"] - 1
            assert output["nextOffset"] and "修订号" not in output["text"]
            first_id = item["id"]
            first_group = host.view["toolSession"]["groups"][-1]
        document = host.read(output["resultRef"])["result"]
        assert document["document"]["id"] == item["id"]
        documents.append(document)
    hits = [d for d in documents if rtu["model"] in d["content"]]
    assert [d["document"]["id"] for d in hits] == [matched]
    assert "48 厘米" in hits[0]["content"]
    assert first_group not in host.view["toolSession"]["groups"]

    prior_count = len(calls)
    records = host.result("list_results")["items"]
    older, = [entry for entry in records if entry["step"] == first_step]
    original = host.read(older["resultRef"])["result"]
    assert original == documents[0] and original["content"].endswith(f"V{first_id}")
    assert len(calls) == prior_count

    repairs = []
    for page in range(1, last_page + 1):
        repairs.extend(host.result(REPAIRS, page=page, size=1)["items"])
    repair, = [item for item in repairs if item["deviceCode"] == rtu["code"]]
    assert repair["recordId"] == 900 + last_page
    assert [int(a["document"]) for n, a in calls if n == "yuque.document.read"] == [d["id"] for d in candidates]
    answer = f"首份修订号 V{first_id}。{rtu['model']} 见手册 {matched}，预留 48 厘米。维修编号 {repair['recordId']}。"
    host.present(answer)
    prior_count = len(calls)
    other = ENDS[(ENDS.index(endpoint) + 3) % len(ENDS)]
    next_host = Host(conversation, other, FOLLOWUP, turn_limits={"noFetch": True})
    history = next_host.result("list_results")["items"]
    archived = [item for item in history if item.get("historical") and item["source"] == REPAIRS]
    assert len(archived) == last_page
    rows = [next_host.read(item["resultRef"])["result"]["items"][0] for item in archived]
    recovered, = [r for r in rows if r["recordId"] == repair["recordId"]]
    assert recovered["overhauledAt"] == "2026-12-24"
    next_host.present(f"检修日期为 {recovered['overhauledAt']}。")
    assert len(calls) == prior_count
    grant_permissions(service.user_grants, OWNER, set(PERMISSIONS) - {"yuque.content.read"})
    assert answer not in visible() and not host.op("deliver", answerHash=_hash(answer)).get("allowed")
