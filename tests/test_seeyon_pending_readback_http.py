"""Offline evidence for the independent post-submit reader, with no real navigation."""
import json
from unittest.mock import Mock

import pytest

from agentbridge.adapters.seeyon_central import (
    SeeyonCentralAdapter, SeeyonLoginRequired, SeeyonReadContractMismatch, SeeyonSessionCheckUnavailable,
)
from agentbridge.adapters.seeyon_pending_actions import (
    PENDING_ACTION_CAPABILITY_DEFINITIONS, PendingActionContractMismatch, PendingActionOutcomeUnknown,
)
from agentbridge.adapters.seeyon_pending_execution import execute_pending_action
from agentbridge.adapters.seeyon_pending_verification import verify_pending_action
from agentbridge.adapters.seeyon_read_transport import OaIdentityMismatch, readback_context
from agentbridge.browser.central import CentralBrowserPageWorker, CentralBrowserWorker
from tests.test_central_browser import FakePlaywrightController
from tests.test_seeyon_history_http import DONE, payload, rows
from tests.test_seeyon_pending_actions import FakeWorker, _fixture
from tests.test_seeyon_pending_submission import FakeResponse
from tests.test_seeyon_pending_query import BASE, payload as pending_page, rows as pending_rows
from tests.test_seeyon_portal_http import Reader, portal_html, projection, script


TEMPLATES = {"code": 0, "data": {"templates": []}}
TARGET = {
    "affair_id": "-9111111111111111111", "summary_id": "9111111111111111112",
    "process_id": "9111111111111111113", "template_id": "-9111111111111111114",
    "form_app_id": "9111111111111111115", "form_record_id": "9111111111111111116",
    "title": "合成待办核验",
}
ROW = {
    "affairId": TARGET["affair_id"], "summaryId": TARGET["summary_id"], "processId": TARGET["process_id"],
    "templeteId": TARGET["template_id"], "formAppId": TARGET["form_app_id"],
    "formRecordid": TARGET["form_record_id"], "subject": TARGET["title"],
}
PROFILES = [(d["profile"], d["action_kind"]) for d in PENDING_ACTION_CAPABILITY_DEFINITIONS]
PROFILES.append(("missed_punch", "approval"))


@pytest.fixture
def central_action(tmp_path):
    controller = FakePlaywrightController()
    action = FakeWorker(_fixture("efficiency_data")).page
    action.url = BASE + "collaboration/collaboration.do?method=summary&affairId=" + TARGET["affair_id"]
    controller.context.pages[0] = action
    with CentralBrowserWorker(profile_path=tmp_path, allowed_origins={"https://oa.example.test"},
                              playwright_starter=lambda: controller) as owner:
        owner.expected_principal_ref = "Alice"
        yield owner, action, controller.context


def _dispatch(owner, boundary, revalidate=lambda: None, **changes):
    return execute_pending_action(
        SeeyonCentralAdapter(base_url=BASE), owner, target={**TARGET, **changes}, opinion="合成意见",
        action_kind="approval", attitude_code="agree", enter_commit_boundary=boundary,
        revalidate_target=revalidate, contract_error=PendingActionContractMismatch,
        outcome_error=PendingActionOutcomeUnknown,
    )


FINISH = "/collaboration/collaboration.do?method=finishWorkItem&affairId=" + TARGET["affair_id"]


@pytest.mark.parametrize("signal", ["during_dispatch", "after_dispatch", "lost"])
def test_bound_reader_uses_no_page_and_only_exact_finish_can_wake_readback(central_action, signal):
    owner, action, context = central_action
    boundary = Mock()
    net = Reader(TEMPLATES, portal_html(), script(), projection(0), payload([ROW]))
    owner.request = net.request
    context.new_page = Mock(side_effect=AssertionError("no blank readback page"))
    evaluate = action.evaluate
    writes = []

    def evaluate_once(script, arg=None):
        result = evaluate(script, arg)
        if isinstance(arg, dict) and "opinion" in arg:
            boundary.assert_called_once_with()
            writes.append(True)
            if signal == "during_dispatch":
                action.handlers["response"](FakeResponse(FINISH))
        return result

    action.evaluate = evaluate_once
    matches = []

    def wait(event, *, predicate, timeout):
        unrelated = FakeResponse(FINISH)
        unrelated.url = unrelated.url.replace("oa.example.test", "other.example.test")
        matches.extend([event, timeout, *[predicate(response) for response in (
            unrelated, FakeResponse(FINISH + "0"), FakeResponse(FINISH + "&affairId=1"),
            FakeResponse(FINISH, method="GET"), FakeResponse(FINISH, status=500),
            FakeResponse("/rest/cap4/form/saveOrUpdate"), FakeResponse(FINISH),
        )]])
        if signal == "lost":
            raise RuntimeError("lost event")
        action.handlers["response"](FakeResponse(FINISH))

    action.wait_for_event = Mock(side_effect=wait)
    result = _dispatch(owner, boundary)
    assert result["verification"]["confirmed"] and len(net.calls) == 5
    assert writes == [True] and context.pages == [action] and not action.handlers
    context.new_page.assert_not_called()
    if signal == "during_dispatch":
        action.wait_for_event.assert_not_called()
    else:
        assert matches == ["response", 800, False, False, False, False, False, False, True]
    if signal == "lost":
        assert len(action.pumped) == 1 and 0 < action.pumped[0] <= 800
    else:
        assert not action.pumped


