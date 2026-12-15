"""Synthetic coverage for the verified annual-leave-quota approval contract."""
from copy import deepcopy
from html import escape
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from agentbridge.adapters.seeyon_annual_leave_quota import (
    ALLOWED_TREATMENT_OPTIONS,
    ANNUAL_LEAVE_QUOTA_SNAPSHOT_SCRIPT,
    FIELD_LABELS,
    FORM_APP_ID,
    MASTER_FIELDS,
    TEMPLATE_ID,
    annual_leave_quota_business_snapshot,
    annual_leave_quota_summary_fields,
)
from agentbridge.adapters.seeyon_pending_actions import (
    PendingActionContractMismatch,
    PendingActionOutcomeUnknown,
    approve_annual_leave_quota,
    pending_action_profile_for_title,
    preflight_pending_action,
    prepare_annual_leave_quota_approval,
    prepare_standard_collaboration_approval,
)
from tests.support.pending_execution_clock import single_readback_attempt
from tests.test_seeyon_pending_actions import FakeAdapter, FakePage, FakeWorker, _fixture, _inputs


PREPARE = "oa.annual_leave_quota.approval.prepare"
COMMIT = "oa.annual_leave_quota.approve"
TITLE = "(自动发起)【HR】年假剩余额度处理审批单(示例员工 2026-12-11 16:28)"


def snapshot(treatment="本年度剩余年休假顺延至次年3月31日休完"):
    values = {
        "field0001_id": "示例员工",
        "field0007_id": "10.00",
        "field0008_id": "6.16",
        "field0009_id": "3.84",
        "field0005_id": treatment,
        "field0006_id": "",
    }
    return {
        "browse_only": True,
        "fields": [{"id": key, "value": value, "record_id": ""} for key, value in values.items()],
    }


class AnnualLeaveQuotaFrame:
    url = "http://oa.example.test/seeyon/common/cap4/form/index.html"

    def __init__(self, data):
        self.data = data

    def locator(self, selector):
        assert selector == "#field0001_id"
        return SimpleNamespace(count=lambda: 1)

    def evaluate(self, script):
        assert script == ANNUAL_LEAVE_QUOTA_SNAPSHOT_SCRIPT
        return deepcopy(self.data)


class AnnualLeaveQuotaPage(FakePage):
    def __init__(self, fixture, data):
        super().__init__(fixture)
        self.frames = [AnnualLeaveQuotaFrame(data)]
        self.commit_calls = []

    def evaluate(self, script, argument=None):
        if isinstance(argument, dict) and "opinion" in argument:
            self.commit_calls.append({key: deepcopy(value) for key, value in argument.items() if key != "identity"})
        return super().evaluate(script, argument)


@pytest.fixture
def target():
    fixture = _fixture("standard_collaboration")
    fixture["source"]["title"] = TITLE
    fixture["detail"].update(
        title=TITLE,
        fields=[
            {"name": "姓名 示例员工", "value": "先生/女士："},
            {"name": "您好！您在本年度可休年假共", "value": "10.00 天，已休年假 6.16 天，截止目前剩余年假 3.84 天。"},
            {"name": "请选择剩余年休假处理方式", "value": "本年12月31日之前休完 本年度剩余年休假顺延至次年3月31日休完"},
        ],
    )
    fixture["signals"].update(
        node_policy="审核",
        node_policy_name="审核",
        attitude_codes=["agree", "disagree"],
    )
    fixture["signals"]["identity"].update(
        template_id=TEMPLATE_ID,
        form_app_id=FORM_APP_ID,
        form_record_id="annual-leave-record-1",
        body_type="20",
    )
    worker, data = FakeWorker(fixture), snapshot()
    worker.page = AnnualLeaveQuotaPage(fixture, data)
    return fixture, data, worker, FakeAdapter(worker)


def field(data, key):
    return next(item for item in data["fields"] if item["id"] == key)


def prepare(adapter, worker):
    return prepare_annual_leave_quota_approval(adapter, worker, _inputs())


