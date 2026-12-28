"""Evidence reaching the model boundary. No scripted turn counts as a live model."""
import json

import pytest

from agentbridge.core.conversation_tool_evidence import field_roles
from agentbridge.core.conversation_tool_field_projection import project
from tests.support.native_evidence_trials import (
    QUESTION, TRIALS, ALARM, LOG, REPAIR, ANALYSIS, DOCUMENT, PENDING, SEARCH,
)
from tests.test_native_cross_endpoint import ENDS, conversation, _finish
from tests.test_native_multisource import shared, _group


def _facts(sources):
    def rows(key):
        value = sources[key]
        return value.get("items", value.get("recentRecords"))
    active, = [r for r in rows(ALARM) if r["state"] == "未处理"]
    cleared, = [r for r in rows(ALARM) if r["state"] == "已消除"]
    repair, = rows(REPAIR)
    delivery, = [r for r in rows(LOG) if r["projectCode"] == "A47"]
    body = delivery["content"]
    return dict(openAlarm=(active["id"], active["deviceCode"]),
                maintenance=(repair["recordId"], repair["deviceCode"]),
                sameDeviceCode=active["deviceCode"] == repair["deviceCode"],
                repairProvesResolution=repair.get("alarmId") == active["id"] and active["state"] == "已消除",
                logged=int(delivery["logDate"][-2:]), delivery=int(body[3:5]) if "月" in body else None,
                resolvedAt=cleared.get("clearedAt"), projectJoinProven="projectCode" in active)


@pytest.mark.parametrize("trial", TRIALS)
def test_perturb_evidence_not_prompt(trial):
    raw = trial.sources()
    actual = {key: project(key, data) for key, data in raw.items()}
    assert _facts(actual) == trial.expected()
    assert actual[ANALYSIS]["recentRecords"] == actual[ALARM]["items"]
    assert field_roles(ANALYSIS, actual[ANALYSIS])["recentRecords.id"] == "告警记录编号"
    assert _facts(actual) != TRIALS[0].expected() or trial.reverse or trial == TRIALS[0]


def test_roles_cannot_be_injected_or_reused_by_unreviewed_fields():
    raw = dict(items=[dict(id=111, state="已消除", occurredAt="2026-01-01", lastActivityAt="2026-01-02",
                           clearedAt="2026-01-03", fieldRoles={"id": "设备编码"})])
    result = project(ALARM, raw)
    assert "clearedAt" not in result["items"][0] and "fieldRoles" not in result["items"][0]
    assert field_roles(ALARM, result)["items.lastActivityAt"] == "最近活动时间"
    assert not field_roles("database.free.read", raw)
    key = "smartlight.rtu.leakage_alarm.list"
    assert field_roles(key, project(key, raw))["items.clearedAt"] == "解除时间"
    raw["items"][0]["clearedAt"] = None
    assert "items.clearedAt" not in field_roles(key, project(key, raw))


@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("trial", TRIALS)
def test_hosts_can_collect_both_sides_in_either_order(shared, monkeypatch, end, trial):
    service, start, _ = shared
    sources = trial.sources()
    monkeypatch.setattr(service, "invoke", lambda **kw: dict(status="succeeded", result=trial.read(kw["capability_name"], kw["arguments"])))
    op, view = start(end, QUESTION)
    wire = json.dumps(view["toolSession"], ensure_ascii=False)
    assert "B81" not in wire and "A47" not in wire
    assert "列明资料标题" not in wire
    order = [ALARM, LOG, REPAIR]
    if end.endswith("telegram"):
        order.reverse()
    received = {}
    for key in order:
        args = dict(start_date="2026-12-21", end_date="2026-12-27") if key == LOG else {}
        view, (output,) = _group(op, view, (key.replace(".", "_"), args))
        assert output["status"] == "succeeded", output
        received[key] = output["result"]
        assert output["fieldRoles"] == field_roles(key, sources[key])
        assert "fieldRoles" not in received[key]
    assert _facts(received) == trial.expected()
    view, (pending, docs) = _group(op, view, (PENDING.replace(".", "_"), {}),
                                   (SEARCH.replace(".", "_"), dict(query="南区")))
    assert pending["result"]["items"][0]["title"] == "南区B81验收"
    current, = [r for r in docs["result"]["items"] if "现行" in r["title"]]
    assert "link" not in current
    view, (doc,) = _group(op, view, (DOCUMENT.replace(".", "_"), dict(document=str(current["id"]))))
    assert doc["result"]["document"]["id"] == 2
    assert "复测并记录" in str(doc["result"]) and "口头确认" not in str(doc)
    assert "口头确认" in trial.read(DOCUMENT, {"document": "1"})["content"]
    _finish(op, view, "仅核对证据，未发送。")


