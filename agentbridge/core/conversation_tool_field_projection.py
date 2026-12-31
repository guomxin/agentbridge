"""Allowlisted facts from normalized Smartlight and Taihua adapter contracts."""

from math import isfinite
import re

from agentbridge.adapters.field_dates import business_day
from agentbridge.adapters.yuque_content import redact_sensitive_text
from .conversation_tool_yuque import _HEADER, _URL


def _fields(names="", **children):
    return {**dict.fromkeys(names.split()), **children}


_CURRENTS = object()
_NUMBER = r"[+-]?[0-9]+(?:\.[0-9]+)?"
_READING = re.compile(rf"{_NUMBER}(?:/{_NUMBER})?")


def _select(value, schema):
    if value is None:
        return None
    if schema is _CURRENTS:
        # RTU readings can be arrays or channel maps such as {"1": "1.1/3"}.
        # Only the current fields accept dynamic keys, never raw nested records.
        if isinstance(value, dict):
            return {key: _select(reading, None) for key, reading in value.items()
                    if isinstance(key, str) and key.isascii() and key.isdecimal()
                    and (reading is None or type(reading) in (int, float)
                         or isinstance(reading, str) and _READING.fullmatch(reading))}
        schema = None
    if isinstance(value, list):
        return [_select(item, schema) for item in value if schema or not isinstance(item, (list, dict))]
    if isinstance(value, dict):
        if not schema:
            return None
        return {field: _select(value[field], child) for field, child in schema.items() if field in value}
    if schema:
        raise PermissionError
    if type(value) in (int, bool) or (type(value) is float and isfinite(value)):
        return value
    if isinstance(value, str):
        text, _ = redact_sensitive_text(value)
        return _HEADER.sub("[已隐藏]", _URL.sub("[链接已隐藏]", text))
    raise PermissionError


