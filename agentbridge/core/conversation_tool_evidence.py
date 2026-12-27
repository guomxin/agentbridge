"""Producer-owned field meanings. No interpretation of the prompt or of row values."""

_ALARM = dict(id="告警记录编号", occurredAt="首次发生时间", lastActivityAt="最近活动时间",
              state="记录状态，无状态变更时间", stateLabel="记录状态，无状态变更时间")
_RTU_ALARM = dict(_ALARM, deviceCode="设备编码", device="设备名称")
_LAMP = dict(_ALARM, lampPostId="灯杆编号", lampId="单灯编号")
_LEAK = dict(_ALARM, rtuId="RTU 编号", rtuCode="RTU 编码", clearedAt="解除时间",
             stateLabel="记录状态")
_LOG = dict(id="日志编号", logDate="日志归属日", createdAt="日志创建时间", updatedAt="日志更新时间",
            content="日志正文，所述事件日期以正文为准", projectId="项目编号", projectCode="项目编码")
_DEVICE = dict(id="设备编号", code="设备编码", lastOnlineAt="最近在线时间", lastSurveyAt="最近巡测时间")
_ROLES = {
    "smartlight.alarm.list": ("items", _RTU_ALARM),
    "smartlight.alarm.analysis": ("recentRecords", _RTU_ALARM),
    "smartlight.lamp.alarm.list": ("items", _LAMP),
    "smartlight.lamp.alarm.analysis": ("recentAlarms", _LAMP),
    "smartlight.rtu.leakage_alarm.list": ("items", _LEAK),
    "smartlight.rtu.leakage_alarm.analysis": ("recentEvents", _LEAK),
    "smartlight.rtu.status.list": ("items", _DEVICE),
    "smartlight.maintenance_record.list": (
        "items", dict(recordId="维修记录编号", deviceId="设备编号", deviceCode="设备编码", overhauledAt="检修时间")),
    "taihua.project.search": ("items", dict(id="项目编号", code="项目编码")),
    "taihua.work_log.my.list": ("items", _LOG),
    "taihua.work_log.team.list": ("items", _LOG),
}


def field_roles(producer, result):
    """Describe the projected schema once, outside the rows used for analysis and linking."""
    if producer not in _ROLES:
        return {}
    key, roles = _ROLES[producer]
    present = {field for row in result.get(key) or [] if isinstance(row, dict)
               for field, value in row.items() if value is not None and value != ""}
    return {f"{key}.{field}": role for field, role in roles.items() if field in present}