def test_early_finish_does_not_override_conflicting_done_evidence(central_action):
    owner, action, context = central_action
    boundary = Mock()
    owner.request = Reader(TEMPLATES, portal_html(), script(), projection(0),
                           payload([dict(ROW, processId="12")])).request
    action.wait_for_event = Mock(side_effect=lambda *a, **kw: action.handlers["response"](FakeResponse(FINISH)))
    with pytest.raises(PendingActionOutcomeUnknown, match="done_identity_mismatch"):
        _dispatch(owner, boundary)
    boundary.assert_called_once_with()
    assert not action.pumped and context.pages == [action]


def test_invalid_reader_or_replaced_action_page_stops_before_submission(central_action):
    owner, action, context = central_action
    boundary = Mock()
    request = context.request
    context.request = None
    with pytest.raises(PendingActionContractMismatch):
        _dispatch(owner, boundary)
    context.request = request
    from agentbridge.adapters.seeyon_pending_execution import PendingActionNotReady
    with pytest.raises(PendingActionNotReady):
        _dispatch(owner, boundary, lambda: context.pages.pop())
    assert not action.handlers and action.commit_payload is None
    boundary.assert_not_called()


def test_fallback_page_created_once_and_closed_without_navigating_action(central_action):
    owner, action, context = central_action
    with readback_context(owner) as reader:
        assert context.pages == [action]
        page = reader.goto(BASE + "main.do")
        assert reader.page is page and page is not action and owner.page is action
        assert len(context.pages) == 2 and "method=summary" in action.url
    assert page.closed
    with pytest.raises(RuntimeError, match="closed"):
        reader.goto(BASE + "main.do")
    with pytest.raises(RuntimeError, match="closed"):
        reader.request("GET", BASE + "main.do")


def test_fallback_refuses_alias_without_navigating_or_closing_original(central_action):
    owner, action, context = central_action
    context.new_page = Mock(return_value=action)
    action.close = Mock()
    with readback_context(owner) as reader, pytest.raises(RuntimeError, match="independent"):
        reader.goto(BASE + "main.do")
    action.close.assert_not_called()


def reader(*replies, independent=True):
    owner = Reader(TEMPLATES, *replies)
    owner.direct_reads = False
    owner._require_started = Mock()
    owner.page = Mock()
    if not independent:
        return owner, owner
    owner.request_only = False
    return owner, CentralBrowserPageWorker(owner, owner.page)


def verify(*replies, target=TARGET, independent=True, adapter=None):
    adapter = adapter or SeeyonCentralAdapter(base_url=BASE)
    owner, worker = reader(portal_html(), script(), *replies, independent=independent)
    with adapter.capability_scope(worker):
        result = verify_pending_action(adapter, worker, target)
    owner.ensure_browser.assert_not_called()
    owner.page.goto.assert_not_called()
    owner.page.evaluate.assert_not_called()
    return result, owner.calls


