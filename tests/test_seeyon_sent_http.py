"""Governed sent baselines and revoke verification with synthetic read-only IO."""
import json
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from agentbridge.adapters.seeyon_central import (
    SeeyonCentralAdapter, SeeyonLoginRequired, SeeyonReadContractMismatch, SeeyonSessionCheckUnavailable,
)
from agentbridge.adapters.seeyon_read_transport import OaIdentityMismatch
from agentbridge.adapters.seeyon_sent_readback import new_sent_candidates, sent_snapshot
from agentbridge.adapters.seeyon_workflow_revoke import (
    WorkflowRevokeContractMismatch, WorkflowRevokeOutcomeUnknown,
    _load_collection_rows, _normalize_collection_row, _wait_for_revoke_readback,
    prepare_workflow_revoke, revoke_workflow,
)
from agentbridge.browser.central import CentralBrowserWorker
from tests.test_central_browser import FakePlaywrightController
from tests.test_seeyon_workflow_revoke import _plan


BASE = "https://oa.example.test/seeyon/"
TEMPLATE = "-9123456789012345678"
FORM = "9134567890123456789"


def row(number=1, **changes):
    return {"affairId": str(9007199254740992 + number), "summaryId": str(-9007199254740992 - number),
            "processId": str(9107199254740992 + number), "subject": "合成请假-事假", "templeteId": TEMPLATE,
            "formAppId": FORM, "formRecordid": str(number), "flowFinished": False,
            "state": 0, "subState": 0, "summaryState": 0, "affairState": 2, **changes}


def page(rows, number=1, total=None, **changes):
    total = len(rows) if total is None else total
    return {"page": number, "size": 100, "pages": (total + 99) // 100,
            "total": total, "data": rows, **changes}


class Reader:
    request_only = True
    request_checkpoint = {"http": {"stage": "accepted"}}

    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []
        self.probes = 0
        self.promotions = []
        self.grid = Mock()
        self.reject_last_response = Mock()

    def request(self, method, url, **kwargs):
        if method == "GET":
            assert urlsplit(url).path == "/seeyon/rest/template/myTemplate"
            self.probes += 1
            return {"status": 200, "url": url, "json": {"code": 0, "data": {"templates": []}}}
        assert method == "POST" and url.startswith(BASE + "ajax.do?")
        assert parse_qs(urlsplit(url).query)["managerName"] == ["colManager"]
        fields = parse_qs(kwargs["body"])
        paging, options = json.loads(fields["arguments"][0])
        assert paging["size"] == 100 and options == {"dumpData": "false"}
        self.calls.append((fields["managerMethod"][0], paging["page"]))
        reply = next(self.responses)
        if isinstance(reply, Exception):
            raise reply
        return {"status": reply if type(reply) is int else 200, "url": url, "json": reply}

    def ensure_browser(self, **options):
        assert self.request_only
        self.request_only = False
        self.promotions.append(options)

    def goto(self, url, **kwargs):
        assert not self.request_only
        self.grid.url = url
        return self.grid


