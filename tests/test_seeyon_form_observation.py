"""Only synthetic page events. No browser, service, or network."""
from contextvars import Context
import json
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlencode

import pytest

from agentbridge.adapters import (
    seeyon_business_trip as trip, seeyon_business_trip_submit as send_trip,
    seeyon_leave as leave, seeyon_leave_submit as send_leave,
    seeyon_missed_punch as punch, seeyon_workflow_revoke as revoke,
)
from agentbridge.adapters.seeyon_form_observation import observe_form
from agentbridge.adapters.seeyon_observation_scope import collecting
from tests import (
    test_seeyon_business_trip as trip_fixture, test_seeyon_business_trip_submit as send_trip_fixture,
    test_seeyon_leave as leave_fixture, test_seeyon_leave_submit as send_leave_fixture,
    test_seeyon_missed_punch as punch_fixture, test_seeyon_workflow_revoke as revoke_fixture,
)


ORIGIN = "https://oa.example.test"
ADAPTER = SimpleNamespace(origin=ORIGIN)
COLLAB = ORIGIN + "/seeyon/collaboration/collaboration.do?method="
SAVE = COLLAB + "saveDraft"
SEND = COLLAB + "send"
CAP4 = ORIGIN + "/seeyon/rest/cap4/form/saveOrUpdate"
AJAX = ORIGIN + "/seeyon/ajax.do?method=ajaxAction&managerName="
SEND_PHASES = ["affair_lock_check", "template_check", "cap4_form_save", "cap4_form_save", "workflow_send"]


class Request:
    def __init__(self, url, method, body):
        self.url, self.method, self.post_data = url, method, body


class Page:
    def __init__(self):
        self.url = COLLAB + "newColl"
        self.listeners = {}
        self.wait_for_load_state = Mock()

    def on(self, event, handler):
        self.listeners.setdefault(event, []).append(handler)

    def remove_listener(self, event, handler):
        self.listeners[event].remove(handler)

    def emit(self, event, payload):
        for handler in self.listeners.get(event, ()):
            # Real callbacks can run outside the execution's ContextVar scope.
            Context().run(handler, payload)

    def post(self, url, body="private", *, method="POST", status=200, final=None, paired=True):
        request = Request(url, method, body)
        if paired:
            self.emit("request", request)
        self.emit("response", SimpleNamespace(request=request, url=final or url, status=status))

    def rpc(self, method, argument, *, manager="colManager"):
        self.post(AJAX + manager, urlencode(dict(managerMethod=method, arguments=json.dumps([argument]))))


@pytest.mark.parametrize("name,module,fixture,commit,send", [
    ("business_trip", trip, trip_fixture, trip.save_business_trip_draft, False),
    ("leave", leave, leave_fixture, leave.save_leave_draft, False),
    ("missed_punch", punch, punch_fixture, punch.save_missed_punch_draft, False),
    ("business_trip", send_trip, send_trip_fixture, send_trip.submit_business_trip_request, True),
    ("leave", send_leave, send_leave_fixture, send_leave.submit_leave_request, True),
])
def test_form_commit_collects_only_during_the_single_authorized_action(
        monkeypatch, name, module, fixture, commit, send):
    page, adapter = Page(), fixture.FakeAdapter()
    adapter.origin = ORIGIN
    inputs = getattr(module, f"normalize_{name}_inputs")(fixture._inputs())
    subject = "合成申请"
    plan = (fixture._plan(inputs, subject) if send else
            fixture._draft_plan(inputs) if module is punch else fixture._plan(inputs))
    opening = "_open_and_validate_draft_form" if module is punch else "_open_and_validate_form"
    monkeypatch.setattr(module, opening, Mock(return_value=(page, object())))
    monkeypatch.setattr(module, f"_fill_{name}_form", Mock())
    monkeypatch.setattr(module, f"_read_{name}_form", Mock(return_value={**inputs, "subject": subject}))
    for helper in ("_validate_optional_inputs", "_validate_supported_option", "_wait_for_cap4_frame",
                   "_wait_for_draft_frame", "_validate_form_controls", "_validate_draft_controls",
                   "_wait_for_sent_readback"):
        if hasattr(module, helper):
            monkeypatch.setattr(module, helper, Mock(return_value={}))
    timeline = []

    def boundary():
        page.post(SEND if send else SAVE)
        timeline.append("consumed")

    def click(**kwargs):
        timeline.append("click")
        if send:
            page.rpc("checkAffairAndLock4NewColJson", {})
            page.rpc("checkTemplate", {})
            page.post(CAP4)
            page.post(CAP4)
            page.post(SEND)
        else:
            page.post(SAVE)
            page.url = COLLAB + "newColl&summaryId=1&affairId=2&from=waitSend"

    page.locator = Mock(return_value=SimpleNamespace(click=click))
    with collecting(True) as phases:
        result = commit(adapter, object(), plan, enter_commit_boundary=boundary)
        page.post(SEND if send else SAVE)
    assert timeline == ["consumed", "click"] and result["verification"]["confirmed"]
    assert phases == (SEND_PHASES if send else ["draft_save"])
    assert len(page.listeners["response"]) == 1 and not page.listeners["request"]


