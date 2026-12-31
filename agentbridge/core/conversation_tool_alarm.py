"""Resolve an RTU alarm from the exact version and order delivered to this user."""
import json

LIST = "smartlight_alarm_list"
REMARK = "smartlight.alarm.remark.update.prepare"
DISPOSE = "smartlight.alarm.dispose.prepare"
REPORT = "smartlight.alarm.work_area.submit.prepare"
RETRACT = "smartlight.alarm.work_area.revoke.prepare"
CAPABILITIES = (REMARK, DISPOSE, REPORT, RETRACT)


def fields(capability, ref):
    target = dict(alarm_id=200, resultRef=ref, displayPosition=dict(type="integer", minimum=1, maximum=100))
    if capability == REMARK:
        target["remark"] = dict(type="string", maxLength=500,
                                description="明确清空传空字符串，改值传新备注，省略保留原值供本人编辑。")
    return target


def target(state, values):
    """The model selects a displayed position. Never interpret a raw source index as that position."""
    if "alarm_id" in values:
        alarm = values.pop("alarm_id")
        if "resultRef" in values or "displayPosition" in values or any(c.isspace() for c in alarm):
            raise ValueError
        return alarm
    ref = values.pop("resultRef", None)
    position = values.pop("displayPosition", None)
    entry = state.get("resultIndex", {}).get(ref, {})
    version = state["private"].get("versions", {}).get(ref)
    positions = entry.get("displayedSourcePositions", ())
    if (entry.get("source") != LIST or LIST not in state["index"] or not entry.get("historical")
            or not version or entry.get("version") != version[1] or ref not in state["refs"]
            or type(position) is not int or not 1 <= position <= len(positions)
            or len(positions) != len(set(positions))):
        raise ValueError
    result = json.loads(state["refs"][ref])["result"]
    items = result.get("items", ())
    if (result.get("displayedSourcePositions") != positions
            or not all(type(i) is int and 1 <= i <= len(items) for i in positions)):
        raise ValueError
    alarm = items[positions[position - 1] - 1].get("id")
    if (type(alarm) not in (str, int) or not 1 <= len(str(alarm)) <= 200
            or any(c.isspace() for c in str(alarm))
            or sum(str(item.get("id")) == str(alarm) for item in items) != 1):
        raise ValueError
    return str(alarm)