@pytest.mark.parametrize(("profile", "kind"), PROFILES)
def test_shared_executor_keeps_reader_and_event_pump_but_never_navigates_for_exact_http_proof(profile, kind):
    target = dict(TARGET, profile=profile)
    row = dict(ROW)
    if profile == "standard_collaboration":
        target.update(template_id="", form_app_id="", form_record_id="")
        row.update(templeteId=None, formAppId=None, formRecordid=None)
    first = projection()
    title_cell = first["Data"]["rows"][0]["cells"][0]
    title_cell.update(id=target["affair_id"], linkURL=title_cell["linkURL"].replace(
        "affairId=1", "affairId=" + target["affair_id"]))
    owner, reader_page = reader(portal_html(), script(), first, portal_html(), script(),
                                projection(0), payload([row]))
    worker = FakeWorker(_fixture("efficiency_data"))
    worker.readback_worker = reader_page
    worker.page.evaluate = Mock(wraps=worker.page.evaluate)
    adapter = SeeyonCentralAdapter(base_url=BASE)
    boundary = Mock()

    def revalidate():
        assert worker.readback_opened and not owner.calls
        assert worker.page.commit_payload is None
        boundary.assert_not_called()

    outcome = execute_pending_action(
        adapter, worker, target=target, opinion="合成意见", action_kind=kind,
        attitude_code="" if kind == "acknowledgement" else "agree",
        enter_commit_boundary=boundary, revalidate_target=revalidate,
        contract_error=PendingActionContractMismatch, outcome_error=PendingActionOutcomeUnknown,
    )
    boundary.assert_called_once_with()
    assert worker.readback_closed and worker.page.pumped == [800, 800]
    assert outcome["verification"]["confirmed"] and outcome["execution"]["readback"]["attempts"] == 2
    assert sum("opinion" in (call.args[1] or {}) for call in worker.page.evaluate.call_args_list
               if len(call.args) == 2) == 1
    assert len(owner.calls) == 8
    assert owner.calls[-1][3]["managerMethod"] == ["getDoneList"]
    assert json.loads(owner.calls[-1][3]["arguments"][0]) == [{"page": 1, "size": 50}, DONE]
    owner.page.goto.assert_not_called()
    owner.page.evaluate.assert_not_called()
    assert target["summary_id"] not in json.dumps(outcome)


@pytest.mark.parametrize("independent", [True, False])
def test_done_verification_uses_bounded_exact_scan_and_rechecks_page_one(independent):
    first = payload(rows(50), total=102)
    result, calls = verify(projection(0), first, payload([ROW, *rows(49, 200)], 102, 2), first,
                           independent=independent)
    assert result["confirmed"] is True
    assert [json.loads(call[3]["arguments"][0])[0]["page"] for call in calls[4:]] == [1, 2, 1]


def test_identity_remains_private_to_exact_done_match_and_unavailable_to_keyword_search():
    rows_with_other = payload([*rows(1), ROW])
    _, worker = reader(rows_with_other, rows_with_other, rows_with_other, independent=False)
    adapter = SeeyonCentralAdapter(base_url=BASE)
    with adapter.capability_scope(worker):
        private = adapter.read_pending_done(worker, target=TARGET)
        assert "identity" not in private["items"][0]
        assert private["items"][1]["identity"] == {
            k: TARGET[k] for k in ("summary_id", "process_id", "template_id", "form_app_id", "form_record_id")
        }
        public = adapter.list_workflows(worker, collection="done")
        assert "identity" not in json.dumps(public) and TARGET["summary_id"] not in json.dumps(public)
        assert adapter.list_workflows(worker, collection="done", arguments={"keyword": TARGET["process_id"]})["count"] == 0


@pytest.mark.parametrize("name", ["summaryId", "processId", "templeteId", "formAppId", "formRecordid"])
def test_any_conflicting_identity_wins_over_missing_fields_and_cannot_trigger_a_page_retry(name):
    row = {**ROW, "processId": None, name: "9111111111111111117"}
    result, _ = verify(projection(0), payload([row]))
    assert result["reason"] == "done_identity_mismatch" and not result["confirmed"]


@pytest.mark.parametrize("change", [
    {"summaryId": int(ROW["summaryId"])}, {"processId": float(ROW["processId"])},
    {"formRecordid": True}, {"formAppId": {}}, {"templeteId": " 123"},
    {"templateId": "888"}, {"formRecordId": "999"}, {"summaryId": "1e18"},
])
def test_rounded_malformed_or_ambiguous_identity_is_never_coerced(change):
    with pytest.raises(SeeyonReadContractMismatch):
        verify(projection(0), payload([{**ROW, **change}]))


@pytest.mark.parametrize("missing", ["processId", "summaryId", "templeteId", "formAppId", "formRecordid"])
def test_incomplete_identity_requires_exact_done_detail_on_the_same_read_page(missing):
    row = dict(ROW)
    row.pop(missing)
    owner, worker = reader(portal_html(), script(), projection(0), payload([row]))
    adapter = SeeyonCentralAdapter(base_url=BASE)
    adapter._render_workflow_source_detail = Mock(return_value={})
    owner.page.evaluate.return_value = {"identity": TARGET, "affair_matches": True,
                                        "page_path": "/seeyon/collaboration/collaboration.do"}
    with adapter.capability_scope(worker):
        assert verify_pending_action(adapter, worker, TARGET)["confirmed"] is True
    adapter._render_workflow_source_detail.assert_called_once()
    used_worker, source = adapter._render_workflow_source_detail.call_args.args
    assert used_worker is worker and source["affair_id"] == TARGET["affair_id"]
    assert "openFrom=listDone" in source["href"]
    owner.page.evaluate.assert_called_once()


