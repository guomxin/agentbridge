"""Read-only, synthetic evidence for calendar dates outside OA."""

import json
from unittest.mock import patch

import pytest

from agentbridge.core import conversation_tool_database as database
from agentbridge.database.content import add_evidence, compile_query
from tests.test_native_tool_field import ALARM, MY, TEAM, binding  # noqa: F401


WINDOW = {"start_date": "2026-02-23", "end_date": "2026-03-01"}


@pytest.mark.parametrize("key", [MY, TEAM])
@pytest.mark.parametrize("value", [None, "2026-02-30", "2026-02-23junk", "02-23 13:55"])
def test_log_date_cannot_come_from_created_at_or_a_prefix(binding, key, value):
    _, _, _, adapters, call = binding
    rows = [dict(id=1, logDate=value, createdAt="2026-02-23", updatedAt="2026-02-24", content="PRIVATE")]
    payload = rows if key == MY else dict(content=rows, totalElements=1)
    with patch.object(adapters["taihua"], "_authorized_json", return_value=payload) as request:
        assert call(key, **WINDOW) == dict(status="unavailable", reason="LOG_DATE_UNVERIFIED", dateBasis="logDate")
    assert request.call_count == 1
    assert all(day in request.call_args.args[2] for day in WINDOW.values())


def test_log_date_coverage_retains_the_paged_scope(binding):
    _, _, _, adapters, call = binding
    row = dict(id=1, logDate="2026-02-24", createdAt="2026-03-27")
    with patch.object(adapters["taihua"], "_authorized_json", side_effect=[
        dict(content=[row], totalElements=2), dict(content=[], totalElements=0),
    ]):
        page = call(TEAM, **WINDOW)["result"]
        empty = call(TEAM, **WINDOW)["result"]
    assert page["coverage"]["dateBasis"] == "logDate"
    assert page["coverage"]["status"] == "partial" and page["coverage"]["matchedCount"] == 1
    assert empty["coverage"]["status"] == "empty" and empty["coverage"]["complete"]


@pytest.mark.parametrize("basis", ["comment_created_at", "log_date"])
def test_comment_date_basis_survives_database_projection(basis):
    args = dict(start_date="2026-02-23", end_date_exclusive="2026-03-01")
    if basis == "log_date":
        args["date_basis"] = basis
    plan = compile_query(database.COMMENTS, args)
    row = dict(id=5, work_log_id=1, content="合成评论", log_content="合成日志",
               created_at="2026-02-26 09:00:00", log_date="2026-02-23")
    raw = dict(rows=[row], truncated=True)
    add_evidence(raw, plan, 3)
    result = database._project(raw, database.COMMENTS, args, {})
    assert result["date_basis"] == basis
    assert result["rows"][0]["created_at"] != result["rows"][0]["log_date"]
    assert result["total_matching"] == 3 and result["returned"] == 1 and result["has_more"]


def test_rtu_missing_event_times_cannot_form_a_latest_group(binding):
    _, _, _, adapters, call = binding
    lighting = adapters["smartlight"]
    record = dict(hitchAlarmId=3, createTime="2026-02-25 17:01:00")
    with patch.object(lighting, "_principal_context", return_value={}), patch.object(
        lighting, "_alarm_list_page", return_value={"RtuHisHitchAlarm": [record, dict(occurDate="2026-02-23")]},
    ):
        result = call("smartlight_alarm_list")["result"]
    assert result["items"][1]["occurredAt"] is result["items"][1]["lastActivityAt"] is None
    assert result["coverage"]["parseableCount"] == 1
    assert result["latestGroup"] is None and not result["sort"]["verified"]
    assert result["coverage"]["status"] == "date_incomplete"


@pytest.mark.parametrize("key", [ALARM, "smartlight_lamp_alarm_analysis", "smartlight_rtu_leakage_analysis"])
def test_alarm_activity_trend_uses_only_real_activity_for_all_pages(binding, key):
    _, _, _, adapters, call = binding
    lighting = adapters["smartlight"]
    rows = [dict(occurDate="2026-02-23", lastDate="2026-02-24 11:50:00") for _ in range(21)]
    rows += [dict(occurDate="2026-02-23", alarmAddDate="2026-02-23"),
             dict(lastDate="2026-02-24 99:99:99")]
    payload = dict(list=rows, total=len(rows))
    params = dict(WINDOW, time_field="last_activity") if key == ALARM else WINDOW
    with patch.object(lighting, "_principal_context", return_value=dict(userId="a", organroleId="b")), \
            patch.object(lighting, "_authorized_post_json", return_value=payload):
        result = call(key, **params)["result"]
    assert result["dailyTrend"] == [dict(date="2026-02-24", count=21)]
    assert result["coverage"] == dict(status="date_incomplete", dateBasis="lastActivityAt",
                                    complete=False, dateScope="analyzed_records",
                                    scannedCount=23, parseableCount=21, matchedCount=21)


def test_maintenance_missing_wrong_day_empty_partial_and_failed_are_distinct(binding):
    _, _, _, adapters, call = binding
    lighting = adapters["smartlight"]
    dated = [dict(overhaulTimeStr="2026-02-27 18:00:00"), dict(overhaulTime="2026-03-03"),
             dict(createTime="2026-02-25"), dict(overhaulTimeStr="02-27")]
    with patch.object(lighting, "_principal_context", return_value=dict(organroleId="a")), \
            patch.object(lighting, "_authorized_post_json", side_effect=[
                dict(list=dated, total=4), dict(list=[], total=1), dict(list=[], total=0), {},
            ]) as request:
        dates, partial, empty, failed = [call("smartlight_maintenance_record_list", **WINDOW) for _ in range(4)]
    coverage = dates["result"]["coverage"]
    assert coverage == dict(status="date_incomplete", dateBasis="overhauledAt", complete=False,
                            dateScope="returned_page", scannedCount=4, parseableCount=2, matchedCount=1)
    assert partial["result"]["coverage"]["status"] == "partial"
    assert empty["result"]["coverage"]["status"] == "empty"
    assert failed == {"status": "unavailable"}
    assert request.call_count == 4
    for args in request.call_args_list:
        query = json.loads(args.args[2]["json"])
        assert (query["_startTime"], query["_endTime"]) == tuple(WINDOW.values())
