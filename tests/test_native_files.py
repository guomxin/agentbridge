"""B03 / E04 / F01. Central file generation using synthetic scans and CSV rows."""
import json
import time
from unittest.mock import patch
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_files as files
from agentbridge.core.conversation_tool_files import ADDRESS, MANY, ONE, REPORT
from tests.support.native_display import direct
from tests.support.native_tool_scenarios import OWNER, grant_permissions, mark_rendered, workspace
from tests.test_native_tool_protocol import Host
from tests.support.native_actions import confirm
from tests.support.web_items import present, post


def _choose(client, call):
    proposal, = client.call(call)
    assert proposal["status"] == "confirmation_required"
    client.finish("请核对文件版本。")
    first, second = present(client.service, OWNER)
    assert first[0]["summary"] != second[0]["summary"]
    assert post(client.service, OWNER, first[1], decision="reject")["state"] == "rejected"
    _, second = present(client.service, OWNER)
    return post(client.service, OWNER, second[1], decision="confirm")["result"]

CERT = "oa_certificate_search"
SETTINGS = dict(oa=True, smartlight=True, files=True)
ALARM = dict(report_type="alarm_analysis", last_days=3)
PERSON = dict(source="person_search", query="王")
TITLE = "合成设备证书V1.0"


@pytest.fixture
def client(tmp_path, monkeypatch):
    with workspace(tmp_path) as lab:
        host = Host(lab, monkeypatch)
        host.sessions = {}
        for system in ("oa", "smartlight"):
            session = host.service.sessions.get_or_create(
                user_subject=OWNER, system_id=system, expected_principal_ref=OWNER)
            host.sessions[system] = host.service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
        monkeypatch.setenv(catalog.ROUTES, json.dumps([{**host.rule, **SETTINGS}]))
        yield host


def _names(client, **flags):
    return {t["name"]: t["parameters"]["properties"] for t in files.definitions(
        client.service, OWNER, client.token, {**client.rule, **SETTINGS, **flags})}


def _deny(client, *calls):
    client.check()
    assert not client.op("toolStep", **client.batch(*calls))["allowed"]


def _search_result(client, *titles):
    items = [dict(title=title, filename=title + ".pdf", document_type="patent_certificate",
                  _download_reference=dict(resource_id=str(i), filename=title + ".pdf"))
             for i, title in enumerate(titles)]
    raw = client.service._materialize_document_downloads(session=client.sessions["oa"], result=dict(items=items))
    with patch.object(client.service, "invoke", return_value=dict(status="succeeded", result=raw)):
        result, = client.call((CERT, dict(names=list(dict.fromkeys(titles)))))
    assert all(item["download_id"] not in str(client.reply) for item in raw["items"])
    return result


def _search(client, *titles):
    return [i["candidateRef"] for i in _search_result(client, *titles)["result"]["items"]]


def _fetch(records):
    return [dict(content_type="application/pdf", body=b"%PDF-1.7\nfixture-body") for _ in records]


def _report(client, **kwargs):
    args = kwargs["arguments"]
    oa = "source" in args
    materialize = (client.service._materialize_addressbook_report if oa
                   else client.service._materialize_smartlight_report)
    report = dict(reportType=args.get("source", args.get("report_type")),
                  columns=[dict(key="name", label="姓名")], rows=[dict(name="fixture-body")],
                  metadata=dict(truncated=True))
    result = materialize(session=client.sessions["oa" if oa else "smartlight"], arguments=args,
                         report=report, task_id=None)
    return dict(status="succeeded", result=result)


def test_file_discovery_matches_export_dependencies(client):
    assert _names(client).keys() == files.KEYS == catalog.FILE_KEYS
    assert not _names(client, files=False)
    assert _names(client, oa=False).keys() == {REPORT}
    for grants in (["oa.certificate.read", "smartlight.alarm.read", "oa.addressbook.read"],
                   ["oa.certificate.download", "smartlight.report.export", "oa.addressbook.export"]):
        grant_permissions(client.service.user_grants, OWNER, grants)
        assert not _names(client)
    grant_permissions(client.service.user_grants, OWNER, ["oa.addressbook.private.read", "oa.addressbook.export",
                                                         "smartlight.energy.read", "smartlight.report.export"])
    tools = _names(client)
    assert tools[ADDRESS]["source"]["enum"] == ["group_members", "private_contacts"]
    assert tools[ADDRESS]["group_type"]["enum"] == ["private"]
    assert tools[REPORT]["report_type"]["enum"] == ["energy_records", "energy_analysis"]
    prompt = "导出最近三天的照明告警"
    client.open(prompt)
    with patch.object(client.service, "invoke") as invoke:
        _deny(client, (REPORT, ALARM))
        invoke.assert_not_called()


