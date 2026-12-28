"""Batch 5 field reads using isolated Central accounts and synthetic adapter responses."""

from contextlib import nullcontext
import json
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from agentbridge.adapters.smartlight import SmartlightCentralAdapter
from agentbridge.adapters.taihua import TaihuaCentralAdapter
from agentbridge.core import conversation_tool_field as field
from tests.authorization_fixtures import grant_permissions
from tests.support.native_tool_scenarios import OWNER, workspace


BOTH = {"smartlight": True, "taihua": True}
ALARM = "smartlight_alarm_analysis"
TEAM = "taihua_work_log_team_list"
MY = "taihua_work_log_my_list"
PROJECT = "taihua_project_search"


@pytest.fixture
def binding(tmp_path):
    with workspace(tmp_path) as (service, _, endpoint, _, host, token):
        row = dict(subject=OWNER, endpoint=endpoint, run="isolated-run")
        state = dict(view=dict(groups=[], prompt="查一下最近三天的照明告警并按工区统计"))
        adapters = dict(
            smartlight=SmartlightCentralAdapter(base_url="https://lighting.invalid/smartlight"),
            taihua=TaihuaCentralAdapter(base_url="https://logs.invalid"),
        )
        for domain, adapter in adapters.items():
            service._adapters_by_system[domain] = adapter
            service._worker_factories_by_system[domain] = lambda *_: nullcontext(
                Mock(spec=["restore_session_state", "capture_session_state"], capture_session_state=lambda: {"cookies": []})
            )
            session = service.sessions.get_or_create(user_subject=OWNER, system_id=domain, expected_principal_ref=OWNER)
            service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
            service.session_states.save(session["session_id"], {"cookies": []})

        def call(key, **args):
            return field.execute(service, host, token, row, state, key, args, str(uuid4()))

        yield service, token, state, adapters, call


def test_closed_index_grants_and_independent_systems(binding):
    service, token, _, _, call = binding

    def names(route):
        return {t["name"] for t in field.definitions(service, OWNER, token, route)}

    aliases = {"smartlight_leakage_analysis", "smartlight_leakage_summary"}
    assert len(field.KEYS) == 32
    assert names(BOTH) == field.KEYS - aliases
    assert names({"smartlight": True}) == {k for k in names(BOTH) if k.startswith("smartlight_")}
    assert names({"taihua": True, "smartlight": 1}) == {
        MY, TEAM, PROJECT, "taihua_session_login", "taihua_session_status"
    }
    assert not field.definitions(service, "someone-else", token, BOTH)
    assert not field.definitions(service, OWNER, "unknown", BOTH)
    grant_permissions(service.user_grants, OWNER, ["taihua.work_log.my.read"])
    assert names(BOTH) == {MY, "taihua_session_login", "taihua_session_status"}
    with patch.object(service, "invoke") as invoke, patch.object(service, "session_status") as status:
        for key in (TEAM, PROJECT, ALARM, "smartlight_session_login", "smartlight_session_status"):
            with pytest.raises(PermissionError):
                call(key)
        invoke.assert_not_called()
        status.assert_not_called()


def test_reject_bad_arguments_before_any_read(binding):
    service, _, _, _, call = binding
    with patch.object(service, "invoke") as invoke:
        for key, args in (
            (ALARM, {"_include_report_rows": True}), (ALARM, {"last_days": True}), (ALARM, {"top_n": 21}),
            (ALARM, {"time_field": "unsupported"}), (ALARM, {"last_days": 3, "start_date": "2026-11-01"}),
            (ALARM, {"start_date": "2026-02-29"}), ("smartlight_rtu_survey_records", {}),
            ("smartlight_lamp_survey_records", {"start_time": "2026-11-02 00:00"}),
            ("smartlight_inspection_task_list", {"state": False}), ("smartlight_asset_detail", {"asset_type": "rtu"}),
            ("smartlight_energy_record_list", {"start_date": "2026-01-01", "end_date": "2026-04-04"}),
            ("smartlight_alarm_remark_get", {"alarm_id": " "}), ("smartlight_alarm_list", {"page": 10001}),
            (TEAM, {"member_id": 0}), (TEAM, {"size": 101}), (TEAM, {"log_date": "2026-11-02", "end_date": "2026-11-30"}),
            (TEAM, {"start_date": "2026-11-02"}), (PROJECT, {"limit": 51}), (MY, {"offset": -1}),
            (MY, {"limit": 501}), (MY, {"user_subject": OWNER}), ("taihua_session_login", {"system_id": "oa"}),
        ):
            with pytest.raises(ValueError):
                call(key, **args)
        for key in ("smartlight_report_export", "smartlight_alarm_remark_update", "taihua_work_log_create_prepare"):
            with pytest.raises(PermissionError):
                call(key)
        invoke.assert_not_called()