def test_title_routes_only_the_dedicated_annual_leave_quota_contract(target):
    fixture, _, worker, adapter = target
    assert TEMPLATE_ID == "-1530883476682093790"
    assert FORM_APP_ID == "3071393615741076473"
    for title in (TITLE, "【HR】年假剩余额度处理审批单(示例员工 2026-12-11 16:28)"):
        assert pending_action_profile_for_title(title) == {
            "profile": "annual_leave_quota",
            "prepare_capability": PREPARE,
            "commit_capability": COMMIT,
        }
    for title in ("转发：" + TITLE, "【HR】年假额度说明", "【HR】年假剩余额度处理"):
        assert pending_action_profile_for_title(title) is None
    assert pending_action_profile_for_title("普通年假通知")["profile"] == "standard_collaboration"
    assert pending_action_profile_for_title("【HR】请假申请单-示例员工")["profile"] == "leave"
    with pytest.raises(PendingActionContractMismatch):
        prepare_standard_collaboration_approval(adapter, worker, _inputs())
    fixture["source"]["title"] = "【HR】请假申请单-示例员工"
    with pytest.raises(PendingActionContractMismatch):
        prepare(adapter, worker)
    assert worker.page.commit_calls == []


@pytest.mark.parametrize("body_type", ["20", "FORM"])
@pytest.mark.parametrize("treatment", sorted(ALLOWED_TREATMENT_OPTIONS))
def test_prepare_freezes_all_6_fields_and_exposes_review_section(target, body_type, treatment):
    fixture, data, worker, adapter = target
    fixture["signals"]["identity"]["body_type"] = body_type
    field(data, "field0005_id")["value"] = treatment
    worker.page.frames = [AnnualLeaveQuotaFrame(data)]
    assert len(FIELD_LABELS) == 6 and len(MASTER_FIELDS) == 6
    prepared = prepare(adapter, worker)
    plan = prepared["plan"]
    assert plan["action_contract"]["action_kind"] == "approval"
    assert plan["action_contract"]["version"] == "seeyon-annual-leave-quota-approval-v1"
    assert plan["target"]["business_snapshot"] == {"business_fields_browse_only": True, "fields": data["fields"]}
    assert plan["target"]["template_id"] == TEMPLATE_ID
    assert plan["target"]["form_app_id"] == FORM_APP_ID
    assert plan["target"]["form_record_id"] == "annual-leave-record-1"
    assert plan["exact_input"] == {"opinion": "同意"}
    summary = prepared["summary"]["fields"]
    for item in annual_leave_quota_summary_fields(plan["target"]["business_snapshot"]):
        assert item in summary
    for value in ("示例员工", "10.00", "6.16", "3.84", treatment):
        assert any(item["value"] == value for item in summary), value
    review = preflight_pending_action(adapter, worker, {"affair_id": "affair-1"}, "annual_leave_quota")["review"]
    section = next(item for item in review["sections"] if item["id"] == "annual-leave-quota-information")
    assert section["kind"] == "facts"
    assert [f["label"] for f in section["fields"]] == [FIELD_LABELS[k] for k in MASTER_FIELDS]


@pytest.mark.parametrize("mutation", [
    "node_sendoredit",
    "missing_attitude",
    "extra_attitude",
    "bad_body_type",
    "missing_record_id",
    "not_browse_only",
    "missing_field",
    "extra_field",
    "duplicate_field",
    "nonzero_row_record_id",
    "empty_name",
    "bad_arithmetic",
    "zero_total",
    "bad_number_format",
    "unselected_treatment",
    "ambiguous_treatment",
    "unknown_treatment",
])
def test_fail_closed_on_editable_or_invalid_contract(target, mutation):
    fixture, data, worker, adapter = target
    if mutation == "node_sendoredit":
        fixture["signals"].update(node_policy="sendoredit", node_policy_name="发起人填写", attitude_codes=["haveread", "agree", "disagree"])
    elif mutation == "missing_attitude":
        fixture["signals"]["attitude_codes"] = ["agree"]
    elif mutation == "extra_attitude":
        fixture["signals"]["attitude_codes"] = ["haveread", "agree", "disagree"]
    elif mutation == "bad_body_type":
        fixture["signals"]["identity"]["body_type"] = "10"
    elif mutation == "missing_record_id":
        fixture["signals"]["identity"]["form_record_id"] = ""
    elif mutation == "not_browse_only":
        data["browse_only"] = False
    elif mutation == "missing_field":
        data["fields"].pop()
    elif mutation == "extra_field":
        data["fields"].append({"id": "field0099_id", "value": "未知", "record_id": ""})
    elif mutation == "duplicate_field":
        data["fields"].append({"id": "field0001_id", "value": "示例员工", "record_id": ""})
    elif mutation == "nonzero_row_record_id":
        field(data, "field0005_id")["record_id"] = "row-1"
    elif mutation == "empty_name":
        field(data, "field0001_id")["value"] = "  "
    elif mutation == "bad_arithmetic":
        field(data, "field0009_id")["value"] = "3.85"
    elif mutation == "zero_total":
        field(data, "field0007_id")["value"] = "0.00"
        field(data, "field0008_id")["value"] = "0.00"
        field(data, "field0009_id")["value"] = "0.00"
    elif mutation == "bad_number_format":
        field(data, "field0007_id")["value"] = "10.000"
    elif mutation == "unselected_treatment":
        field(data, "field0005_id")["value"] = ""
    elif mutation == "ambiguous_treatment":
        field(data, "field0005_id")["value"] = "__ambiguous__"
    elif mutation == "unknown_treatment":
        field(data, "field0005_id")["value"] = "其他未经核验方式"
    with pytest.raises(PendingActionContractMismatch):
        prepare(adapter, worker)
    assert worker.page.commit_calls == []