@pytest.mark.parametrize("key,args", [
    (MANY, dict(candidateRefs=[])), (MANY, dict(candidateRefs=[uuid4().hex for _ in range(21)])),
    (MANY, dict(candidateRefs=["a"*32]*2)), (ONE, dict(download_id="a"*32)),
    (ONE, dict(candidateRef="b"*32, task_id="other")),
    (ADDRESS, dict(source="person_search")), (ADDRESS, dict(PERSON, limit=501)),
    (ADDRESS, dict(source="department_members", department_id="123")),
    (ADDRESS, dict(source="private_contacts", group_type="project")),
    (REPORT, dict(report_type="asset_inventory")), (REPORT, dict(ALARM, device_id="10")),
    (REPORT, dict(report_type="inspection_progress")), (REPORT, dict(ALARM, start_date="2026-01-01")),
])
def test_file_schemas_closed_and_bounded(key, args):
    with pytest.raises(ValueError):
        files.validate(key, args)


@pytest.mark.parametrize("prompt,tool", [
    ("只查最近三天的照明告警，不要导出", (REPORT, ALARM)),
    ("导出最近五天的照明告警", (REPORT, ALARM)),
    ("请导出照明配电柜清单", (REPORT, dict(report_type="asset_inventory", asset_type="rtu"))),
    ("请导出照明配电柜与灯杆清单", (REPORT, dict(report_type="asset_inventory", asset_type="lamppost"))),
    ("请导出照明终端告警", (REPORT, dict(report_type="asset_inventory", asset_type="rtu"))),
    ("导出单灯告警", (REPORT, dict(report_type="alarm_analysis"))),
    ("导出支路漏电报告", (REPORT, dict(report_type="leakage_analysis"))),
    ("导出通讯录里姓名包含李的人员", (ADDRESS, PERSON)),
    ("能否导出通讯录里姓名包含王的人员？", (ADDRESS, PERSON)),
    ("请翻译“导出通讯录姓名包含王的人员”", (ADDRESS, PERSON)),
    ("明天再考虑导出通讯录里姓名包含王的人员", (ADDRESS, PERSON)),
    ("请解释导出通讯录里姓名包含王的人员", (ADDRESS, PERSON)),
    ("导出私人通讯录姓王的人员", (ADDRESS, PERSON)),
])
def test_unclear_or_changed_export_target_never_executes(client, prompt, tool):
    client.open(prompt)
    with patch.object(client.service, "invoke") as invoke:
        denied, = client.call(tool)
        assert denied["status"] == "confirmation_required"
        invoke.assert_not_called()


@pytest.mark.parametrize("key,args,prompt", [
    (ADDRESS, dict(PERSON, limit=500), "请导出 OA 通讯录中姓名包含王的人员"),
    (REPORT, ALARM, "请导出最近三天的照明告警"),
    (REPORT, dict(report_type="asset_inventory", asset_type="rtu"), "请导出照明 RTU 资产清单"),
    (REPORT, dict(report_type="asset_inventory", asset_type="cabinet"), "请导出智慧照明配电柜清单为 CSV"),
    (REPORT, dict(report_type="asset_inventory", asset_type="lamppost"), "请导出智慧照明灯柱清单为 CSV"),
    (REPORT, dict(report_type="asset_inventory", asset_type="rtu"), "请导出智慧照明终端清单为 CSV"),
    (REPORT, dict(report_type="maintenance_records"), "请导出智慧照明检修记录为 CSV"),
])
def test_export_uses_real_bounded_csv_and_never_repeats(client, key, args, prompt):
    client.open(prompt)
    with patch.object(client.service, "invoke", side_effect=lambda **kw: _report(client, **kw)) as invoke:
        _deny(client, (catalog.PROFILE, {}), (key, args))
        invoke.assert_not_called()
        output = confirm(client, (key, args))
        assert output["status"] == "succeeded"
        details = output["result"]
        assert details["delivery"] == "pending" and details["fileCount"] == 1
        assert details["rowCount"] == 1 and details["truncated"] is True
        assert len(client.rows("SELECT * FROM conversation_effects")) == 1
        assert invoke.call_count == 1 and invoke.call_args.kwargs["arguments"] == args
        assert invoke.call_args.kwargs["idempotency_key"]
        assert all(k not in str(client.reply) for k in ("fixture-body", "mediaUrl", "downloadId", "/download/"))