def test_b07_alarm_analysis_bound_sample_and_visible_object(binding):
    _, _, state, adapters, call = binding
    lighting = adapters["smartlight"]
    alarms = [dict(hitchAlarmId=i, occurDate="2026-12-25", workAreaName="南区", rtuCode="RTU",
                   hitchIntro="线路异常\nCookie: PRIVATE", private="PRIVATE") for i in range(10, 36)]
    with patch.object(lighting, "_principal_context", return_value={"userId": "PRIVATE"}), patch.object(
            lighting, "_alarm_analysis_page", return_value={"RtuHisHitchAlarm": alarms}) as page:
        result = call(ALARM, last_days=3, time_field="occurred")["result"]
    assert page.call_args.kwargs["time_field"] == "occurred"
    assert result["dateRange"]["lastDays"] == 3 and result["timeSemantics"]["filterField"] == "occurredAt"
    assert result["analyzedCount"] == 26 and len(result["recentRecords"]) == 20
    assert result["recentRecords"][0]["workArea"] == "南区"
    assert result["workAreaCoverage"]["complete"] is False
    assert "PRIVATE" not in json.dumps(result)
    assert "private" not in state["view"]
    with patch.object(lighting, "read_alarm_remark", return_value=dict(
            alarmId="10", remark="已巡查 https://invalid.test/t/PRIVATE", hasRemark=True)) as read:
        assert call("smartlight_alarm_remark_get", alarm_id="10")["result"]["remark"] == "已巡查 [链接已隐藏]"
        with pytest.raises(PermissionError):
            call("smartlight_alarm_remark_get", alarm_id="34")
        with pytest.raises(PermissionError):
            call("smartlight_inspection_task_detail", task_id="10")
        read.assert_called_once()


def test_b07_tied_alarms_beyond_first_page_can_supply_remark_ids(binding):
    _, _, state, adapters, call = binding
    state["view"]["prompt"] = "查最新一条告警，如有并列，请读取第二条的备注"
    lighting = adapters["smartlight"]
    alarms = [dict(hitchAlarmId=i, occurDate="2026-11-30 11:00:00", hitchIntro="另查 888") for i in (101, 102)]
    alarms.append(dict(hitchAlarmId=103, occurDate="2026-11-29 11:00:00"))

    def page(*args, size, **kwargs):
        return dict(RtuHisHitchAlarm=dict(list=alarms[:size], total=len(alarms)))

    with patch.object(lighting, "_principal_context", return_value={}), \
            patch.object(lighting, "_alarm_list_page", side_effect=page), \
            patch.object(lighting, "get_alarm_remark", return_value={"remark": "已复核"}) as read:
        result = call("smartlight_alarm_list", sort_by="occurred_at", page=1, size=1)["result"]
        first, second = result["latestGroup"]["candidates"]
        assert [row["id"] for row in result["items"]] == [first["id"]]
        target = str(second["id"])
        assert call("smartlight_alarm_remark_get", alarm_id=target)["result"]["remark"] == "已复核"
        for hidden in ("103", "888"):
            with pytest.raises(PermissionError):
                call("smartlight_alarm_remark_get", alarm_id=hidden)
        assert read.call_count == 1 and read.call_args.args[-1] == target