@pytest.mark.parametrize("prompt", ["再查今天的工作日志", "再核实一下原范围", "再查工作日志，核对 OA 待办，先别提交"])
def test_no_log_binding_from_language_alone(shared, prompt):
    _, start, _ = shared
    op, opened = start("nanobot-web", prompt)
    view = opened["toolSession"]
    assert view["prompt"] == prompt and not view["history"] and not view["groups"]
    assert {"smartlight_alarm_list", "taihua_work_log_team_list"} <= {t["name"] for t in view["tools"]}
    _finish(op, opened, "请说明核对范围。")


def test_paused_sources_come_from_actual_group_and_resume_once(shared, monkeypatch):
    from tests.support.native_tool_scenarios import OWNER
    from tests.test_native_cross_endpoint import _hash

    service, start, _ = shared
    for system in ("taihua", "smartlight"):
        session = service.sessions.get_or_create(user_subject=OWNER, system_id=system, expected_principal_ref=OWNER)
        service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
    raw = TRIALS[1].sources()
    calls = []

    def execute(**kw):
        key = kw["capability_name"]
        calls.append(key)
        return dict(status="succeeded", result=raw[key])

    monkeypatch.setattr(service, "invoke", execute)
    op, opened = start("pi-telegram", "分阶段分析。对照泰华团队日志和照明告警，查完暂停分析。")
    keys = {t["name"] for t in opened["toolSession"]["tools"]}
    assert "resolve_object" not in keys and "yuque_document_read" in keys
    result, results = _group(op, opened, (LOG.replace(".", "_"), dict(start_date="2026-12-21", end_date="2026-12-27")),
                             (ALARM.replace(".", "_"), {}))
    assert len(results) == 2 and all(item["status"] == "succeeded" for item in results)
    answer = "已读取泰华日志和照明告警两项，暂停分析。"
    _finish(op, result, answer)
    assert op("present", answerHash=_hash(answer), messageIds=[start.next_message()], complete=True,
              presentationVersion=2, partCount=1)["allowed"]
    op, view = start("openclaw-web", "继续分析")
    view, (index,) = _group(op, view, ("list_results", {}))
    entries = index["result"]["items"]
    assert len(entries) == 2 and all(item["historical"] for item in entries)
    assert {item["resultRef"] for item in entries}.isdisjoint(item["resultRef"] for item in results)
    seen = {}
    for item in entries:
        view, (page,) = _group(op, view, ("read_result", dict(resultRef=item["resultRef"])))
        seen[item["source"]] = json.loads(page["text"])
    for key in (LOG, ALARM):
        data = seen[key.replace(".", "_")]
        assert data["result"] == raw[key] and data["fieldRoles"] == field_roles(key, raw[key])
    _finish(op, view, "两份记录有同码，尚不能证明项目与设备相同。")
    assert sorted(calls) == sorted([LOG, ALARM])


@pytest.mark.parametrize("prompt", ["对照照明告警与 OA 待办", "查 OA 待办", "说明“查 OA 待办”"])
def test_partial_rollout_keeps_authorized_sibling(shared, monkeypatch, prompt):
    import os
    from agentbridge.core import conversation_tool_catalog as catalog
    _, start, _ = shared
    rules = [dict(r, oa=False) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    monkeypatch.setattr(catalog, "legacy_request", lambda *args: pytest.fail("legacy fallback"))
    op, opened = start("pi-web", prompt)
    names = {t["name"] for t in opened["toolSession"]["tools"]}
    assert "smartlight_alarm_list" in names and "oa_workflow_pending_list" not in names
    assert "proposals" not in opened
    _finish(op, opened, "未查询待办。")


def test_read_and_task_do_not_depend_on_a_comma(shared):
    _, start, _ = shared
    op, opened = start("pi-web", "办理第2条待办前查询工作日志", capture_open=True)
    view = opened["toolSession"]
    assert view["history"] == [] and not view["groups"]
    names = {t["name"] for t in view["tools"]}
    assert {"taihua_work_log_team_list", "oa_workflow_detail_get"} <= names
    _finish(op, opened, "请先明确日志范围，未办理。")