def test_revoke_binds_checks_and_confirm_to_the_same_frozen_item(monkeypatch):
    page, row = Page(), revoke_fixture._sent_row()
    page.url = COLLAB + "listSent"
    affair, summary = row["affair_id"], row["summary_id"]
    argument = dict(affairId=affair, summaryId=summary, repealComment="private", isWFTrace=False)
    monkeypatch.setattr(revoke, "_resolve_collection_row", Mock(return_value=(row, page)))
    for name in ("_select_exact_sent_row", "_open_revoke_dialog", "_fill_revoke_comment", "_wait_for_revoke_readback"):
        monkeypatch.setattr(revoke, name, Mock(return_value={}))

    def check(*args):
        page.rpc("checkUserSecretLevel", summary, manager="secretAjaxManager")
        page.rpc("checkIsCanRepeal", {"summaryId": summary})
        page.rpc("checkAffairValid", affair, manager="portalAffairManager")

    def confirm(*args):
        assert timeline == ["consumed"]
        page.rpc("transRepal", dict(argument, affairId="other"))
        page.rpc("transRepal", dict(argument, summaryId="other"))
        page.rpc("transRepal", argument, manager="other")
        page.rpc("transRepal", argument)

    monkeypatch.setattr(revoke, "_check_revoke_eligibility", check)
    monkeypatch.setattr(revoke, "_confirm_revoke_dialog", confirm)
    timeline = []
    with collecting(True) as phases:
        result = revoke.revoke_workflow(ADAPTER, object(), revoke_fixture._plan(row),
                                        enter_commit_boundary=lambda: timeline.append("consumed"))
    assert result["workflow_revoked"] and phases == ["revoke_check", "workflow_revoke"]
    assert not any(page.listeners.values())


def test_ambiguous_unpaired_foreign_and_failed_requests_never_count():
    page = Page()
    with collecting(True) as phases, observe_form(ADAPTER, page, "send"):
        page.post(SAVE)
        page.post(SEND + "Now")
        page.post(SEND + "&method=send")
        page.post(SEND, method="GET")
        page.post(SEND, status=503)
        page.post(SEND, paired=False)
        page.post(SEND, final=SEND + "&another=1")
        page.post(SEND.replace(ORIGIN, ORIGIN + ".other"))
        page.post(CAP4.replace("/seeyon/", "/other/"))
        page.post(AJAX + "colManager", "managerMethod=checkTemplate&managerMethod=")
        page.post(AJAX + "colManager", "managerMethod=checkTemplate&managerName=other")
        page.post(AJAX + "colManager", "managerMethod=checkTemplate&private-malformed")
        page.rpc("checkTemplate", {}, manager="other")
    assert phases == [] and not any(page.listeners.values())


def test_wrong_check_order_and_ambiguous_revoke_do_not_identify_a_target():
    target = dict(summary_id="1", affair_id="2")
    page = Page()
    with collecting(True) as phases:
        with observe_form(ADAPTER, page, "check", target=target):
            page.rpc("checkAffairValid", "2", manager="portalAffairManager")
            page.rpc("checkUserSecretLevel", "1", manager="secretAjaxManager")
            page.rpc("checkIsCanRepeal", {"summaryId": "1"})
        with observe_form(ADAPTER, page, "revoke", target=target):
            for arguments in (
                '[{"affairId":"3","affairId":"2","summaryId":"1","repealComment":"private","isWFTrace":false}]',
                '[{"affairId":2,"summaryId":"1","repealComment":"private","isWFTrace":false}]',
                '[{"affairId":"2","summaryId":"1"}]',
            ):
                page.post(AJAX + "colManager", urlencode(dict(managerMethod="transRepal", arguments=arguments)))
    assert phases == []


def test_preserve_actual_order_and_ignore_late_or_duplicate_responses():
    page = Page()
    with collecting(True) as phases, observe_form(ADAPTER, page, "send"):
        first = Request(SEND, "POST", "")
        page.emit("request", first)
        page.post(CAP4)
        reply = SimpleNamespace(request=first, url=SEND, status=200)
        page.emit("response", reply)
        page.emit("response", reply)
        page.post(CAP4)
    assert phases == ["cap4_form_save", "workflow_send", "cap4_form_save"]


def test_optional_observer_cannot_change_failures_or_cross_execution_scopes():
    page = Page()
    with collecting(False), observe_form(ADAPTER, page, "draft"):
        assert not page.listeners
    with collecting(True) as phases, pytest.raises(RuntimeError, match="business error"):
        with observe_form(ADAPTER, page, "draft"):
            page.post(SAVE)
            raise RuntimeError("business error")
    assert phases == ["draft_save"] and not any(page.listeners.values())
    page.url = "https://other.example.test/seeyon/"
    with collecting(True) as other, observe_form(ADAPTER, page, "draft"):
        page.post(SAVE)
    assert other == []
