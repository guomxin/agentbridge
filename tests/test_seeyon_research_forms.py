"""Isolated R&D forms. The rows and people below are synthetic."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentbridge.adapters import seeyon_pending_actions as actions
from agentbridge.adapters.seeyon_pending_batch import pending_workflow
from agentbridge.adapters.seeyon_research_forms import FORMS, ROWS, RESEARCH_SNAPSHOT_SCRIPT
from tests.support.pending_execution_clock import single_readback_attempt
from tests.test_seeyon_pending_actions import FakeAdapter, FakeWorker, _fixture, _inputs


CASES = {
    "research_project": ("【研发】研发项目立项书-合成示例", "3848631999319592188", "7935401510799270433",
                         "approve", "审批"),
    "config_library": ("【研发】配置库申请单(合成申请人-示例)", "2799031709043477377", "-2244179114085627917",
                       "研发审核", "研发审核"),
}


class ResearchFrame:
    url = "https://oa.example.test/seeyon/common/cap4/form/index.html"

    def __init__(self, data):
        self.data = data

    def locator(self, selector):
        assert selector == "#field0001_id"
        return SimpleNamespace(count=lambda: 1)

    def evaluate(self, script):
        assert script == RESEARCH_SNAPSHOT_SCRIPT
        return deepcopy(self.data)


def research_case(profile):
    title, template, form, node, name = CASES[profile]
    values = {
        "申请人": "合成申请人", "部门": "示例研发部", "所属部门": "示例研发部", "工号": "000001",
        "填写日期": "2026-10-13", "申请时间": "2026-10-14", "研发项目名称": "合成示例",
        "研发项目编号": "RD-001", "研发项目经理": "合成项目经理", "预估研发项目工时": "160.00",
        "研发立项类型": "产品类", "研发项目类型": "Scrum型", "研发项目立项时间": "2026-10-12",
        "研发项目开始时间": "2026-10-15", "研发项目计划完成时间": "2027-01-15",
        "研发项目任务": "分两期实现示例模块，保留验收记录。", "是否归档到资本化": "是",
        "是否新建配置库": "否", "配置库地址": "示例配置库", "产品名称": "合成示例", "产品编号": "P-001",
        "产品版本号": "1.0", "产品类型": "软件产品", "产品经理": "合成产品经理", "相关业务部门": "示例业务部",
        "配置库类型": "产品配置库", "产品库属性": "新建", "开发组长": "合成组长",
        "开发组员": "合成组员甲、合成组员乙", "负责子系统名称": "示例子系统",
    }
    if profile == "config_library":
        for key in ("研发项目名称", "研发项目编号", "研发项目经理", "配置库地址"):
            values[key] = ""
    fields = []
    for key, (label, kind) in FORMS[profile].items():
        fields.append({"id": key, "kind": kind, "label": label, "value": values.get(label, ""),
                       "record_id": "12345" if key in ROWS[profile] else "",
                       "reference": "99199" if values.get(label) else ""})
    fixture = _fixture("standard_collaboration")
    fixture["profile"] = profile
    fixture["source"].update(title=title, category="协同")
    fixture["detail"].update(title=title, fields=[{"name": k, "value": v} for k, v in values.items()
        if k in actions._PROFILES[profile]["required_fields"]])
    fixture["signals"].update(node_policy=node, node_policy_name=name)
    fixture["signals"]["identity"].update(template_id=template, form_app_id=form,
                                          form_record_id="synthetic-record", body_type="20")
    return fixture, {"browse_only": True, "fields": fields, "files": [], "archive_label": ""}


@pytest.fixture(params=CASES)
def case(request):
    key = request.param
    fixture, data = research_case(key)
    worker = FakeWorker(fixture)
    worker.page.frames = [ResearchFrame(data)]
    return (key, fixture, data, worker, FakeAdapter(worker), getattr(actions, f"prepare_{key}_approval"),
            getattr(actions, f"approve_{key}"))


def test_same_name_product_and_project_and_config_route_separately(case):
    key, fixture, _, worker, adapter, *_ = case
    item = fixture["source"]
    assert pending_workflow(item) == key
    assert pending_workflow(dict(item, category="公文")) is None
    assert pending_workflow(dict(item, title="转发：" + item["title"])) is None
    assert pending_workflow(dict(item, title="【研发】产品立项审批单-合成示例")) == "product_initiation"
    for wrong in (actions.prepare_standard_collaboration_approval, actions.prepare_product_initiation_approval):
        with pytest.raises(actions.PendingActionContractMismatch):
            wrong(adapter, worker, _inputs())
    assert worker.page.commit_payload is None


@pytest.mark.parametrize("change", [
    "editable", "extra_frame", "wrong_label", "unknown", "duplicate", "missing", "record", "reference",
    "wrong_kind", "template_id", "form_app_id", "form_record_id", "body_type", "node_policy",
    "node_policy_name", "attitude_codes", "affair_matches", "bad_date", "unselected", "branch", "missing_value",
])
def test_reject_inconsistent_form_before_authorization(case, change):
    key, fixture, data, worker, adapter, prepare, _ = case
    signals, fields = fixture["signals"], data["fields"]
    if change in signals["identity"]:
        signals["identity"][change] = ""
    elif change in signals:
        signals[change] = {"node_policy": "inform", "node_policy_name": "知会",
                           "attitude_codes": ["agree"], "affair_matches": False}[change]
    elif change == "editable":
        data["browse_only"] = False
    elif change == "extra_frame":
        worker.page.frames.append(ResearchFrame(data))
    elif change == "wrong_label":
        fields[0]["label"] = "替换"
    elif change == "unknown":
        fields[-1]["id"] = "field9999_id"
    elif change == "duplicate":
        fields.append(deepcopy(fields[0]))
    elif change == "missing":
        fields.pop()
    elif change == "record":
        next(f for f in fields if f["record_id"])["record_id"] = "999"
    elif change == "reference":
        fields[0]["reference"] = ""
    elif change == "wrong_kind":
        fields[0]["kind"] = "text"
    elif change == "bad_date":
        fields[3]["value"] = "2026-02-29"
    elif change == "unselected":
        next(f for f in fields if f["kind"] == "radio")["value"] = ""
    elif change == "branch":
        next(f for f in fields if f["label"] in {"研发立项类型", "配置库类型"})["value"] = "其他"
    elif change == "missing_value":
        label = "研发项目任务" if key == "research_project" else "负责子系统名称"
        next(f for f in fields if f["label"] == label)["value"] = ""
    with pytest.raises(actions.PendingActionContractMismatch):
        prepare(adapter, worker, _inputs())
    assert worker.page.commit_payload is None


@pytest.mark.parametrize("change", ["display", "person", "row"])
def test_recheck_precedes_consumption(case, change):
    key, _, data, worker, adapter, prepare, commit = case
    plan = prepare(adapter, worker, _inputs())["plan"]
    if change == "display":
        label = "研发项目任务" if key == "research_project" else "开发组员"
        next(f for f in data["fields"] if f["label"] == label)["value"] += "变更"
    elif change == "person":
        data["fields"][0]["reference"] = "9090"
    else:
        for field in data["fields"]:
            if field["record_id"]:
                field["record_id"] = "3333"
    boundary = Mock()
    with pytest.raises(actions.PendingActionContractMismatch, match="business_snapshot"):
        commit(adapter, worker, plan, enter_commit_boundary=boundary)
    boundary.assert_not_called()
    assert worker.page.commit_payload is None


@pytest.mark.parametrize("wrong_done", [False, True])
def test_card_and_one_authorized_submission_require_exact_done(case, wrong_done):
    key, fixture, data, worker, adapter, prepare, commit = case
    review = actions.preflight_pending_action(adapter, worker, _inputs(), key)
    prepared = prepare(adapter, worker, _inputs())
    assert review["review_fingerprint"] == prepared["plan"]["target"]["review_fingerprint"]
    for card in [review["review"], prepared["summary"]]:
        master, table = card["sections"][:2]
        assert len(master["fields"]) + len(table["columns"]) == len(data["fields"])
        assert len(table["rows"]) == 1 and "99199" not in str(card)
        if key == "config_library":
            assert "合成组员甲" in table["rows"][0]["cells"]["field0019_id"]
    boundary = Mock()
    worker.page.evaluate = Mock(wraps=worker.page.evaluate)
    if wrong_done:
        done = {**fixture["source"], **fixture["signals"]["identity"], "form_record_id": "wrong"}
        adapter.list_workflows = Mock(side_effect=[
            {"items": [], "coverage": {"status": "complete", "hasMore": False}}, {"items": [done]}])
        with single_readback_attempt(), pytest.raises(actions.PendingActionOutcomeUnknown):
            commit(adapter, worker, prepared["plan"], enter_commit_boundary=boundary)
    else:
        result = commit(adapter, worker, prepared["plan"], enter_commit_boundary=boundary)
        assert result["workflow_profile"] == key and result["workflow_approved"]
        assert result["verification"]["done_identity_confirmed"] and result["verification"]["pending_absence_confirmed"]
    boundary.assert_called_once()
    submits = [c.args[1] for c in worker.page.evaluate.call_args_list
               if len(c.args) == 2 and isinstance(c.args[1], dict) and "opinion" in c.args[1]]
    assert len(submits) == 1 and submits[0]["attitude_code"] == "agree"


@pytest.mark.parametrize("title", [
    "【研发】研发项目立项书-", "【研发】配置库申请单()", "【研发】配置库申请单(未闭合", "配置库申请单",
])
def test_incomplete_titles_never_fall_back_to_ordinary_collaboration(title):
    assert pending_workflow({"title": title, "category": "协同"}) is None


@pytest.mark.parametrize("name", ["效能数据", "周报发送流程", "补签申请单"])
def test_project_name_cannot_override_the_form_type(name):
    assert pending_workflow({"title": "【研发】研发项目立项书-" + name}) == "research_project"
    assert pending_workflow({"title": "【研发】配置库申请单(" + name + ")"}) == "config_library"


def test_detail_rows_remain_distinct_and_ordered(case):
    key, _, data, worker, adapter, prepare, _ = case
    row = [dict(f, record_id="22222") for f in data["fields"] if f["record_id"]]
    row[0]["value"] = "另一组"
    data["fields"].extend(row)
    table = prepare(adapter, worker, _inputs())["summary"]["sections"][1]
    assert [r["id"] for r in table["rows"]] == ["12345", "22222"]
    assert table["rows"][1]["cells"][ROWS[key][0]] == "另一组"


def test_research_title_must_bind_the_project_on_the_form():
    fixture, data = research_case("research_project")
    worker = FakeWorker(fixture)
    worker.page.frames = [ResearchFrame(data)]
    next(f for f in data["fields"] if f["label"] == "研发项目名称")["value"] = "另一项目"
    with pytest.raises(actions.PendingActionContractMismatch, match="project title"):
        actions.prepare_research_project_approval(FakeAdapter(worker), worker, _inputs())
    assert worker.page.commit_payload is None


def test_project_files_are_displayed_and_replacing_a_file_invalidates_approval():
    fixture, data = research_case("research_project")
    data.update(archive_label="批量下载", files=[{"id": "77889911", "name": "计划.pdf", "size": "340"},
                                             {"id": "77889912", "name": "安排.xlsx", "size": "220"}])
    fixture["detail"]["attachments"] = [{"name": "批量下载"}, {"name": "补充.pdf"}]
    next(f for f in data["fields"] if f["kind"] == "attach")["value"] = "计划.pdf\n安排.xlsx"
    worker = FakeWorker(fixture)
    worker.page.frames = [ResearchFrame(data)]
    adapter = FakeAdapter(worker)
    prepared = actions.prepare_research_project_approval(adapter, worker, _inputs())
    summary = prepared["summary"]
    assert summary["attachments"] == [{"name": n} for n in ("计划.pdf", "安排.xlsx", "补充.pdf")]
    assert {"label": "附件数量", "value": "3"} in summary["fields"]
    assert all(f["id"] not in str(summary) for f in data["files"])
    data["files"][0]["id"] = "77889919"
    boundary = Mock()
    with pytest.raises(actions.PendingActionContractMismatch, match="business_snapshot"):
        actions.approve_research_project(adapter, worker, prepared["plan"], enter_commit_boundary=boundary)
    boundary.assert_not_called()
    assert worker.page.commit_payload is None