def test_b07_malformed_tie_group_does_not_bind_any_alarm(binding):
    service, _, state, _, call = binding
    facts = dict(items=[dict(id=101)], latestGroup=dict(candidates={"id": 102}))
    with patch.object(service, "invoke", return_value=dict(status="succeeded", result=facts)) as invoke:
        with pytest.raises(PermissionError):
            call("smartlight_alarm_list")
        for number in ("101", "102"):
            with pytest.raises(PermissionError):
                call("smartlight_alarm_remark_get", alarm_id=number)
        assert invoke.call_count == 1


def test_b09_taihua_same_name_department_path_survives_paging(binding):
    _, _, _, adapters, call = binding
    options = [dict(value=i, label=label, children=[dict(value=child, label="巡检组")])
               for i, label, child in [(1, "北区", 23), (2, "南区", 24)]]
    data = dict(content=[dict(id=4, deptName="巡检组", deptId=23, username="PRIVATE")], totalElements=2)
    with patch.object(adapters["taihua"], "_authorized_json", side_effect=[options, data, options, data]) as http:
        for page in (1, 2):
            result = call(TEAM, dept_id=23, page=page, size=1)["result"]
            assert result["filters"]["department"] == {"id": "23", "name": "巡检组", "path": "北区 / 巡检组"}
            assert parse_qs(urlsplit(http.call_args.args[2]).query)["deptId"] == ["23"]
            assert result["page"] == page and "PRIVATE" not in json.dumps(result)


def test_b09_taihua_team_member_verified_by_business_account(binding):
    _, _, _, adapters, call = binding
    member = dict(userId=17, fullname="王甲", username="PRIVATE", deptId=9, deptName="一部")
    log = dict(member, id=5, logDate="2026-11-08", hours=3.5, projectName="南区",
               content="现场巡检\n密码: PRIVATE", attachments=[dict(id="835", name="报告", url="PRIVATE")])
    with patch.object(adapters["taihua"], "_authorized_json", side_effect=[
        [member], {"content": [log], "totalElements": 7},
        [member], {"content": [dict(log, userId=18)], "totalElements": 1},
    ]) as http:
        params = dict(start_date="2026-11-01", end_date="2026-11-30", member="王甲", page=2, size=1)
        result = call(TEAM, **params)["result"]
        assert http.call_args_list[0].args[2] == "/api/work-logs/team/member-options"
        route = urlsplit(http.call_args.args[2])
        assert route.path == "/api/work-logs/team"
        query = parse_qs(route.query)
        assert query["userId"] == ["17"] and query["deptId"] == ["9"] and query["viewMode"] == ["logDate"]
        assert result["filters"]["member"]["name"] == "王甲"
        assert result["filters"]["member"]["id"] == result["items"][0]["userId"] == "17"
        assert result["items"][0]["attachments"] == [dict(id="835", name="报告")]
        assert result["page"] == 2 and result["total"] == 7 and result["items"][0]["hours"] == 3.5
        assert "PRIVATE" not in json.dumps(result)
        assert call(TEAM, **params) == {"status": "unavailable"}


def test_b10_taihua_project_and_personal_log_pagination(binding):
    _, _, _, adapters, call = binding
    with patch.object(adapters["taihua"], "_authorized_json", side_effect=[
        [dict(id=1, name="南区照明", code="N", private="PRIVATE")],
        [dict(id=i, logDate="2026-11-08", content="记录", hours=2) for i in range(1, 4)],
    ]) as http:
        projects = call(PROJECT, keyword="南区")["result"]
        route = urlsplit(http.call_args.args[2])
        assert route.path == "/api/projects" and parse_qs(route.query)["keyword"] == ["南区"]
        assert projects["items"][0]["name"] == "南区照明" and "PRIVATE" not in json.dumps(projects)
        logs = call(MY, start_date="2026-11-08", limit=1, offset=1)["result"]
        assert http.call_args.args[2].startswith("/api/work-logs/range?")
        assert logs["nextOffset"] == 2 and logs["hasMore"] and not logs["coverage"]["complete"]
        assert logs["items"][0]["id"] == "2"


