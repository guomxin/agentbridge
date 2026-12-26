"""Exercise the four OA meeting contracts without a browser or a network."""
from contextlib import contextmanager
from io import BytesIO
import json
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from agentbridge.adapters import seeyon_meeting as meeting
from agentbridge.adapters import seeyon_meeting_reply as reply
from agentbridge.adapters import seeyon_meeting_room_application as room
from agentbridge.adapters.seeyon_central import SeeyonCentralAdapter
from agentbridge.browser.central import CentralBrowserWorker
from tests import test_seeyon_meeting as meeting_fixture
from tests import test_seeyon_meeting_room_application as room_fixture
from tests.test_seeyon_meeting_reply import sample
from tests.test_seeyon_portal_http import portal_html, projection, script


@contextmanager
def native_session(tmp_path, respond):
    adapter = SeeyonCentralAdapter(base_url="http://oa.example.test/seeyon/")
    starter = Mock(side_effect=AssertionError("unexpected Playwright startup"))

    def open_request(request, *, timeout):
        assert urlsplit(request.full_url).hostname == "oa.example.test" and timeout > 0
        body = request.data.decode() if request.data else None
        result = respond(request.get_method(), request.full_url, body=body)
        response = BytesIO(result["text"].encode())
        response.status = result["status"]
        response.headers = {}
        response.geturl = lambda: request.full_url
        return response

    with patch("agentbridge.browser.http.OpenerDirector.open", side_effect=open_request), \
            CentralBrowserWorker(profile_path=tmp_path, allowed_origins={adapter.origin},
                                 request_only=True, playwright_starter=starter) as worker:
        worker.restore_session_state({"cookies": [
            {"name": "fixture", "value": "sample", "domain": "oa.example.test", "path": "/",
             "httpOnly": True, "secure": False, "sameSite": "Lax", "expires": -1},
        ], "http": {}})
        worker.expected_principal_ref = "Alice"
        worker.readback_identity_probe = Mock(return_value=None)
        with adapter.capability_scope(worker):
            yield adapter, worker
        starter.assert_not_called()


def test_create_saves_body_and_sends_once_then_checks_room_and_meeting(tmp_path):
    with native_session(tmp_path, meeting_fixture.FakeMeetingWorker().request) as (adapter, worker):
        plan = meeting.prepare_meeting_create(adapter, worker, meeting_fixture._inputs())["plan"]
    server = meeting_fixture.FakeMeetingWorker()
    with native_session(tmp_path, server.request) as (adapter, worker):
        result = meeting.create_meeting(
            adapter, worker, plan, enter_commit_boundary=lambda: server.events.append("authorized"),
        )
    assert server.events == ["authorized", "content-save", "meeting-send"]
    assert server.manager_methods == [
        "meetingInfo", "roomListInfo", "validateRoomApps", "send", "roomListInfo", "meetingView",
    ]
    assert result["verification"]["confirmed"] and result["verification"]["content_saved"]


def test_application_checks_live_baseline_before_one_write(tmp_path):
    server = room_fixture.FakeWorker()
    with native_session(tmp_path, server.request) as (adapter, worker):
        plan = room.prepare_meeting_room_application(adapter, worker, room_fixture._inputs())["plan"]
    server.manager_methods.clear()
    with native_session(tmp_path, server.request) as (adapter, worker):
        result = room.create_meeting_room_application(
            adapter, worker, plan, enter_commit_boundary=lambda: server.manager_methods.append("authorized"),
        )
    assert server.manager_methods == [
        "roomListInfo", "validateRoomApps", "getMyApps", "authorized", "applyRoom", "getMyApps",
    ]
    assert result["verification"]["confirmed"] and result["application"]["application_id"] == "created-app"