# Deliberately exclude principal context, routes, report rows, download links,
# raw alarm payloads, account names and precise GPS coordinates.
_META = (
    "page size count total downstreamTotal returnedCount retrievedCount analyzedCount truncated analysisLimit "
    "scope observedAt timezone warnings sourceKind alarmSource sortBy keyword assetType"
)
_FILTERS = _fields(
    "keyword state alarmOnly workArea group model controllerState lampState street cabinet alarmType alarmState "
    "road deviceId startDate endDate rangeSource lastDays granularity lampPostId startTime endTime planId "
    "groupFilterAppliedLocally overhaulUser deviceType deviceTypeFilterAppliedLocally timeField taskName planName "
    "detailDate clockinUser hasIssues"
)
_SNAPSHOT = _fields("todayAlarm yesterdayAlarm untreated")
_TOP = _fields("value count date deviceId deviceName deviceCode dataPointCount unit")
_BASE = _fields(
    _META, filters=_FILTERS, snapshot=_SNAPSHOT,
    dateRange=_fields("source lastDays startDate endDate startTime endTime maximumDays inclusive timezone"),
    dailyTrend=_TOP, topAlarmTypes=_TOP, topDevices=_TOP, stateCounts=_TOP,
    timeSemantics=_fields("filterField defaultRecentField selectedField occurredAt lastActivityAt"),
)
_ALARM = _fields(
    "id occurredAt lastActivityAt device deviceCode type level state stateCode stateLabel message alarmWeight "
    "workAreaId workArea workAreaSubmitted workAreaSubmitState workAreaSubmitStateLabel group"
)
_LAMP_ALARM = _fields(
    "id occurredAt lastActivityAt lampPostId lampPost lampId lamp roadId road side cabinetCode cabinet workArea "
    "alarmTypeId alarmType stateCode stateLabel leakageVoltage leakageCurrent remark"
)
_LEAK = _fields(
    "id rtuId rtuCode rtuName cabinet branchId branch leakageCurrent leakageUnit threshold occurredAt "
    "lastActivityAt clearedAt stateCode stateLabel alarmType message remark workArea workAreaSubmitted workAreaSubmitState"
)
_ASSET = _fields(
    "assetType id name code state alarmState road side workArea cabinet group model type capacity electricalType "
    "transformerType organization createdAt remark installDate outDate warrantyUntil onlineAt manufacturer height "
    "material rtu rtuCode transformer lampCount"
)
_PHASE = _fields("a b c")
_RTU = _fields(
    "id code name modelId model cabinetId cabinet workAreaId workArea groupId group road side state stateCode "
    "stateScope lastOnlineAt lastSurveyAt hasAlarm isOpen isEnabled isSucceeded workModes relayNumbers",
    telemetry=_fields("temperature humidity", leakCurrents=_CURRENTS, phaseVoltage=_PHASE, phaseCurrent=_PHASE),
)
_TASK = _fields(
    "id taskName planName state stateCode stateLabel assignee inspectionGroup startTime endTime progress "
    "yesterdayProgress confirmedDeviceCount lampPostCount rtuCount progressScope cycle batch createdAt",
    deviceCounts=_fields("confirmed lampPosts rtus"),
)
_LOG = _fields(
    "id logDate typeCode hours content projectId projectName projectCode fullname department createdAt "
    "updatedAt commentCount userId", attachments=_fields("id name"),
)
_SHAPES = {
    "smartlight.system.overview": _fields(
        "cabinetTotal lampPostTotal", lampPostCounts=_fields("searchable mapDetail"),
        countSemantics=_fields("lampPostTotal lampPostCounts.mapDetail"), sampleCabinets=_ASSET,
    ),
    "smartlight.runtime.overview": _fields(
        "scope observedAt timezone",
        rtu=_fields("total online offline powerOff disabled onlineWithElectricity onlineWithoutElectricity notCalculated scope"),
        singleLamp=_fields("controllerTotal controllerOnline controllerOffline lampTotal lampOn lampOff lampPostTotal "
                           "singleLampPosts doubleLampPosts tripleLampPosts otherLampPosts alarmLampPosts scope"),
        semantics=_fields("countsAreDownstreamSnapshots derivedCountsAdded assetInventoryComparable"),
    ),
    "smartlight.alarm.analysis": dict(_BASE, recentRecords=_ALARM),
    "smartlight.alarm.list": dict(
        _BASE, items=_ALARM, summary=_SNAPSHOT, summaryScope=_fields("type pageFiltered checkedAt"),
        sort=_fields("field direction scope verified tieBreakers"),
        latestGroup=_fields("timestamp sortField observedCount exactCount complete", candidates=_ALARM),
    ),
    "smartlight.alarm.remark.get": _fields("alarmId remark hasRemark createTime checkedAt"),
    "smartlight.asset.search": dict(_BASE, items=_ASSET),
    "smartlight.asset.detail": _fields(
        "assetType assetId found relayTotal", detail=_ASSET,
        relays=_fields("id number name enabled workMode externalPower remark roadSwitchCount circuitCount",
                       roadSwitches=_fields("id number model", circuits=_fields("id number name phase lampPostCount lampCount"))),
    ),
    "smartlight.lamppost.list": dict(_BASE, items=_ASSET),
    "smartlight.lamp.alarm.analysis": dict(_BASE, recentAlarms=_LAMP_ALARM, topLampPosts=_TOP, topRoads=_TOP),
    "smartlight.lamp.alarm.list": dict(_BASE, items=_LAMP_ALARM),
    "smartlight.lamp.status.list": dict(
        _BASE, items=_fields(
            "id code type road side workArea cabinetCode cabinet rtuCode rtuName controllerOnline "
            "controllerState lastActivityAt lampState hasAlarm lampCount",
            lamps=_fields("id controllerId number code effect controllerOnline switchOn lastActivityAt voltage current "
                          "powerFactor activePower dimming energy leakageVoltage leakageCurrent hasAlarm"),
        ),
    ),
    "smartlight.lamp.survey.records": dict(
        _BASE, items=_fields("id lampPostId lampPostCode lampPostName lampId lampName controllerId road cabinet rtu "
                             "deviceTime receivedAt controllerOnline switchOn voltage current activePower powerFactor "
                             "energy dimming alarmContent hasAlarm"),
    ),
    "smartlight.rtu.leakage_alarm.analysis": dict(
        _BASE, topRtus=_TOP, topCabinets=_TOP, topBranches=_TOP, recentEvents=_LEAK, currentUnclearedCount=None,
    ),
    "smartlight.rtu.leakage_alarm.list": dict(_BASE, items=_LEAK),
    "smartlight.rtu.status.list": dict(_BASE, items=_RTU),
    "smartlight.rtu.survey.records": dict(
        _BASE, **_fields(
            "resolved resolution rtuId rtuKeyword candidateTotal message",
            candidates=_RTU, resolvedRtu=_RTU,
            items=_fields("id rtuId rtuCode rtuName receivedAt rtuTime temperature humidity "
                          "relayLeakIds openRelays closedRelays state stateCode alarmContent",
                          relayCurrents=_CURRENTS, circuitCurrents=_CURRENTS, leakCurrents=_CURRENTS,
                          phaseVoltage=_PHASE, phaseCurrent=_PHASE, phaseCurrentRatio=_PHASE,
                          powerFactor=_PHASE, phaseCircuits=_PHASE),
        ),
    ),
    "smartlight.rtu.off_hours_current.list": dict(
        _BASE, currentPolicyWindow=_fields("openLightTime closeLightTime semantics"),
        items=_fields("id rtuId rtuCode rtuName cabinet branchId branch observedAt current averageCurrent "
                      "maximumCurrent unit downstreamRating"),
    ),
    "smartlight.energy.analysis": dict(_BASE, **_fields("valueSemantics unit totalValue")),
    "smartlight.energy_record.list": dict(
        _BASE, items=_fields(
            "deviceId deviceCode deviceName productModel reportDate unit rtuEmpty",
            periodValues=_fields("date value"),
            downstreamSummary=_fields("total average samePeriodAverage realElectricity theoreticalElectricity "
                                      "savedElectricity savingRate"),
        ),
    ),
    "smartlight.inspection_log.list": dict(
        _BASE, items=_fields("groupId groupName shouldChecked actuallyChecked normal abnormal isTotalRow",
                             levelCounts=_fields("statistical level1 level2 level3")),
    ),
    "smartlight.inspection_task.list": dict(_BASE, items=_TASK, fieldSemantics=_fields("progress deviceCounts")),
    "smartlight.inspection_task.detail": dict(
        _BASE, **_fields(
            "taskId found dailyTotal dailyCount dailyTruncated detailDateFound clockinPage clockinSize clockinTotal clockinCount",
            task=_TASK, days=_fields("groupId date plannedDeviceCount completedDeviceCount completionRate"),
            clockins=_fields("id recordedAt recorder deviceId deviceCode deviceName deviceType hasIssues issueDescription"),
            fieldSemantics=_fields("plannedDeviceCount completedDeviceCount completionRate missingDevices"),
        ),
    ),
    "smartlight.maintenance_record.list": dict(
        _BASE, items=_fields("recordId deviceId deviceCode deviceType deviceTypeCode overhauledAt overhaulUserName "
                            "road stableDetailAvailable"),
    ),
    "taihua.project.search": _fields("count keyword", items=_fields("id name code status")),
    "taihua.work_log.my.list": _fields(
        "count total returnedCount offset nextOffset hasMore truncated startDate endDate",
        coverage=_fields("complete basis snapshot note"), items=_LOG,
    ),
    "taihua.work_log.team.list": _fields(
        "count total page size viewMode hasMore truncated returnedCount", items=_LOG,
        coverage=_fields("complete basis snapshot note"),
        filters=_fields("keyword logDate startDate endDate", member=_fields("id name department"),
                        department=_fields("id name path"), watchGroup=_fields("id name")),
    ),
}