def test_material_change_before_commit_stops_without_consuming_authorization(target):
    fixture, data, worker, adapter = target
    plan = prepare(adapter, worker)["plan"]
    field(data, "field0005_id")["value"] = "本年12月31日之前休完"
    boundary = Mock()
    with pytest.raises(PendingActionContractMismatch):
        approve_annual_leave_quota(adapter, worker, plan, enter_commit_boundary=boundary)
    boundary.assert_not_called()
    assert worker.page.commit_calls == []


def test_mock_commit_submits_once_and_verifies_exact_done_identity(target):
    fixture, _, worker, adapter = target
    plan = prepare(adapter, worker)["plan"]
    adapter.list_workflows = Mock(wraps=adapter.list_workflows)
    boundary = Mock()
    result = approve_annual_leave_quota(adapter, worker, plan, enter_commit_boundary=boundary)
    boundary.assert_called_once()
    assert worker.page.commit_calls == [
        {"affair_id": "affair-1", "opinion": "同意", "attitude_code": "agree", "action_kind": "approval"}
    ]
    assert result["workflow_approved"] is True
    assert result["action_kind"] == "approval"
    assert result["workflow_profile"] == "annual_leave_quota"
    assert result["processed_count"] == 1
    assert result["verification"] == {
        "confirmed": True,
        "method": "complete_pending_absence_and_done_identity",
        "reason": "verified",
        "pending_absence_confirmed": True,
        "done_identity_confirmed": True,
    }
    assert adapter.list_workflows.call_args_list == [
        call(worker.readback_worker, collection="pending", arguments={"limit": 100}),
        call(worker.readback_worker, collection="done", arguments={"limit": 1000}),
    ]
    assert result["target"] == {"affair_id": "affair-1", "title": fixture["source"]["title"]}
    assert worker.readback_closed is True


@pytest.mark.parametrize("change,reason", [
    ("partial_pending", "pending_coverage_incomplete"),
    ("still_pending", "still_pending"),
    ("missing_done", "done_affair_not_found"),
    ("duplicate_done", "done_affair_ambiguous"),
    ("done_title", "done_title_mismatch"),
    ("done_affair", "done_affair_not_found"),
    ("summary_id", "done_identity_mismatch"),
    ("process_id", "done_identity_mismatch"),
    ("template_id", "done_identity_mismatch"),
    ("form_app_id", "done_identity_mismatch"),
    ("form_record_id", "done_identity_mismatch"),
])
def test_incomplete_or_wrong_readback_is_unknown_without_second_submission(target, change, reason):
    fixture, _, worker, adapter = target
    plan = prepare(adapter, worker)["plan"]
    pending = {"items": [], "coverage": {"status": "complete", "hasMore": False}}
    done = {"items": [{**fixture["source"], **fixture["signals"]["identity"]}]}
    if change == "partial_pending":
        pending["coverage"]["status"] = "partial"
    elif change == "still_pending":
        pending["items"] = [fixture["source"]]
    elif change == "missing_done":
        done["items"] = []
    elif change == "duplicate_done":
        done["items"].append(deepcopy(done["items"][0]))
    elif change == "done_title":
        done["items"][0]["title"] = "另一条合成年假剩余额度处理审批单"
    elif change == "done_affair":
        done["items"][0]["affair_id"] = "different-affair"
    else:
        done["items"][0][change] = "different-identity"
    adapter.list_workflows = Mock(side_effect=lambda *_args, collection, **_kwargs: pending if collection == "pending" else done)
    boundary = Mock()
    with single_readback_attempt():
        with pytest.raises(PendingActionOutcomeUnknown, match=reason):
            approve_annual_leave_quota(adapter, worker, plan, enter_commit_boundary=boundary)
    boundary.assert_called_once()
    assert len(worker.page.commit_calls) == 1
    assert worker.readback_closed is True