@pytest.mark.parametrize("fault,expected,reads", [
    ("none", "absent_from_my_applications", ["getMyApps"]),
    ("lost_ack", "absent_from_my_applications", ["getMyApps"]),
    ("listing_timeout", "absent_from_my_applications", ["getMyApps", "getMyApps"]),
    ("listing_timeout_with_snapshot", "absent_from_room_snapshot", ["getMyApps", "roomListInfo"]),
    ("snapshot_timeout", "absent_from_room_snapshot", ["getMyApps", "roomListInfo"] * 2),
])
def test_cancel_recovers_for_readback_only(tmp_path, fault, expected, reads):
    server = room_fixture.FakeWorker(
        initial_apps=[room_fixture._application("cancel-me")],
        cancel_response="transport-error" if fault == "lost_ack" else None,
        cancel_readback_failures=int(fault.startswith("listing_timeout")),
        expose_apps_in_room_snapshot="snapshot" in fault,
        stale_cancel_readback="snapshot" in fault,
        cancel_room_snapshot_failures=int(fault == "snapshot_timeout"),
    )

    def respond(*args, **kwargs):
        try:
            return server.request(*args, **kwargs)
        except RuntimeError as exc:
            raise TimeoutError("synthetic readback timeout") from exc

    with native_session(tmp_path, respond) as (adapter, worker):
        plan = room.prepare_meeting_room_application_cancel(
            adapter, worker, {"application_id": "cancel-me", "cancellation_reason": "合成测试"},
        )["plan"]
    server.manager_methods.clear()
    with native_session(tmp_path, respond) as (adapter, worker), patch.object(room.time, "sleep"):
        result = room.cancel_meeting_room_application(
            adapter, worker, plan, enter_commit_boundary=lambda: server.manager_methods.append("authorized"),
        )
        assert worker.readback_identity_probe.call_count == int(fault != "none")
    assert result["verification"]["state"] == expected
    assert server.manager_methods == ["getMyApps", "roomListInfo", "authorized", "cancelRoomApp", *reads]


def test_reply_checks_the_current_invitation_and_exact_personal_receipt(tmp_path):
    view = sample()
    pending = projection()
    cells = pending["Data"]["rows"][0]["cells"]
    cells[0].update(linkURL="/meeting.do?method=view&meetingId=22", cellContent=view["meetingVo"]["title"])
    cells[3]["cellContent"] = "会议"
    calls = []

    def respond(method, url, *, body):
        query = parse_qs(urlsplit(url).query)
        if method == "GET":
            if urlsplit(url).path == "/seeyon/rest/template/myTemplate":
                return {"status": 200, "text": json.dumps({"code": 0, "data": {"templates": []}})}
            if query.get("method") == ["main"]:
                return {"status": 200, "text": portal_html()}
            if query.get("method") == ["vPortalData"]:
                return {"status": 200, "text": script()}
            assert query.get("managerMethod") == ["doProjection"]
            calls.append("pending")
            return {"status": 200, "text": json.dumps(pending)}
        assert method == "POST" and query["managerName"] == ["meetingAjaxManager"]
        fields = parse_qs(body)
        action = fields["managerMethod"][0]
        calls.append(action)
        if action == "reply":
            payload = json.loads(fields["arguments"][0])[0]
            view["myReply"].update(feedbackFlag=int(payload["feedbackFlag"]), feedback=payload["feedback"])
            return {"status": 200, "text": ""}
        assert action == "meetingView"
        return {"status": 200, "text": json.dumps(view)}

    with native_session(tmp_path, respond) as (adapter, worker):
        plan = reply.prepare_meeting_reply(
            adapter, worker, {"affair_id": "1", "attitude": "join", "feedback": "会前准备"},
        )["plan"]
    with native_session(tmp_path, respond) as (adapter, worker):
        result = reply.commit_meeting_reply(adapter, worker, plan, enter_commit_boundary=lambda: calls.append("authorized"))
    assert calls == ["pending", "meetingView"] * 2 + ["authorized", "reply", "meetingView"]
    assert result["verified"] and result["verification"]["attitude"] == "join"