@pytest.mark.parametrize("count", [0, 1, 230, 2000])
def test_complete_scan_checks_first_page_and_retains_exact_long_identities(count):
    rows = [row(i) for i in range(count)]
    if rows:
        rows[-1].update(templeteId=None, formAppId=None, formRecordid=None)
    pages = [page(rows[i:i+100], i//100 + 1, count) for i in range(0, count, 100)] or [page([])]
    reader = Reader(*pages, pages[0])
    result, grid = SeeyonCentralAdapter(base_url=BASE).load_sent_workflow_rows(reader)
    assert [item["affair_id"] for item in result] == [r["affairId"] for r in rows]
    assert [item["summary_id"] for item in result] == [r["summaryId"] for r in rows]
    assert reader.calls == [("getSentList", p["page"]) for p in [*pages, pages[0]]]
    assert grid is None and not reader.promotions


def test_sent_delta_in_browser_owner_and_child_never_navigates_action_page(tmp_path):
    before = page([row()])
    after = page([row(2), row(), row(3, formAppId=None), row(4, templeteId="0")])
    reader = Reader(before, before, after, after)
    adapter = SeeyonCentralAdapter(base_url=BASE)
    with CentralBrowserWorker(profile_path=tmp_path, allowed_origins={"https://oa.example.test"},
                              playwright_starter=FakePlaywrightController) as owner:
        owner.request = reader.request
        baseline = sent_snapshot(adapter, owner)
        assert baseline == {"affair_ids": [row()["affairId"]]}
        with owner.fork_page() as child:
            matches = new_sent_candidates(adapter, child, baseline_affair_ids=set(baseline["affair_ids"]),
                                          template_id=TEMPLATE, form_app_id=FORM, title_markers=("请假", "事假"))
            assert [item["affair_id"] for item in matches] == [row(2)["affairId"]]
            assert child.page.url == owner.page.url == "about:blank"


@pytest.mark.parametrize("bad", [
    {"data": []}, page([], total=1), page([], size=50), page([], total=False),
    page([], page=True), page([], pages=2), page([], code=500), page([], success=False),
    page([row()], total=2001), page([row(), row()]), page([None]), page([row(affairId=9007199254740993)]),
    page([row(summaryId="")]), page([row(processId=None)]), page([row(formRecordid=12.0)]),
    page([row(flowFinished=0)]), page([row(summaryState=False)]), page([row(subject="")]),
])
def test_missing_or_ambiguous_sent_evidence_cannot_be_used_even_as_baseline(bad):
    worker = Reader(bad)
    with pytest.raises((WorkflowRevokeContractMismatch, SeeyonReadContractMismatch)):
        sent_snapshot(SeeyonCentralAdapter(base_url=BASE), worker)
    assert not worker.promotions
    worker.reject_last_response.assert_called()


@pytest.mark.parametrize("change", ["later_failure", "duplicate", "short_page", "total", "order", "identity"])
def test_subsequent_failure_or_concurrent_change_never_switches_to_another_grid(change):
    rows = [row(i) for i in range(100)]
    first = page(rows, total=101)
    last = {"later_failure": 404, "duplicate": page([row()], 2, 101),
            "short_page": page([], 2, 101), "total": page([row(100), row(101)], 2, 102)}.get(
                change, page([row(100)], 2, 101))
    anchor = list(reversed(rows)) if change == "order" else [row(0, processId="7"), *rows[1:]]
    worker = Reader(first, last, page(anchor, total=101))
    with pytest.raises(WorkflowRevokeContractMismatch):
        _load_collection_rows(SeeyonCentralAdapter(base_url=BASE), worker, collection="sent")
    assert not worker.promotions
    worker.reject_last_response.assert_called()


def test_only_unique_active_target_opens_registered_sent_page_for_native_eligibility():
    adapter = SeeyonCentralAdapter(base_url=BASE)
    inputs = {"affair_id": row()["affairId"], "repeal_comment": "测试"}
    for data in ([], [row(2)], [row(flowFinished=True)], [row(summaryState=2)]):
        worker = Reader(page(data), page(data))
        with pytest.raises(WorkflowRevokeContractMismatch):
            prepare_workflow_revoke(adapter, worker, inputs)
        assert not worker.promotions
    worker = Reader(page([row()]), page([row()]))
    worker.grid.evaluate.return_value = {"ready": True, "secret_message": "", "repeal_message": "", "affair_message": ""}
    target = prepare_workflow_revoke(adapter, worker, inputs)["plan"]["target"]
    assert target["summary_id"] == row()["summaryId"]
    assert worker.promotions == [{}] and worker.grid.url == BASE + "collaboration/collaboration.do?method=listSent"
    worker.grid.evaluate.assert_called_once()
    assert "checkIsCanRepeal" in worker.grid.evaluate.call_args.args[0]


@pytest.mark.parametrize("difference", [
    {"summaryId": "5"}, {"processId": "7"}, {"subject": "另一个流程"}, {"formRecordid": None},
    {"templeteId": "8"}, {"formAppId": "9"}, {"bodyType": "10"},
])
def test_stale_revoke_plan_is_refused_before_page_and_authorization(difference):
    changed = page([row(**difference)])
    worker = Reader(changed, changed)
    consume = Mock()
    with pytest.raises(WorkflowRevokeContractMismatch, match="changed after revoke authorization"):
        revoke_workflow(SeeyonCentralAdapter(base_url=BASE), worker, _plan(_normalize_collection_row(row())),
                        enter_commit_boundary=consume)
    consume.assert_not_called()
    assert not worker.promotions
    worker.grid.evaluate.assert_not_called()


def test_revoke_approval_does_not_bypass_the_live_native_eligibility_check():
    current = page([row()])
    worker = Reader(current, current)
    worker.grid.evaluate.return_value = {"ready": True, "secret_message": "", "repeal_message": "blocked",
                                         "affair_message": ""}
    consume = Mock()
    with pytest.raises(WorkflowRevokeContractMismatch, match="blocked"):
        revoke_workflow(SeeyonCentralAdapter(base_url=BASE), worker, _plan(_normalize_collection_row(row())),
                        enter_commit_boundary=consume)
    consume.assert_not_called()
    assert worker.promotions == [{}]
    worker.grid.evaluate.assert_called_once()
    worker.grid.locator.assert_not_called()


def test_only_initial_route_fallback_may_use_an_independently_verified_grid():
    adapter = SeeyonCentralAdapter(base_url=BASE)
    worker = Reader(404)
    worker.grid.evaluate.return_value = page([row()])
    rows, grid = _load_collection_rows(adapter, worker, collection="sent")
    assert worker.promotions == [{"state": worker.request_checkpoint}]
    assert grid is worker.grid and rows[0]["affair_id"] == row()["affairId"]
    worker = Reader(404)
    worker.grid.evaluate.return_value = []
    with pytest.raises(WorkflowRevokeContractMismatch):
        _load_collection_rows(adapter, worker, collection="sent")


@pytest.mark.parametrize("changes", [{}, {"state": 0}, {"subStateName": "草稿"}, {"subStateName": None},
                                     {"processId": None}, {"formRecordid": "77"}])
def test_revoke_requires_absence_and_corroborating_wait_send_state(changes):
    revoked = {**row(), "state": 2, "subState": 3, "subStateName": "撤销", **changes}
    wait = page([row(2, processId=None, formRecordid=None), revoked])
    worker = Reader(page([]), page([]), wait, wait)
    action = Mock()

    def observe():
        return _wait_for_revoke_readback(SeeyonCentralAdapter(base_url=BASE), worker,
                                        target=_normalize_collection_row(row()), action_page=action,
                                        timeout_seconds=5)

    if changes:
        with pytest.raises(WorkflowRevokeOutcomeUnknown):
            observe()
    else:
        assert observe()["sub_state"] == 3
    assert worker.calls == [("getSentList", 1)] * 2 + [("getWaitSendList", 1)] * 2
    assert not worker.promotions
    action.wait_for_timeout.assert_called_once_with(250)
    assert worker.probes == 1


def test_pending_transition_rechecks_sent_before_reading_wait_send():
    present = page([row()])
    wait = page([row(state=2, subState=3, subStateName="撤销")])
    worker = Reader(present, present, page([]), page([]), wait, wait)
    action = Mock()
    with patch("agentbridge.adapters.seeyon_workflow_revoke.time.sleep"):
        result = _wait_for_revoke_readback(SeeyonCentralAdapter(base_url=BASE), worker,
                                           target=_normalize_collection_row(row()), action_page=action,
                                           timeout_seconds=5)
    assert result["sub_state_name"] == "撤销"
    assert worker.calls == [("getSentList", 1)] * 4 + [("getWaitSendList", 1)] * 2
    assert not worker.promotions
    assert worker.probes == action.wait_for_timeout.call_count == 2


_CHECKS = [
    ("secretAjaxManager", "checkUserSecretLevel", [row()["summaryId"]]),
    ("colManager", "checkIsCanRepeal", [{"summaryId": row()["summaryId"]}]),
    ("portalAffairManager", "checkAffairValid", [row()["affairId"]]),
]


def bound_reader(tmp_path, *replies, principal="synthetic", current=None):
    """Exercise the production worker type with only synthetic transport and page calls."""
    current = page([current or row()])
    source = Reader(current, current)
    replies = iter(replies)
    worker = CentralBrowserWorker(profile_path=tmp_path, allowed_origins={"https://oa.example.test"},
                                  request_only=True, playwright_starter=lambda: pytest.fail("real browser"))
    worker.expected_principal_ref = principal
    worker.request_checkpoint = source.request_checkpoint
    worker.reject_last_response = Mock()
    worker.checks = []

    def request(method, url, **kwargs):
        fields = parse_qs(kwargs.get("body", ""))
        if method == "GET" or fields.get("managerMethod") == ["getSentList"]:
            return source.request(method, url, **kwargs)
        assert method == "POST" and url.startswith(BASE + "ajax.do?")
        query = parse_qs(urlsplit(url).query)
        assert query["method"] == ["ajaxAction"] and set(query) == {"method", "managerName", "rnd"}
        assert set(fields) == {"managerMethod", "arguments"}
        worker.checks.append((query["managerName"][0], fields["managerMethod"][0],
                              json.loads(fields["arguments"][0])))
        response = next(replies)
        if isinstance(response, Exception):
            raise response
        status = response if type(response) is int else 200
        text = response.decode() if isinstance(response, bytes) else json.dumps(response)
        return {"status": status, "url": url, "text": text, "json": response if isinstance(response, dict) else None}

    worker.request = request
    worker.ensure_browser = Mock(side_effect=lambda **_: setattr(worker, "request_only", False))
    source.grid.url = BASE + "collaboration/collaboration.do?method=listSent"
    source.grid.evaluate.return_value = {"ready": True, "secret_message": "", "repeal_message": "", "affair_message": ""}
    worker.goto = Mock(return_value=source.grid)
    return worker


def prepare_revoke(worker):
    return prepare_workflow_revoke(SeeyonCentralAdapter(base_url=BASE), worker,
                                   {"affair_id": row()["affairId"], "repeal_comment": "测试"})


@pytest.mark.parametrize("commit", [False, True])
@pytest.mark.parametrize("responses", [
    ("private",), ("", {"msg": "private"}), ("", {"msg": "private", "isConfirm": True}),
    ("", {}, "private"),
])
def test_direct_denial_stops_before_the_next_check_page_or_authorization(tmp_path, responses, commit):
    worker = bound_reader(tmp_path, *responses)
    consume = Mock()
    with pytest.raises(WorkflowRevokeContractMismatch) as denied:
        if commit:
            revoke_workflow(SeeyonCentralAdapter(base_url=BASE), worker, _plan(_normalize_collection_row(row())),
                            enter_commit_boundary=consume)
        else:
            prepare_revoke(worker)
    assert "private" not in str(denied.value)
    assert worker.checks == _CHECKS[:len(responses)]
    worker.ensure_browser.assert_not_called()
    worker.goto.assert_not_called()
    consume.assert_not_called()


def test_direct_allow_still_requires_live_page_permission_before_revoke(tmp_path):
    worker = bound_reader(tmp_path, "", {}, "")
    worker.goto.return_value.evaluate.return_value = {"ready": False}
    consume = Mock()
    with pytest.raises(WorkflowRevokeContractMismatch, match="eligibility checks"):
        revoke_workflow(SeeyonCentralAdapter(base_url=BASE), worker, _plan(_normalize_collection_row(row())),
                        enter_commit_boundary=consume)
    assert worker.checks == _CHECKS
    worker.ensure_browser.assert_called_once_with()
    worker.goto.return_value.evaluate.assert_called_once()
    worker.goto.return_value.locator.assert_not_called()
    consume.assert_not_called()


@pytest.mark.parametrize("reply", [b"", b"not JSON", 404, {"msg": ""}, {"unexpected": True}, None])
def test_indeterminate_http_check_uses_the_trusted_page_without_other_http_checks(tmp_path, reply):
    worker = bound_reader(tmp_path, "", reply)
    assert prepare_revoke(worker)["plan"]["preconditions"]["oa_revoke_precheck_passed"]
    assert worker.checks == _CHECKS[:2]
    worker.ensure_browser.assert_called_once_with(state=worker.request_checkpoint)
    worker.goto.return_value.evaluate.assert_called_once()


@pytest.mark.parametrize("reply,error", [
    (401, SeeyonLoginRequired), (403, SeeyonReadContractMismatch), (503, SeeyonSessionCheckUnavailable),
    ({"code": "401"}, SeeyonLoginRequired), ({"code": 403}, SeeyonReadContractMismatch),
    (OaIdentityMismatch(), OaIdentityMismatch),
])
def test_failed_http_revoke_checks_do_not_become_eligibility_or_page_fallback(tmp_path, reply, error):
    worker = bound_reader(tmp_path, reply)
    with pytest.raises(error):
        prepare_revoke(worker)
    assert worker.checks == _CHECKS[:1]
    worker.reject_last_response.assert_called_once()
    worker.ensure_browser.assert_not_called()


def test_http_precheck_is_bound_to_a_user_and_the_exact_frozen_target(tmp_path):
    worker = bound_reader(tmp_path, principal="  ")
    prepare_revoke(worker)
    assert not worker.checks
    worker.goto.return_value.evaluate.assert_called_once()
    worker = bound_reader(tmp_path, current=row(processId="4"))
    with pytest.raises(WorkflowRevokeContractMismatch, match="changed after revoke authorization"):
        revoke_workflow(SeeyonCentralAdapter(base_url=BASE), worker, _plan(_normalize_collection_row(row())),
                        enter_commit_boundary=lambda: pytest.fail("authorization consumed"))
    assert not worker.checks
    worker.ensure_browser.assert_not_called()