def test_new_permission_does_not_expand_existing_approval_grants(tmp_path):
    from agentbridge.core.business_draft_profiles import BY_PREPARE
    from agentbridge.core.user_grants import CAPABILITY_PERMISSIONS, UserGrants
    from agentbridge.core.write_catalog import capability_required_scopes

    grants = UserGrants(tmp_path / "grants.db")
    existing = ["oa.workflow.read", "oa.leave.approve", "oa.standard_collaboration.approve"]
    grants.save("reader", existing, expected_revision=0, actor="test", reason="Existing permissions only")
    for capability in (PREPARE, COMMIT):
        assert CAPABILITY_PERMISSIONS[capability] == COMMIT
        with pytest.raises(PermissionError):
            grants.require_capability("reader", capability)
        assert capability_required_scopes(capability) == frozenset({"oa:write:approval"})
    assert grants.get("reader")["permissions"] == sorted(existing)
    grants.save("reader", [*existing, COMMIT], expected_revision=1, actor="test", reason="Explicit new permission")
    grants.require_capability("reader", PREPARE)
    grants.require_capability("reader", COMMIT)
    profile = BY_PREPARE[PREPARE]
    assert profile.action_kind == "approval"
    assert profile.review_kind == "annual_leave_quota"
    assert profile.commit == COMMIT


@pytest.mark.browser
def test_offline_cap4_extractor_accepts_browse_and_rejects_sendoredit_radio():
    from playwright.sync_api import sync_playwright

    data = snapshot()
    browse_classes = {
        "field0001_id": ("cap4-people-new is-none", "cap4-people__browse"),
        "field0007_id": ("cap4-number is-none", "cap4-number__browse"),
        "field0008_id": ("cap4-number is-none", "cap4-number__browse"),
        "field0009_id": ("cap4-number is-none", "cap4-number__browse"),
        "field0005_id": ("cap4-radio is-none", "cap4-radio__browse"),
        "field0006_id": ("cap4-flow is-none", "cap4-flow__browse"),
    }
    html = []
    for item in data["fields"]:
        sec_cls, inner_cls = browse_classes[item["id"]]
        if item["id"] == "field0005_id":
            content = "".join(
                '<div class="cap4-radio__item">'
                + ('<div class="cap4-radio-xuanzhong icon CAP cap-icon-danxuan-xuanzhong"></div>'
                   if choice == item["value"] else '<div class="icon CAP cap-icon-danxuan-moren"></div>')
                + f'<div class="cap4-radio__text">{escape(choice)}</div></div>'
                for choice in ("本年12月31日之前休完", "本年度剩余年休假顺延至次年3月31日休完")
            )
        else:
            content = escape(item["value"])
        html.append(
            f'<div id="{item["id"]}"><section class="{sec_cls}">'
            f'<div class="field-content-wrapper"><div class="{inner_cls}">{content}</div></div>'
            f'</section></div>'
        )

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.set_content("".join(html))
            page.evaluate(
                "() => { for (const s of document.querySelectorAll('section')) s.__vue__ = {$props: {data: {auth: 'browse'}}}; }"
            )
            extracted = page.evaluate(ANNUAL_LEAVE_QUOTA_SNAPSHOT_SCRIPT)
            assert extracted == data
            assert annual_leave_quota_business_snapshot(SimpleNamespace(frames=[AnnualLeaveQuotaFrame(extracted)])) == {
                "business_fields_browse_only": True,
                "fields": data["fields"],
            }

            # Simulate the real sendoredit CAP4 radio node: still has is-none and no <input>,
            # but has is-must, .cap4-radio__cnt.field-content, and Vue data.auth === 'edit'.
            page.evaluate(
                """() => {
                  const sec = document.querySelector('#field0005_id > section');
                  sec.className = 'cap4-radio is-none is-must';
                  sec.__vue__.$props.data.auth = 'edit';
                  const inner = sec.querySelector('.field-content-wrapper > div');
                  inner.className = 'cap4-radio__cnt field-content';
                }"""
            )
            editable_extracted = page.evaluate(ANNUAL_LEAVE_QUOTA_SNAPSHOT_SCRIPT)
            assert editable_extracted["browse_only"] is False
            with pytest.raises(ValueError):
                annual_leave_quota_business_snapshot(SimpleNamespace(frames=[AnnualLeaveQuotaFrame(editable_extracted)]))
        finally:
            browser.close()
