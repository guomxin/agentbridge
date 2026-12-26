"""Synthetic R&D product initiation forms. No OA business data or file links."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentbridge.adapters.seeyon_pending_actions import (
    PendingActionContractMismatch,
    PendingActionOutcomeUnknown,
    approve_product_initiation,
    pending_action_profile_for_title,
    preflight_pending_action,
    prepare_product_initiation_approval,
    prepare_standard_collaboration_approval,
)
from agentbridge.adapters.seeyon_product_initiation import (
    FIELD_LABELS, FORM_APP_ID, PRODUCT_INITIATION_SNAPSHOT_SCRIPT, TEMPLATE_ID,
)
from tests.support.pending_execution_clock import single_readback_attempt
from tests.test_seeyon_pending_actions import FakeAdapter, FakeWorker, _fixture, _inputs

PREPARE = "oa.product_initiation.approval.prepare"
COMMIT = "oa.product_initiation.approve"
TITLE = "【研发】产品立项审批单-合成申请人-示例产品"


def snapshot():
    files = [{"id": "10101", "name": "示例立项申请.docx", "size": "10000"},
             {"id": "10102", "name": "示例需求说明.docx", "size": "20000"}]
    values = [
        "合成申请人", "001234", "合成研发部", "2026-12-26", "示例产品", "", "新产品立项",
        "", "软件产品", "合成产品经理", "合成业务一部、合成业务二部",
        "\n".join(item["name"] for item in files), "已提交立项申请",
    ]
    return {"browse_only": True, "files": files, "archive_label": "批量下载", "fields": [
        {"id": key, "label": label, "value": value, "record_id": ""}
        for (key, label), value in zip(FIELD_LABELS.items(), values, strict=True)
    ]}


class ProductInitiationFrame:
    url = "http://oa.example.test/seeyon/common/cap4/form/index.html"

    def __init__(self, data):
        self.data = data

    def locator(self, selector):
        assert selector == "#field0007_id"
        return SimpleNamespace(count=lambda: 1)

    def evaluate(self, script):
        assert script == PRODUCT_INITIATION_SNAPSHOT_SCRIPT
        return deepcopy(self.data)


def product_initiation_case():
    fixture, data = _fixture("standard_collaboration"), snapshot()
    fixture["profile"] = "product_initiation"
    fixture["source"].update(title=TITLE, sender="合成申请人", date="2026-12-27", category="协同")
    fixture["detail"].update(
        title=TITLE,
        fields=[{"name": field["label"], "value": field["value"]} for field in data["fields"]
                if field["label"] in {"姓名", "产品名称", "产品编号", "相关业务部门", "立项材料"}],
        attachments=[{"name": "批量下载"}],
    )
    fixture["signals"]["identity"].update(
        template_id="-5205660234856511701", form_app_id="-7797029173171305155",
        form_record_id="product-record-1", body_type="20",
    )
    return fixture, data


@pytest.fixture
def target():
    fixture, data = product_initiation_case()
    worker = FakeWorker(fixture)
    worker.page.frames = [ProductInitiationFrame(data)]
    return fixture, data, worker, FakeAdapter(worker)


def test_only_exact_product_title_routes_to_this_form(target):
    fixture, _, worker, adapter = target
    assert pending_action_profile_for_title(TITLE) == {
        "profile": "product_initiation", "prepare_capability": PREPARE, "commit_capability": COMMIT}
    for title in ("转发：" + TITLE, "产品审批单", "【研发】产品立项审批单", "【其他】产品立项审批单-示例"):
        assert pending_action_profile_for_title(title) is None
    with pytest.raises(PendingActionContractMismatch):
        prepare_standard_collaboration_approval(adapter, worker, _inputs())
    fixture["source"]["title"] = "产品审批单"
    with pytest.raises(PendingActionContractMismatch):
        prepare_product_initiation_approval(adapter, worker, _inputs())
    assert worker.page.commit_payload is None


def test_review_and_authorization_freeze_each_file_instead_of_counting_the_archive(target):
    fixture, data, worker, adapter = target
    assert FORM_APP_ID == "-7797029173171305155" and TEMPLATE_ID == "-5205660234856511701"
    # An empty code cell may be absent in the generic HTML table extraction.
    fixture["detail"]["fields"] = [item for item in fixture["detail"]["fields"] if item["name"] != "产品编号"]
    review = preflight_pending_action(adapter, worker, {"affair_id": "affair-1"}, "product_initiation")
    prepared = prepare_product_initiation_approval(adapter, worker, _inputs())
    plan = prepared["plan"]
    assert plan["target"]["review_fingerprint"] == review["review_fingerprint"]
    assert plan["action_contract"]["version"] == "seeyon-product-initiation-approval-v1"
    assert plan["target"]["business_snapshot"]["files"] == data["files"]
    assert plan["exact_input"] == {"opinion": "同意"}
    for card in (review["review"], prepared["summary"]):
        section = next(x for x in card["sections"] if x["id"] == "product-initiation-information")
        fields = {f["label"]: f["value"] for f in section["fields"]}
        assert len(fields) == 13
        assert fields["财务编号"] == fields["产品编号"] == ""
        assert fields["申请日期"] == "2026-12-26"
        assert fields["产品名称"] == "示例产品" and fields["产品经理"] == "合成产品经理"
        assert fields["立项材料"].splitlines() == [item["name"] for item in data["files"]]
        assert card["attachments"] == [{"name": item["name"]} for item in data["files"]]
        assert {"label": "附件数量", "value": "2"} in card["fields"]
        assert all(item["id"] not in str(card) for item in data["files"])
    assert worker.page.commit_payload is None


def test_separate_workflow_attachments_are_not_lost_when_expanding_the_group(target):
    fixture, _, worker, adapter = target
    extra = {"name": "另附说明.pdf"}
    fixture["detail"]["attachments"].append(extra)
    card = prepare_product_initiation_approval(adapter, worker, _inputs())["summary"]
    assert len(card["attachments"]) == 3 and extra in card["attachments"]
    assert {"label": "附件数量", "value": "3"} in card["fields"]
    assert fixture["detail"]["attachments"] == [{"name": "批量下载"}, extra]


@pytest.mark.parametrize("mutation", [
    "template_id", "form_app_id", "form_record_id", "body_type", "node_policy", "node_policy_name",
    "attitude_codes", "affair_matches", "editable", "extra_frame", "missing_field", "duplicate",
    "wrong_label", "unknown", "row", "blank_manager", "invalid_date", "missing_files", "duplicate_file",
    "file_name", "file_size", "file_identity", "missing_group", "incomplete_detail",
])
def test_wrong_form_node_editable_or_incomplete_materials_cannot_be_prepared(target, mutation):
    fixture, data, worker, adapter = target
    signals, fields = fixture["signals"], data["fields"]
    if mutation in signals["identity"]:
        signals["identity"][mutation] = ""
    elif mutation in signals:
        signals[mutation] = {"node_policy": "inform", "node_policy_name": "知会",
                             "attitude_codes": ["agree"], "affair_matches": False}[mutation]
    elif mutation == "editable":
        data["browse_only"] = False
    elif mutation == "extra_frame":
        worker.page.frames.append(ProductInitiationFrame(data))
    elif mutation == "missing_field":
        fields.pop(7)  # Blank code allowed, missing control forbidden.
    elif mutation == "duplicate":
        fields[1] = fields[0]
    elif mutation == "wrong_label":
        fields[4]["label"] = "其他名称"
    elif mutation == "unknown":
        fields[-1]["id"] = "field9999_id"
    elif mutation == "row":
        fields[1]["record_id"] = "different-row"
    elif mutation == "blank_manager":
        fields[9]["value"] = " "
    elif mutation == "invalid_date":
        fields[3]["value"] = "2026-02-29"
    elif mutation == "missing_files":
        data["files"].clear()
    elif mutation == "missing_group":
        data["archive_label"] = ""
    elif mutation == "duplicate_file":
        data["files"][1]["id"] = data["files"][0]["id"]
    elif mutation == "file_name":
        data["files"][0]["name"] = "其他材料.pdf"
    elif mutation == "file_size":
        data["files"][0]["size"] = "0"
    elif mutation == "file_identity":
        data["files"][0]["id"] = "missing"
    elif mutation == "incomplete_detail":
        fixture["detail"]["_trusted_materials"] = {"truncated": True}
    with pytest.raises(PendingActionContractMismatch):
        prepare_product_initiation_approval(adapter, worker, _inputs())
    assert worker.page.commit_payload is None


@pytest.mark.parametrize("change", ["product", "file_identity", "file_size", "prior_opinion"])
def test_change_before_commit_stops_before_authorization_consumption(target, change):
    _, data, worker, adapter = target
    plan = prepare_product_initiation_approval(adapter, worker, _inputs())["plan"]
    if change == "file_identity":
        data["files"][0]["id"] = "90909"  # Same name and size, different underlying file.
    elif change == "file_size":
        data["files"][0]["size"] = "12345"
    else:
        data["fields"][4 if change == "product" else -1]["value"] += "已变更"
    boundary = Mock()
    with pytest.raises(PendingActionContractMismatch, match="business_snapshot"):
        approve_product_initiation(adapter, worker, plan, enter_commit_boundary=boundary)
    boundary.assert_not_called()
    assert worker.page.commit_payload is None


@pytest.mark.parametrize("wrong_record", [False, True])
def test_one_agree_submission_requires_exact_done_identity_and_never_replays(target, wrong_record):
    fixture, _, worker, adapter = target
    plan = prepare_product_initiation_approval(adapter, worker, _inputs())["plan"]
    boundary = Mock()
    worker.page.evaluate = Mock(wraps=worker.page.evaluate)
    if wrong_record:
        done = {**fixture["source"], **fixture["signals"]["identity"], "form_record_id": "another-product"}
        adapter.list_workflows = Mock(side_effect=[
            {"items": [], "coverage": {"status": "complete", "hasMore": False}}, {"items": [done]}])
        with single_readback_attempt(), pytest.raises(PendingActionOutcomeUnknown, match="done_identity_mismatch"):
            approve_product_initiation(adapter, worker, plan, enter_commit_boundary=boundary)
    else:
        outcome = approve_product_initiation(adapter, worker, plan, enter_commit_boundary=boundary)
        assert outcome["workflow_profile"] == "product_initiation"
        assert outcome["workflow_approved"] and outcome["processed_count"] == 1
        assert outcome["verification"]["pending_absence_confirmed"]
        assert outcome["verification"]["done_identity_confirmed"]
    boundary.assert_called_once()
    submissions = [call.args[1] for call in worker.page.evaluate.call_args_list
                   if len(call.args) == 2 and isinstance(call.args[1], dict) and "opinion" in call.args[1]]
    assert len(submissions) == 1
    assert submissions[0]["attitude_code"] == "agree" and submissions[0]["opinion"] == "同意"
    assert submissions[0]["affair_id"] == "affair-1"
    assert worker.readback_closed