def test_bound_department_and_group_refs(client):
    client.open("导出 OA 研发部成员名单")
    with patch.object(client.service, "invoke", return_value=dict(
            status="succeeded", result={"items": [dict(name="研发部", department_id="1234")]})):
        tree, = client.call(("oa_addressbook_organization_tree", {}))
    ref = tree["result"]["items"][0]["departmentRef"]
    with patch.object(client.service, "invoke", side_effect=lambda **kw: _report(client, **kw)) as invoke:
        _deny(client, (ADDRESS, dict(source="group_members", group_type="system", groupRef=ref)))
        _deny(client, (ADDRESS, dict(source="department_members", departmentRef=uuid4().hex)))
        invoke.assert_not_called()
        output = confirm(client, (ADDRESS, dict(source="department_members", departmentRef=ref)))
        assert output["status"] == "succeeded"
        assert invoke.call_args.kwargs["arguments"] == dict(source="department_members", department_id="1234")


@pytest.mark.parametrize("count,has_failure", [(1, False), (20, False), (20, True)])
def test_one_to_twenty_scans_with_partial_result_and_no_duplicate_fetch(client, count, has_failure):
    titles = [f"合成专利第{i:02}号" for i in range(count)]
    client.open("请下载 OA 证照" + "、".join(titles))
    refs = _search(client, *titles)

    def partial(records):
        payload = _fetch(records)
        if has_failure:
            payload[3] = ValueError("private error")
        return payload

    with patch.object(client.service, "fetch_document_downloads", side_effect=partial) as fetch:
        args = dict(candidateRefs=refs)
        _deny(client, (MANY, args), (CERT, dict(name=titles[0])))
        _deny(client, (MANY, dict(candidateRefs=[*refs[:-1], uuid4().hex])))
        fetch.assert_not_called()
        output = confirm(client, (MANY, args))
        details = output["result"]
        assert details["fileCount"] == count - int(has_failure)
        assert details["failedCount"] == int(has_failure)
        assert output["status"] == ("partial" if has_failure else "succeeded")
        failed = [item["candidateRef"] for item in details["items"] if not item["prepared"]]
        assert failed == (refs[3:4] if has_failure else [])
        assert len(client.rows("SELECT * FROM conversation_actions WHERE kind='file'")) == count - int(has_failure)
        assert fetch.call_count == 1
        assert all(k not in str(client.reply) for k in ("private error", "fixture-body", "mediaUrl", "/download/"))


def test_explicit_version_and_shown_candidate_on_followup(client):
    client.open("查一下 OA 证照合成设备证书")
    first, second = _search(client, TITLE, "合成设备证书V10.0")
    client.finish("可见合成设备证书V10.0 和合成设备证书V1.0。")
    mark_rendered(client)
    reply = client.open("请下载 OA 证照合成设备证书V10.0")
    assert first in str(reply) and second in str(reply)
    with patch.object(client.service, "fetch_document_downloads", side_effect=_fetch) as fetch:
        wrong, = client.call((ONE, {"candidateRef": first}))
        assert wrong["status"] == "confirmation_required"
        fetch.assert_not_called()
        good = _choose(client, (ONE, {"candidateRef": second}))
        assert good["result"]["fileCount"] == 1
        assert fetch.call_args.args[0][0]["filename"] == "合成设备证书V10.0.pdf"
        assert "fixture-body" not in str(client.reply)


def test_restored_reference_expires_during_followup(client, monkeypatch):
    monkeypatch.setattr("agentbridge.core.conversation_tool_resume.LIFETIME", 5)
    client.open("查一下 OA 证照合成设备证书")
    ref, = _search(client, TITLE)
    client.finish("可见" + TITLE + "。")
    mark_rendered(client)
    assert ref in client.open("请下载 OA 证照" + TITLE)["toolSession"]["system"]
    with patch("agentbridge.core.conversation_tools.time") as clock:
        clock.time.return_value = time.time() + 6
        assert not client.op("check", **dict(client.proof(), attempt=1))["allowed"]


