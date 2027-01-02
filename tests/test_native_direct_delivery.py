"""Seven short reads through six native routes, with scripted model and synthetic delivery peers.

For paired offline probes run this script by absolute path with PYTHONPATH=. from each
checkout. Use --baseline on the pre-display checkout. No production connections.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import tempfile
from time import monotonic, sleep
from uuid import uuid4

import pytest

from agentbridge.core import conversation_presentation as presentation, conversation_skills as skills
from agentbridge.core import conversation_tool_catalog as catalog
from tests import test_native_cross_endpoint as cross, test_task_plan_store as plans
from tests.support.native_tool_scenarios import OWNER
from tests.test_native_parity import _bind_tasks
from tests.test_native_read_routes import _setup_sql


CASES = {
    "T049": ("oa_workflow_pending_list", "列出我的 OA 待办", {"limit": 10}),
    "T056": ("smartlight_alarm_list", "列出照明 RTU 告警", {}),
    "T086": ("taihua_work_log_my_list", "列出我在泰华 2026 年 12 月 28 日的日志",
             {"start_date": "2026-12-28", "end_date": "2026-12-28"}),
    "T090": ("yuque_document_search", "在语雀搜索安装手册，列出结果", {"query": "安装手册"}),
    "T108": ("database_capabilities", "列出我可用的数据库", {}),
    "T106": ("agentbridge_task_plan_get", "列出这个计划的步骤和状态", {}),
    "T101": ("agentbridge_skill_catalog", "列出我可用的业务助手", {}),
}


def _fixtures(service, mp, case):
    _setup_sql(service, mp)
    _bind_tasks(service, mp)
    for system in ("smartlight", "taihua"):
        sid = service.sessions.get_or_create(user_subject=OWNER, system_id=system, expected_principal_ref=OWNER)
        service.sessions.activate(sid["session_id"], observed_principal_ref=OWNER)
    rules = [dict(r, autonomy=True, links=True, plans=True) for r in json.loads(os.environ[catalog.ROUTES])]
    mp.setenv(catalog.ROUTES, json.dumps(rules))
    key, prompt, defaults = CASES[case]
    args = dict(defaults)
    if case == "T101":
        owner = "user:" + OWNER
        service.skills.save(owner, {"oa-pending": {"profiles": ["single", "batch"]}},
                            expected_revision=service.skills.config(owner)["revision"], actor=OWNER, reason="隔离回放")
    if case == "T106":
        plan, _ = service.task_plans.create(user_subject=OWNER, parent_task_id="synthetic",
            compiled_plan=plans.TaskPlanStoreTests().compiled(), proposal_source="agent_host",
            coordinator_lease_version=1, idempotency_key="plan")
        args["plan_id"] = plan["plan_id"]
        prompt += " " + args["plan_id"]
    records = {
        "T049": ("oa.workflow.pending.list", dict(collection="pending", count=8, total=8, page=0,
            coverage=dict(status="complete", hasMore=False, matchedCount=8, scannedCount=8),
            items=[dict(title=f"合成待办{i}", affair_id=f"private-{i}", date="2026-12-28", read=False)
                   for i in range(1, 9)])),
        "T056": ("smartlight.alarm.list", dict(total=2, truncated=False, items=[
            dict(id=i, device=f"合成设备{i}", occurredAt="2026-12-28 12:00:00") for i in (1, 2)])),
        "T086": ("taihua.work_log.my.list", dict(total=2, count=2, hasMore=False,
            startDate="2026-12-28", endDate="2026-12-28", items=[
                dict(logDate="2026-12-28", content=f"合成记录{i}", hours=1) for i in (1, 2)])),
        "T090": ("yuque.document.search", dict(total=2, count=2, page=1, hasMore=False, items=[
            dict(id=i, title=f"安装手册{i}") for i in (1, 2)])),
    }
    markers = {
        "T049": [f"合成待办{i}" for i in range(1, 9)],
        "T056": ["合成设备1", "合成设备2"],
        "T086": ["合成记录1", "合成记录2"],
        "T090": ["安装手册1", "安装手册2"],
        "T108": ["合成日志库"],
        "T106": ["queued"],
        "T101": [entry["name"] for entry in skills.shared_catalog(service, OWNER)["items"]],
    }[case]
    assert markers
    return key, prompt, args, records.get(case), markers


def _probe(directory, mp, endpoint, case, *, baseline=False, provider_ms=0, tail=None):
    mp.syspath_prepend(str(Path.cwd() / "tests/support"))
    import native_autonomy_experiment as loops

    mp.setattr(socket.socket, "connect", lambda *_: pytest.fail("Unexpected connection"))
    service, start, visible = cross.conversation.__wrapped__(directory, mp)
    key, prompt, args, record, markers = _fixtures(service, mp, case)
    if not baseline:
        args["display"] = "list"
        if case in ("T101", "T108"):
            args["onlyResult"] = True
    timing = {}
    model_calls, business_calls = [], []

    def elapsed():
        return round((monotonic() - began) * 1000, 3)

    def invoke(**kw):
        assert record and kw["user_subject"] == OWNER and kw["capability_name"] == record[0]
        assert "display" not in kw["arguments"]
        business_calls.append(kw["capability_name"])
        timing["downstreamReadyMs"] = elapsed()
        return dict(status="succeeded", result=record[1])

    def generate(message, system, history, names, results, events, initial):
        model_calls.append(elapsed())
        if provider_ms:
            sleep(provider_ms / 1000)
        if results:
            if tail:
                tail.result()
            assert baseline, (case, endpoint, "unexpected second model request")
            assert len(results) == 1 and all(m in str(results[0][1]) for m in markers)
            return "\n".join(f"{i}. {m}" for i, m in enumerate(markers, 1))
        assert key in names, (case, endpoint, "tool absent")
        return [dict(nativeId=uuid4().hex, key=key, args=args)]

    original = cross.turns.host_call

    def observed(*values, **kwargs):
        action = values[4]
        before = monotonic()
        answer = original(*values, **kwargs)
        if action == "toolStep":
            assert answer["mode"] == ("continue" if baseline else "direct"), (case, endpoint, answer.get("mode"))
            timing["toolMs"] = round((monotonic() - before) * 1000, 3)
            timing["toolReadyMs"] = elapsed()
        elif action == "deliver":
            timing["deliverableMs"] = elapsed()
        return answer

    mp.setattr(cross.turns, "host_call", observed)
    mp.setattr(service, "invoke", invoke)
    mp.setattr(loops, "business_answers", generate)
    began = monotonic()
    answer = loops.turn(service, start, OWNER, endpoint, prompt, [])
    # A single complete projection and a single synthetic endpoint acknowledgement.
    timing["receiptMs"] = elapsed()
    assert visible()[-1] == answer and all(m in answer for m in markers)
    assert not any(ref in answer for ref in ("private-", "rowRef", "resultRef", "listRef"))
    if not baseline:
        assert answer.count("|\n") == len(markers) + 1
    with service.workspace._connect() as db:
        turn = db.execute("SELECT * FROM conversation_turns WHERE state='answered'").fetchone()
        assert presentation.origin(db, turn)
        assert not db.execute("SELECT 1 FROM conversation_actions").fetchone()
    assert len(model_calls) == (2 if baseline else 1)
    assert len(business_calls) == int(record is not None)
    return dict(endpoint=endpoint, case=case, baseline=baseline, syntheticReceipt=True, scriptedModel=True,
                providerDelayMs=provider_ms, modelCalls=len(model_calls), firstUsableMs=timing["receiptMs"],
                downstreamCalls=len(business_calls), rows=len(markers), **timing)


@pytest.mark.parametrize("endpoint", cross.ENDS)
@pytest.mark.parametrize("case", CASES)
def test_first_projection_requires_no_second_model_turn(tmp_path, monkeypatch, endpoint, case):
    _probe(tmp_path, monkeypatch, endpoint, case)


def test_complete_oa_list_arrives_before_ten_second_optional_text(tmp_path, monkeypatch):
    with ThreadPoolExecutor(max_workers=1) as pool:
        tail = pool.submit(sleep, 10)
        result = _probe(tmp_path, monkeypatch, "nanobot-web", "T049", tail=tail)
        assert result["rows"] == 8 and not tail.done()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--provider-ms", type=int, default=100)
    parser.add_argument("--out", type=Path, required=True)
    options = parser.parse_args()
    with options.out.open("x") as out:
        for index in range(options.rounds):
            for endpoint in cross.ENDS:
                for case in CASES:
                    with tempfile.TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as mp:
                        row = _probe(Path(directory), mp, endpoint, case, baseline=options.baseline,
                                     provider_ms=options.provider_ms)
                        print(json.dumps(dict(row, sample=index + 1)), file=out, flush=True)