@pytest.mark.parametrize("bad", [
    projection(0, state="0"), projection(0, y="2"), projection(0, total=2), projection(2, total=1),
    {"success": False, **projection(0)},
])
def test_unproven_pending_projection_cannot_switch_to_a_weaker_reader(bad):
    adapter = SeeyonCentralAdapter(base_url=BASE)
    adapter.list_workflows = Mock(side_effect=AssertionError("unexpected fallback"))
    with pytest.raises(SeeyonReadContractMismatch):
        verify(bad, adapter=adapter)


@pytest.mark.parametrize("response", [404, payload(rows(50, 200), 51)])
def test_incomplete_done_pagination_cannot_confirm_or_open_detail(response):
    first = payload(rows(50), 51)
    result, _ = verify(projection(0), first, payload([ROW], total=51, page=2), response)
    assert not result["confirmed"] and result["reason"] == "done_scan_unproven"


def test_incomplete_pending_cannot_start_done_lookup():
    result, calls = verify(projection(total=101), pending_page(pending_rows(50), total=101),
                           pending_page(pending_rows(50, start=51), total=101, page=2))
    assert result["reason"] == "pending_coverage_incomplete" and len(calls) == 6


@pytest.mark.parametrize(("reply", "error"), [
    (401, SeeyonLoginRequired), (403, SeeyonReadContractMismatch), (503, SeeyonSessionCheckUnavailable),
    ({"data": [ROW], "success": False}, SeeyonReadContractMismatch),
])
def test_rejected_done_reads_never_trigger_fallback(reply, error):
    with pytest.raises(error):
        verify(projection(0), reply)


def test_principal_mismatch_never_proves_pending_absence():
    adapter = SeeyonCentralAdapter(base_url=BASE)
    owner, worker = reader(portal_html(), script(name="other"))
    with adapter.capability_scope(worker), pytest.raises(OaIdentityMismatch):
        verify_pending_action(adapter, worker, TARGET)
    assert len(owner.calls) == 3


def test_request_only_readback_without_a_bound_principal_never_queries():
    adapter = SeeyonCentralAdapter(base_url=BASE)
    owner, worker = reader(independent=False)
    worker.expected_principal_ref = None
    with pytest.raises(SeeyonReadContractMismatch):
        verify_pending_action(adapter, worker, TARGET)
    assert owner.calls == []


@pytest.mark.parametrize("principal_conflict", [True, False])
def test_post_boundary_identity_conflict_stops_without_polling_or_replaying(principal_conflict):
    replies = ([portal_html(), script(name="other")] if principal_conflict else
               [portal_html(), script(), projection(0), payload([dict(ROW, summaryId="987")])])
    owner, readback = reader(*replies, portal_html(), script(), projection(0), payload([ROW]))
    worker = FakeWorker(_fixture("efficiency_data"))
    worker.readback_worker = readback
    boundary = Mock()
    with pytest.raises(PendingActionOutcomeUnknown) as caught:
        execute_pending_action(
            SeeyonCentralAdapter(base_url=BASE), worker, target=TARGET, opinion="合成意见",
            action_kind="approval", attitude_code="agree", enter_commit_boundary=boundary,
            revalidate_target=lambda: None, contract_error=PendingActionContractMismatch,
            outcome_error=PendingActionOutcomeUnknown,
        )
    if principal_conflict:
        assert isinstance(caught.value.__cause__, OaIdentityMismatch)
    boundary.assert_called_once_with()
    assert len(owner.calls) == 1 + len(replies)
    assert worker.readback_closed and worker.page.pumped == [800]
    owner.page.goto.assert_not_called()


def test_unsupported_portal_uses_only_registered_page_fallback():
    adapter = SeeyonCentralAdapter(base_url=BASE)
    owner, worker = reader("<html></html>", projection(0), payload([ROW]))
    adapter._discover_pending_section_url = Mock(return_value=BASE + "ajax.do")
    with adapter.capability_scope(worker):
        assert verify_pending_action(adapter, worker, TARGET)["confirmed"] is True
    adapter._discover_pending_section_url.assert_called_once_with(worker)
    assert len(owner.calls) == 4