def test_failed_batch_returns_only_safe_outcomes_and_does_not_retry(client):
    client.open("请下载 OA 证照" + TITLE)
    ref, = _search(client, TITLE)
    tool = (MANY, dict(candidateRefs=[ref]))
    with patch.object(client.service, "fetch_document_downloads", side_effect=ValueError("private error")) as fetch:
        outcome = confirm(client, tool)
        assert outcome == {"status": "unavailable", "result": {
            "fileCount": 0, "failedCount": 1, "items": [{"candidateRef": ref, "prepared": False}]}}
        assert fetch.call_count == len(client.rows("SELECT * FROM conversation_effects")) == 1
        assert "private error" not in str(client.reply)


@pytest.mark.parametrize("suffix", ["1", "新版", "-副本"])
def test_short_title_prefix_never_counts_as_presented(client, suffix):
    client.open("查一下 OA 证照合成设备证书")
    short, long = _search(client, TITLE, TITLE + suffix)
    client.finish("可见" + TITLE + suffix + ".pdf。")
    mark_rendered(client)
    reply = client.open("请下载 OA 证照" + TITLE)
    assert short not in str(reply) and long in str(reply)
    with patch.object(client.service, "prepare_document_download") as prepare:
        _deny(client, (ONE, {"candidateRef": short}))
        prepare.assert_not_called()


def test_same_title_requires_unique_filename():
    items = {k: dict(title=TITLE, filename=TITLE + "." + k) for k in ("pdf", "jpg")}
    assert not files.named_certificates("下载" + TITLE, items)
    assert files.named_certificates("下载" + TITLE + ".jpg", items) == {"jpg"}


@pytest.mark.parametrize("selection,indices", [
    ("请下载第2份", [0]), ("下载 OA 证照第一、三份", [2, 1]),
    ("下载除第一份外的全部", [0, 1]), ("下载 V10.0", [1]),
    ("下载标题包含合成专利的那份", [2]),
])
def test_download_uses_only_displayed_order(client, monkeypatch, selection, indices):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, **SETTINGS, autonomy=True)]))
    titles = [TITLE, "合成设备证书V10.0", "合成专利V3.0"]
    client.open("查询 OA 证照")
    result = _search_result(client, *titles)
    refs = [item["candidateRef"] for item in result["result"]["items"]]
    answer = direct(client, client.op, client.reply, "read_result",
                     dict(resultRef=result["resultRef"], positions=[3, 1, 2]))
    assert answer.index(titles[2]) < answer.index(titles[0]) < answer.index(titles[1])
    reply = client.open(selection)
    assert "displayPosition" in reply["toolSession"]["system"]
    with patch.object(client.service, "fetch_document_downloads", side_effect=_fetch) as fetch:
        wrong, = client.call((MANY, dict(candidateRefs=[refs[2 if indices != [2] else 0]])))
        assert wrong["status"] == "confirmation_required"
        fetch.assert_not_called()
        good = _choose(client, (MANY, dict(candidateRefs=[refs[i] for i in indices])))
        assert good["result"]["fileCount"] == len(indices)
        assert [r["filename"] for r in fetch.call_args.args[0]] == [titles[i]+".pdf" for i in indices]


@pytest.mark.parametrize("mode", ["displayed", "not_displayed", "free_text"])
def test_same_title_and_filename_are_only_distinguishable_with_receipt(client, monkeypatch, mode):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, **SETTINGS, autonomy=True)]))
    client.open("查同名证照")
    result = _search_result(client, TITLE, TITLE)
    first, second = [item["candidateRef"] for item in result["result"]["items"]]
    codes = [r["certificateCode"] for r in result["result"]["items"]]
    assert codes[0] != codes[1]
    if mode == "free_text":
        client.finish(f"1. {TITLE}\n2. {TITLE}")
        mark_rendered(client)
    else:
        text = direct(client, client.op, client.reply, "read_result",
                       dict(resultRef=result["resultRef"], positions=[2, 1]), shown=mode == "displayed")
        assert text.index(codes[1]) < text.index(codes[0])
    system = client.open("核对第一份证照")["toolSession"]["system"]
    if mode != "displayed":
        assert first not in system and second not in system
        return
    assert first in system and second in system and "displayPosition" in system
    with patch.object(client.service, "fetch_document_downloads") as fetch:
        for ref in (second, first):
            offer, = client.call((ONE, dict(candidateRef=ref)))
            assert offer["status"] == "confirmation_required"
        client.finish("请逐一核对。")
        proposals = present(client.service, OWNER)
        assert len(proposals) == 2
        for (item, body), code in zip(proposals, reversed(codes), strict=True):
            assert code in item["summary"]
            assert post(client.service, OWNER, body, decision="reject")["state"] == "rejected"
        fetch.assert_not_called()


