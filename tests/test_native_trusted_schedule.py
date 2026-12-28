"""Prepare cards from accepted calendar wording, never from model-supplied fields."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from agentbridge.adapters import seeyon_meeting_room_application as room
from agentbridge.core import conversation_tool_prepare as forms, conversation_tool_trusted as trusted
from agentbridge.core.store_transactions import store_transaction
from tests.test_native_trusted_routes import current, finish, lab, propose, shared_oa, start


BOOK = "帮我预订今天 17:00-18:00 的三号会议室"
ROOM_TOOL = forms.KEYS[forms.ROOM]


@pytest.mark.parametrize("busy", [True, False])
def test_book_numbered_room_rechecks_availability_without_creating_a_meeting(lab, start, busy, monkeypatch):
    lab.oa.data["rooms"][0]["roomName"] = "3号会议室"
    lab.oa.data["bookings"] = ([dict(roomId="room-a", appBeginDate=0, appEndDate=4102444800000)]
                               if busy else [])
    lab.oa.persist()
    checked = []
    available = room.room_is_available

    def record(snapshot, application):
        result = available(snapshot, application)
        checked.append((application["roomId"], result))
        return result

    monkeypatch.setattr(room, "room_is_available", record)
    op, data = propose(start, BOOK, ROOM_TOOL)
    call, = data["calls"]
    for injected in ({"room": "合成乙会议室"}, {"start_time": "2026-10-21 14:00"}, {"meeting_creation_intent": True}):
        altered = dict(call, args={**call["args"], **injected})
        assert not op("toolStep", **dict(data, calls=[altered]))["allowed"]
    message, tid = finish(lab, op, data)
    assert "尚未提交" in message and "三号会议室" in message
    assert checked == [("room-a", not busy)]
    _, status, sid = current(lab.service, tid)
    assert status["canCancel"]
    card = lab.service.field_submissions.get(sid)
    assert card["state"] == "pending"
    fields = {item["name"]: item for item in card["form_schema"]["fields"]}
    # The enhanced draft deliberately requires a fresh choice even for a free room.
    assert not fields["room"].get("value")
    assert not fields["purpose"]["value"]
    with lab.service.tasks._connect() as db:
        created, = db.execute("SELECT created FROM conversation_turns WHERE id=?", (data["turnId"],)).fetchone()
        assert [r[0] for r in db.execute("SELECT capability_name FROM operations")] == [forms.ROOM]
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
    day = datetime.fromtimestamp(created, ZoneInfo("Asia/Shanghai")).date().isoformat()
    assert fields["start_time"]["value"] == day + " 17:00"
    assert fields["end_time"]["value"] == day + " 18:00"
    # A distinct draft gets its own task and live room check.
    repeat = f"预约3号会议室，{day} 17:00 至 18:00"
    response, other = finish(lab, *propose(start, repeat, ROOM_TOOL))
    assert other and other != tid and "尚未提交" in response
    assert checked == [("room-a", not busy)] * 2


@pytest.mark.parametrize("text", ["请帮我预订一间会议室", "请预订明天下午的三号会议室"])
def test_room_without_a_slot_asks_only_for_times(lab, start, text):
    response, tid = finish(lab, *propose(start, text, ROOM_TOOL))
    assert not tid and "起止时间" in response and "未建卡" in response
    assert ("三号会议室" in response) == ("三号会议室" in text)
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM operations").fetchone()


def test_changed_calendar_day_invalidates_the_bound_proposal(lab, start):
    op, data = propose(start, BOOK, ROOM_TOOL)
    with store_transaction(lab.service.tasks) as db:
        db.execute("UPDATE conversation_turns SET created=created-86400 WHERE id=?", (data["turnId"],))
    assert not op("toolStep", **data).get("allowed")
    with lab.service.tasks._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_business_tasks").fetchone()


def test_yesterday_uses_the_same_independent_log_guard_as_a_date(lab, start):
    start.route(oa=False)
    key = forms.KEYS[forms.LOG]
    op, data = propose(start, "帮我新建泰华昨天的工作日志", key)
    message, tid = finish(lab, op, data)
    assert tid and "尚未提交" in message
    with lab.service.tasks._connect() as db:
        created, = db.execute("SELECT created FROM conversation_turns WHERE id=?", (data["turnId"],)).fetchone()
    day = datetime.fromtimestamp(created, ZoneInfo("Asia/Shanghai")).date() - timedelta(days=1)
    again, duplicate = finish(lab, *propose(start, f"新建泰华 {day} 工作日志", key))
    assert not duplicate and "未重复发起" in again


@pytest.mark.parametrize(("text", "name", "times"), [
    ("帮我订明天下午两点到三点的会议室", forms.ROOM, ("2027-01-02 14:00", "2027-01-02 15:00")),
    ("预约三号会议室，今天上午9点半至11点", forms.ROOM, ("2027-01-01 09:30", "2027-01-01 11:00")),
    ("新建 OA 会议，后天 9:00 至 10:00", forms.MEETING, ("2027-01-03 09:00", "2027-01-03 10:00")),
    ("准备 OA 会议室申请，2026-12-31 23:30至2027-01-01 00:30", forms.ROOM,
     ("2026-12-31 23:30", "2027-01-01 00:30")),
    ("帮我新建泰华昨天的工作日志", forms.LOG, ("2026-12-31",)),
])
def test_schedule_uses_original_shanghai_day(text, name, times):
    created = datetime(2026, 12, 31, 16, 1, tzinfo=timezone.utc).timestamp()
    parsed = forms.parse(text, created=created)
    assert parsed.capability == name and parsed.schedule == times


@pytest.mark.parametrize("text", [
    "不要预订今天17:00-18:00的三号会议室", BOOK + "并直接提交", BOOK + "并发送会议通知",
    "今天17:00-18:00的三号会议室空闲吗", "预约1 2号会议室，今天17:00至18:00",
    "预约一 二号会议室，今天17:00至18:00", "预约三五号会议室，今天17:00至18:00",
    "预约三号会议室，今天18:00至17:00", "订明天两点到三点的会议室",
    "预约三号会议室，2026-10-21 17:00至2026-10-28 17:01",
    "预约三号会议室，明天 10:00至11:00 或 15:00至16:00",
    "帮我预订今天17:00-18:00的三号会议室和二号会议室",
])
def test_no_proposal_for_ambiguous_or_negative_calendar_requests(start, text):
    _, reply = start(text)
    assert not ({item["name"] for item in reply.get("toolSession", {}).get("tools", [])} & trusted.REVIEWED.keys())
