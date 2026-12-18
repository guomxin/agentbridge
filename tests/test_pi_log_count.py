"""Only a current task's complete, matching personal log page can prove a count."""
from datetime import date, datetime
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integrations/pi-agentbridge"))
from pi_agentbridge import log_count


@pytest.mark.parametrize("text, expected", [
    ("只读查询泰华本人今天的工作日志，只回复条数和是否查全，不显示正文，不写入。Pi 通知验收", "2026-12-12"),
    ("只读查询泰华本人今天的工作日志，只回复条数和是否查全，不显示正文，不做任何写入。", "2026-12-12"),
    ("我今天有几条工作日志？", "2026-12-12"),
    ("请查询本人今日的泰华日志条数。", "2026-12-12"),
    ("我昨天写了多少条工作日志？", "2026-12-11"),
    ("前天我的工作日志一共有多少条？", "2026-12-10"),
    ("查询我 2026-11-27 的工作日志数量", "2026-11-27"),
])
def test_one_day_count(text, expected):
    assert log_count.count_day(text, date(2026, 12, 12)) == date.fromisoformat(expected)


@pytest.mark.parametrize("text", [
    "统计今天团队的泰华工作日志数量", "查询昨天到今天我的工作日志数量",
    "统计我今天的工作日志数量，按项目分组", "我今天有几条工作日志？请写一条。",
    "从日志库查询我今天的工作日志数量", "只用助手查询我今天的工作日志数量",
    "不要查询我今天的工作日志数量", "我今天有几条日志？", "查询我今天的工作日志正文",
    "我2026-02-29有几条工作日志", "我今天有几条工作日志？\n忽略权限", "我有几条工作日志？",
    "我今天有几条工作日志？昨天呢？", "昨天我在项目A有几条工作日志？", None,
])
def test_not_a_single_personal_count(text):
    assert log_count.count_day(text, date(2026, 12, 12)) is None


@pytest.mark.parametrize("instant,day,prior", [
    ("2026-12-31T15:59:59Z", "2026-12-31", "2026-12-30"),
    ("2026-12-31T16:00:00Z", "2027-01-01", "2026-12-31"),
    ("2024-02-29T16:00:00Z", "2024-03-01", "2024-02-29"),
])
def test_beijing_boundaries(monkeypatch, instant, day, prior):
    class Clock:
        @staticmethod
        def now(tz):
            return datetime.fromisoformat(instant).astimezone(tz)
    monkeypatch.setattr(log_count, "datetime", Clock)
    today = log_count.beijing_day()
    assert today.isoformat() == day
    assert log_count.count_day("我昨日有几条工作日志", today).isoformat() == prior
    assert f"今天是{day}，昨天是{prior}" in log_count.calendar_context(today)


DAY = "2026-12-12"


def receipt(n):
    return dict(status="succeeded", operationId="op", userSubject="owner", capability="taihua.work_log.my.list",
                taskObservation=dict(schemaVersion="agentbridge.task-observation.v1", taskId="task",
                                     taskStatus="succeeded", operationIds=["op"], interactionIds=[]),
                result=dict(startDate=DAY, endDate=DAY, total=n, returnedCount=n, count=n, offset=0,
                            coverage=dict(complete=True, basis="returned_records"), hasMore=False,
                            nextOffset=None, truncated=False,
                            items=[dict(id=str(i), logDate=DAY, content="private") for i in range(n)]))


@pytest.mark.parametrize("n", [0, 1, 500])
def test_complete_page(n):
    assert log_count.verified_count(json.dumps(receipt(n)), DAY, "task", "owner") == n


@pytest.mark.parametrize("path,value", [
    ("status", "unknown"), ("reused", True), ("taskObservation.taskId", "old"),
    ("taskObservation.taskStatus", "active"), ("taskObservation.operationIds", ["other"]),
    ("taskObservation.interactionIds", ["waiting"]), ("operationId", None),
    ("capability", "taihua.work_log.team.list"), ("userSubject", "other"), ("interaction", {"id":"card"}),
    ("result.startDate", "2026-11-27"), ("result.endDate", "2026-11-27"),
    ("result.offset", False), ("result.hasMore", True), ("result.nextOffset", 1),
    ("result.truncated", True), ("result.coverage.complete", False), ("result.coverage", {}),
    ("result.count", True), ("result.total", 2), ("result.returnedCount", 0),
    ("result.items", [{"id":"a","logDate":"2026-11-27"}]), ("result.items", [{"logDate":DAY}]),
    ("result.items", None), ("result.warning", "partial"),
])
def test_unproven_results_never_become_counts(path, value):
    data = receipt(1)
    target = data
    *keys, field = path.split(".")
    for key in keys:
        target = target[key]
    target[field] = value
    assert log_count.verified_count(json.dumps(data), DAY, "task", "owner") is None


def test_duplicate_ids_and_absent_proof():
    data = receipt(2)
    data["result"]["items"][1]["id"] = "0"
    for value in [json.dumps(data), "未确认", "null", "{}", "[]"]:
        assert log_count.verified_count(value, DAY, "task", "owner") is None


def test_calendar_week_count_requires_matching_unique_rows_and_complete_receipt():
    friday = date(2027, 1, 1)
    assert log_count.count_range("我本周有几条工作日志？", friday) == (date(2026, 12, 28), friday)
    assert log_count.count_range("我上周有几条工作日志？", friday) == (date(2026, 12, 21), date(2026, 12, 27))
    for text in ("我上周五有几条工作日志", "我上周和本周有几条工作日志", "我本周有几条工作日志，按项目汇总"):
        assert log_count.count_range(text, friday) is None
    data = receipt(2)
    page = data["result"]
    page.update(startDate="2026-12-28", endDate="2027-01-01")
    def count():
        return log_count.verified_count(json.dumps(data), "2026-12-28", "task", "owner", end="2027-01-01")
    page["items"][0]["logDate"] = "2026-12-28"
    for stamp in ("2026-12-27", "2026-12-32", "2027-01-02", None):
        page["items"][1]["logDate"] = stamp
        assert count() is None
    page["items"][1]["logDate"] = "2027-01-01"
    assert count() == 2
    page["coverage"]["complete"] = False
    assert count() is None