def test_each_export_has_its_own_receipt_and_bound_filters(client, monkeypatch):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, **SETTINGS, autonomy=True)]))
    client.open("请导出最近三天的照明告警，再导出最近五天的照明告警")
    with patch.object(client.service, "invoke", side_effect=lambda **kw: _report(client, **kw)) as invoke:
        one = (REPORT, ALARM)
        two = (REPORT, dict(ALARM, last_days=5))
        first, = client.call(one)
        second, = client.call(two)
        assert first["status"] == second["status"] == "confirmation_required"
        invoke.assert_not_called()
        client.finish("请分别核对文件。")
        for i in (1, 0):
            items = present(client.service, OWNER)
            body = [b for a,b in items if a["kind"]=="confirm"][i]
            assert post(client.service, OWNER, body, decision="confirm")["state"] == "completed"
        assert invoke.call_count == 2
        assert len({c.kwargs["idempotency_key"] for c in invoke.call_args_list}) == 2
        assert [c.kwargs["arguments"]["last_days"] for c in invoke.call_args_list] == [5, 3]
        assert len(client.rows("SELECT * FROM conversation_tool_files")) == 2


@pytest.mark.parametrize("message", ["查询 OA 证照" + TITLE, "只查不下载 OA 证照" + TITLE,
                                     "下载 OA 证照第一份", "下载 OA 证照合成设备证书",
                                     "请下载 OA 证照" + TITLE + "1", "请下载 OA 证照" + TITLE + "新版"])
def test_certificate_requires_positive_selection(client, message):
    client.open(message)
    ref, = _search(client, TITLE)
    with patch.object(client.service, "prepare_document_download") as prepare:
        denied, = client.call((ONE, {"candidateRef": ref}))
        assert denied["status"] == "confirmation_required"
        prepare.assert_not_called()


def test_revocation_before_staging_never_discloses_files(client):
    client.open("导出最近三天照明告警")
    def revoke(**kwargs):
        result = _report(client, **kwargs)
        grant_permissions(client.service.user_grants, OWNER, [])
        return result

    with patch.object(client.service, "invoke", side_effect=revoke) as invoke:
        assert confirm(client, (REPORT, ALARM)).get("status") != "succeeded"
        assert invoke.call_count == 1
        assert not client.rows("SELECT * FROM conversation_tool_runs WHERE sealed IS NOT NULL")


@pytest.mark.parametrize("key,asked,actual,prompt", [
    (ADDRESS, PERSON, dict(PERSON, query="李"), "请导出 OA 通讯录中姓名包含王的人员"),
    (REPORT, ALARM, dict(ALARM, last_days=30), "请导出最近三天的照明告警"),
])
def test_mismatched_report_filters_are_never_staged(client, key, asked, actual, prompt):
    client.open(prompt)
    with patch.object(client.service, "invoke", return_value=_report(client, arguments=actual)), \
            patch("agentbridge.core.conversation_tool_delivery.stage") as stage:
        assert confirm(client, (key, asked)).get("status") != "succeeded"
        stage.assert_not_called()


@pytest.mark.parametrize("prompt,expected", [
    ("从 OA 通讯录导出 CSV", "oa"), ("将照明检修记录导出为 csv", "smartlight"),
    ("领取上次生成的 CSV", "database"), ("把数据库查询结果导出 CSV", "database"),
    ("查 OA 和日志库并导出 CSV", None), ("查 OA 通讯录和照明告警，导出 CSV", None),
])
def test_csv_is_a_format_not_a_second_source(prompt, expected):
    assert catalog.topic(prompt) == expected
    if expected == "oa":
        assert catalog.legacy_request(prompt, {"database": True})
        assert not catalog.legacy_request(prompt, {"oa": True})