def _date_coverage(capability, result):
    semantics = result.get("timeSemantics") or {}
    dates = result.get("dateRange") or result.get("filters") or result
    start = dates.get("logDate") or dates.get("startDate")
    end = dates.get("logDate") or dates.get("endDate")
    if capability in ("taihua.work_log.my.list", "taihua.work_log.team.list") and start and end:
        field = "logDate"
    else:
        field = semantics.get("filterField") or semantics.get("selectedField")
        if field not in ("occurredAt", "lastActivityAt", "overhauledAt"):
            return
    # Trends cover all analyzed records. The recent examples are only a sample.
    if "dailyTrend" in result:
        scanned = result["analyzedCount"]
        days = ((business_day(row["date"]), row["count"]) for row in result["dailyTrend"])
        scope = "analyzed_records"
        partial = result.get("retrievedCount") != result.get("downstreamTotal")
    elif "items" in result:
        rows = result["items"]
        scanned = len(rows)
        days = ((business_day(row.get(field)), 1) for row in rows)
        scope = "returned_page"
        partial = (result.get("total", result.get("downstreamTotal")) != scanned
                   or result.get("page", 1) != 1 or result.get("offset", 0) != 0)
    else:
        return
    parsed = matched = 0
    for day, count in days:
        if day is not None:
            parsed += count
            if (not start or day >= start) and (not end or day <= end):
                matched += count
    coverage = result.setdefault("coverage", {})
    if matched != scanned or (result.get("sort") or {}).get("verified") is False:
        status = "date_incomplete"
    elif partial or result.get("truncated") or result.get("hasMore") or coverage.get("complete") is False:
        status = "partial"
    else:
        status = "complete" if scanned else "empty"
    coverage.update(status=status, complete=status in ("complete", "empty"), dateBasis=field,
                    dateScope=scope, scannedCount=scanned, parseableCount=parsed, matchedCount=matched)


def project(capability, raw):
    shape = _SHAPES[capability]
    unresolved = (capability == "smartlight.rtu.survey.records" and isinstance(raw, dict)
                  and raw.get("resolved") is False)
    if not isinstance(raw, dict) or (
        "items" in shape and not unresolved and not isinstance(raw.get("items"), list)
    ):
        raise PermissionError
    result = _select(raw, shape)
    if not result:
        raise PermissionError
    _date_coverage(capability, result)
    if capability == "smartlight.system.overview":
        counts = raw.get("cabinetStates") or {}
        result["cabinetStates"] = {
            _select(key, None): count for key, count in counts.items() if isinstance(key, str) and type(count) is int
        }
    if capability == "smartlight.alarm.analysis":
        records = result.get("recentRecords") or []
        complete = (result.get("truncated") is False and result.get("coverage", {}).get("complete", True)
                    and len(records) == result.get("analyzedCount")
                    and all(isinstance(record.get("workArea"), str) and record["workArea"].strip()
                            for record in records))
        result["workAreaCoverage"] = {
            "complete": complete, "sampleCount": len(records),
            "note": "已分析记录均有工区。" if complete else "记录未覆盖全量或工区缺失，不能据此给出完整工区统计。",
        }
    return result