def test_every_lighting_contract_through_central_and_legacy_normalization(binding):
    service, _, state, adapters, call = binding
    lighting = adapters["smartlight"]
    state["view"]["prompt"] = "查询 RTU 编号 RTU-1、任务 T-2、告警 A-3"
    params = {
        "smartlight_asset_search": {"asset_type": "rtu"},
        "smartlight_asset_detail": {"asset_type": "rtu", "asset_id": "RTU-1"},
        "smartlight_rtu_survey_records": {"rtu_id": "RTU-1"},
        "smartlight_inspection_task_detail": {"task_id": "T-2"},
        "smartlight_alarm_remark_get": {"alarm_id": "A-3"},
    }
    with patch.object(lighting, "_principal_context", return_value={"userId": "PRIVATE", "organroleId": "PRIVATE"}), \
            patch.object(lighting, "_authorized_post_response", return_value={"status": 200, "json": {}}), \
            patch.object(lighting, "_authorized_post_json", return_value={"list": [], "total": 0}), \
            patch.object(service, "invoke", wraps=service.invoke) as invoke:
        keys = sorted(k for k in field.KEYS if k.startswith("smartlight_") and "_session_" not in k)
        assert len(keys) == 25
        for key in keys:
            output = call(key, **params.get(key, {}))
            assert output["status"] == "succeeded", key
            assert "PRIVATE" not in json.dumps(output)
        mapping = dict(zip(keys, [x.kwargs["capability_name"] for x in invoke.call_args_list], strict=True))
        assert mapping["smartlight_leakage_summary"] == "smartlight.lamp.alarm.list"
        assert mapping["smartlight_leakage_analysis"] == "smartlight.lamp.alarm.analysis"
        assert mapping["smartlight_rtu_leakage_analysis"] == "smartlight.rtu.leakage_alarm.analysis"
        assert mapping["smartlight_off_hours_current_list"] == "smartlight.rtu.off_hours_current.list"
        assert all(service.registry.get(name).effect == "read" for name in mapping.values())
        assert all(c.kwargs["user_subject"] == OWNER and c.kwargs["host_run_id"] == "isolated-run"
                   and c.kwargs["origin_endpoint_id"] for c in invoke.call_args_list)


def test_projected_assets_bound_to_type_and_matching_detail(binding):
    service, _, state, _, call = binding
    rtu = dict(id=78, name="RTU", assetType="rtu", longitude="PRIVATE", principal="PRIVATE")
    with patch.object(service, "invoke", side_effect=[
        dict(status="succeeded", result=dict(assetType="rtu", items=[rtu])),
        dict(status="succeeded", result=dict(assetType="rtu", assetId="78", found=True, detail=rtu)),
        dict(status="succeeded", result=dict(assetType="rtu", assetId="78", found=True, detail=dict(rtu, id=79))),
    ]) as invoke:
        call("smartlight_asset_search", asset_type="rtu")
        with pytest.raises(PermissionError):
            call("smartlight_asset_detail", asset_type="cabinet", asset_id="78")
        assert "PRIVATE" not in json.dumps(call("smartlight_asset_detail", asset_type="rtu", asset_id="78"))
        with pytest.raises(PermissionError):
            call("smartlight_asset_detail", asset_type="rtu", asset_id="78")
        state["private"] = {}
        with pytest.raises(PermissionError):
            call("smartlight_asset_detail", asset_type="rtu", asset_id="78")
        assert invoke.call_count == 3


def test_rtu_status_to_survey_keeps_numbered_current_readings(binding):
    _, _, state, adapters, call = binding
    state["view"]["prompt"] = "查照明终端状态和对应的回路电流"
    status = dict(rtuId="rtu-1", coplogPhase={"relayLeakCurrents": {"1": 0.02, "private": 3}})
    survey = dict(
        rtuId="rtu-1", jsonRelayIsp={"2": 0, "4": 1.2}, relayLeakCurrents=[0.02, 0.01],
        jsonRoadIsp={"1": "1.1/3", "2": None, "10": "0.00", "private": "PRIVATE",
                     "3": {"note": "PRIVATE"}, "4": ["PRIVATE"], "5": "PRIVATE", "6": True},
        rtuScaleU1=220.1, roadInA="1,4",
    )
    lighting = adapters["smartlight"]
    with patch.object(lighting, "_principal_context", return_value={"organroleId": "PRIVATE"}), patch.object(
            lighting, "_authorized_post_json", side_effect=[[status], [survey]]) as read:
        device, = call("smartlight_rtu_status_list")["result"]["items"]
        item, = call("smartlight_rtu_survey_records", rtu_id=device["id"])["result"]["items"]
        assert read.call_count == 2
    assert item["circuitCurrents"] == {"1": "1.1/3", "2": None, "10": "0.00"}
    assert item["relayCurrents"] == {"2": 0, "4": 1.2}
    assert item["leakCurrents"] == [0.02, 0.01]
    assert item["phaseVoltage"]["a"] == 220.1 and item["phaseCircuits"]["a"] == "1,4"
    assert device["telemetry"]["leakCurrents"] == {"1": 0.02}
    assert "PRIVATE" not in json.dumps([device, item])


@pytest.mark.parametrize("domain,key", [("smartlight", ALARM), ("taihua", PROJECT)])
def test_login_state_no_challenge_or_account_data_and_authority_recheck(binding, domain, key):
    service, token, _, _, call = binding
    route = {domain: True}
    sid = service.sessions.find(user_subject=OWNER, system_id=domain)["session_id"]
    before = field.pin(service, OWNER, token, route)
    service.sessions.touch_activity(sid)
    assert field.pin(service, OWNER, token, route) == before
    with patch.object(service, "start_login") as start, patch.object(
            service, "session_status", return_value=dict(status="active", principal="PRIVATE")) as status:
        assert call(domain + "_session_status") == {"status": "active"}
        status.assert_called_once_with(user_subject=OWNER, system_id=domain)
        assert call(domain + "_session_login")["status"] == "login_required"
        start.assert_not_called()

    def changed(**kwargs):
        service.sessions.mark_expired(sid, "synthetic")
        return dict(status="succeeded", result=dict(items=[]))

    with patch.object(service, "invoke", side_effect=changed), pytest.raises(PermissionError):
        call(key)
    assert field.pin(service, OWNER, token, route) != before
    assert call(key)["status"] == "login_required"
    assert call(domain + "_session_status")["status"] == "login_required"
    service.sessions.activate(sid, observed_principal_ref=OWNER)
    assert field.pin(service, OWNER, token, route) != before

    def revoked(**kwargs):
        grant_permissions(service.user_grants, OWNER, [])
        return dict(status="succeeded", result=dict(items=[]))

    with patch.object(service, "invoke", side_effect=revoked), pytest.raises(PermissionError):
        call(key)


def test_source_rejects_unrelated_numbers_and_conflicting_telemetry(binding):
    service, _, state, _, call = binding
    state["view"]["prompt"] = "看最近 3 天 RTU 编号 17 的电测，读告警编号 217 的备注"
    with patch.object(service, "invoke", return_value=dict(status="succeeded", result={
        "resolved": True, "rtuId": "17", "items": [{"rtuId": "18", "temperature": 16.3}],
    })) as invoke:
        for guessed in ("3", "17", "2"):
            with pytest.raises(PermissionError):
                call("smartlight_alarm_remark_get", alarm_id=guessed)
        invoke.assert_not_called()
        with pytest.raises(PermissionError):
            call("smartlight_rtu_survey_records", rtu_id="17")
        assert not state.get("private")


def test_single_day_mismatch_unknown_outcomes_and_unsafe_details_hidden(binding):
    service, _, _, adapters, call = binding
    with patch.object(adapters["taihua"], "_authorized_json", return_value=[
        {"id": 4, "logDate": "2026-11-11", "content": "PRIVATE"},
    ]), pytest.raises(PermissionError):
        call(MY, start_date="2026-11-08")
    with patch.object(service, "invoke", side_effect=[
        dict(status="failed", error=dict(code="DOWNSTREAM_ERROR", message="PRIVATE")),
        dict(status="rejected", error=dict(code="AUTHORIZATION_CHANGED")),
        dict(status="unknown", result="PRIVATE"),
    ]) as invoke:
        assert call(TEAM) == {"status": "unavailable"}
        with pytest.raises(PermissionError):
            call(PROJECT)
        with pytest.raises(RuntimeError):
            call(ALARM)
        assert invoke.call_count == 3
