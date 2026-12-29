"""Restricted, synthetic two-cell workbooks. Never load a user workbook."""
import base64
import hashlib
import io
import json
import os
from unittest.mock import Mock
import zipfile

import pytest

from agentbridge.core import conversation_media as files
from agentbridge.core import conversation_media_xlsx as xlsx
from agentbridge.core import conversation_tool_catalog as catalog, conversations as conv
from agentbridge.core.store_transactions import store_transaction
from agentbridge.workspace.dispatch_pipeline import WorkspaceDispatchMixin
from agentbridge.workspace.formatting import _validated_chat_attachments
from tests.support.native_tool_scenarios import OWNER
from tests.test_native_cross_endpoint import conversation  # noqa: F401

MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE = "http://schemas.openxmlformats.org/package/2006"
PART = "xl/worksheets/sheet1.xml"


def workbook(label="设备编号", value="004682", *, shared=False, edit=None):
    """Construct a single-sheet, two-text-cell XLSX entirely in memory."""
    def cell(ref, text, index):
        if shared:
            return f'<c r="{ref}" t="s"><v>{index}</v></c>'
        return f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>'

    content = {"xl/workbook.xml": "sheet.main", PART: "worksheet"}
    files = {
        "_rels/.rels": f'<Relationships xmlns="{PACKAGE}/relationships"><Relationship Id="rId1" '
                       f'Type="{OFFICE}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'<workbook xmlns="{MAIN}" xmlns:r="{OFFICE}"><sheets>'
                           '<sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>',
        PART: f'<worksheet xmlns="{MAIN}"><sheetData><row r="1">{cell("A1", label, 0)}</row>'
              f'<row r="2">{cell("A2", value, 1)}</row></sheetData></worksheet>',
    }
    relationships = f'<Relationship Id="rId1" Type="{OFFICE}/worksheet" Target="worksheets/sheet1.xml"/>'
    if shared:
        content["xl/sharedStrings.xml"] = "sharedStrings"
        files["xl/sharedStrings.xml"] = (
            f'<sst xmlns="{MAIN}" count="2" uniqueCount="2"><si><t>{label}</t></si><si><t>{value}</t></si></sst>'
        )
        relationships += f'<Relationship Id="rId2" Type="{OFFICE}/sharedStrings" Target="sharedStrings.xml"/>'
    files["xl/_rels/workbook.xml.rels"] = (
        f'<Relationships xmlns="{PACKAGE}/relationships">{relationships}</Relationships>'
    )
    overrides = "".join(
        f'<Override PartName="/{name}" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.{kind}+xml"/>'
        for name, kind in content.items()
    )
    files["[Content_Types].xml"] = (
        f'<Types xmlns="{PACKAGE}/content-types"><Default Extension="xml" ContentType="application/xml"/>'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        f'{overrides}</Types>'
    )
    if edit:
        edit(files)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return output.getvalue()


def _replace(name, old, new):
    def edit(parts):
        assert old in parts[name]
        parts[name] = parts[name].replace(old, new)
    return edit


def _document(raw=None):
    return dict(fileName="附件.xlsx", mimeType=xlsx.MIME, type="document",
                content=base64.b64encode(workbook() if raw is None else raw).decode())


@pytest.mark.parametrize("shared", [False, True])
def test_worker_retains_leading_zero_and_source_proof_without_raw_data(shared):
    body = workbook(shared=shared)
    assert files._run(body, xlsx.MIME, 1, "inspect") == dict(pages=1, version=files.VERSION)
    assert files._run(body, xlsx.MIME, 1, "lookup") == dict(
        pages=1, method="xlsx", coverage="single-sheet-field", sourceSha256=hashlib.sha256(body).hexdigest(),
        parser=xlsx.VERSION, version=files.VERSION, sheet=1, labelCell="A1", cell="A2", text="设备编号: 004682",
    )


def test_empty_protection_marker_is_allowed_only_without_settings():
    def with_marker(marker):
        return workbook(edit=_replace("xl/workbook.xml", "<sheets>", marker + "<sheets>"))

    assert xlsx.process(with_marker("<workbookProtection/>"), 1, "lookup")["cell"] == "A2"
    for marker in ('<workbookProtection lockStructure="1"/>', '<workbookProtection><x/></workbookProtection>',
                   '<workbookProtection/><workbookProtection/>'):
        with pytest.raises(ValueError):
            xlsx.process(with_marker(marker), 1, "lookup")


def test_alternate_cell_position_and_code_field():
    body = workbook("RTU CODE", "RT-63", edit=_replace(PART, '</row><row r="2"><c r="A2"', '<c r="B1"'))
    result = files._run(body, xlsx.MIME, 1, "lookup")
    assert result["text"] == "RTU CODE: RT-63" and result["cell"] == "B1"


@pytest.mark.parametrize(("op", "page"), [("text", 1), ("render", 1), ("lookup", 2), ("inspect", 0)])
def test_generic_media_operations_refused(op, page):
    with pytest.raises(files.Refused):
        files._run(workbook(), xlsx.MIME, page, op)
    with pytest.raises(ValueError):
        xlsx.process(workbook(), page, op)


@pytest.mark.parametrize("edit", [
    lambda parts: parts.update({"xl/vbaProject.bin": b"binary"}),
    lambda parts: parts.update({"xl/externalLinks/externalLink1.xml": "<external/>"}),
    lambda parts: parts.update({"xl/worksheets/sheet2.xml": parts[PART]}),
    lambda parts: parts.update({"../xl/mark.xml": "<mark/>"}),
    lambda parts: parts.update({PART: " " * 200000 + parts[PART]}),
    lambda parts: parts.update({PART: " " * 110000 + parts[PART]}),
    lambda parts: parts.update({PART: parts[PART].encode("utf-16")}),
    _replace(PART, "<worksheet ", '<!DOCTYPE worksheet [<!ENTITY note "004682">]><worksheet '),
    _replace(PART, "<worksheet ", '<?xml-stylesheet href="external"?><worksheet '),
    _replace(PART, "<sheetData>", "<a>" * 26 + "</a>" * 26 + "<sheetData>"),
    _replace(PART, "<sheetData>", "<a/>" * 16000 + "<sheetData>"),
    _replace(PART, '<row r="2"', '<row hidden="1" r="2"'),
    _replace(PART, "<is>", "<f>1+1</f><is>"),
    _replace(PART, "</sheetData>", "</sheetData><hyperlinks/>"),
    _replace(PART, 'r="A2"', 'r="A1"'),
    _replace(PART, "</sheetData>", '</sheetData><sheetData/>'),
    _replace(PART, "<sheetData>", '<sheetViews><c r="B1" t="s"><v>1</v></c></sheetViews><sheetData>'),
    _replace(PART, "</row>", '<c r="B1" t="inlineStr"><is><t>1</t></is></c></row>'),
    _replace(PART, "004682", "=R1"),
    _replace(PART, "004682", "004682&#10;额外文字"),
    _replace(PART, "设备编号", "登录口令"),
    _replace("xl/workbook.xml", 'sheetId="1"', 'sheetId="1" state="veryHidden"'),
    _replace("xl/workbook.xml", "</sheets>", '<sheet name="2" sheetId="2"/></sheets>'),
    _replace("xl/_rels/workbook.xml.rels", " Target=", ' TargetMode="External" Target='),
    _replace("xl/_rels/workbook.xml.rels", 'Target="worksheets/', 'Target="https://example.invalid/'),
    _replace("[Content_Types].xml", "spreadsheetml.sheet.main", "ms-excel.sheet.macroEnabled.main"),
])
def test_isolated_reader_rejects_unsupported_archives_without_partial_output(edit):
    with pytest.raises(files.Refused, match="单张工作表"):
        files._run(workbook(edit=edit), xlsx.MIME, 1, "inspect")


def test_practical_styled_numeric_boolean_and_200_row_workbooks_succeed():
    styled = workbook(edit=_replace(PART, '<c r="A2"', '<c r="A2" s="1"'))
    assert files._run(styled, xlsx.MIME, 1, "lookup")["text"] == "设备编号: 004682"
    numeric = workbook(edit=_replace(PART, '<c r="A2" t="inlineStr"><is><t>004682</t></is>', '<c r="A2" t="n"><v>4682</v>'))
    assert files._run(numeric, xlsx.MIME, 1, "lookup")["text"] == "设备编号: 4682"
    rows = "".join(
        f'<row r="{i}"><c r="A{i}" s="2" t="n"><v>{1000 + i}</v></c><c r="B{i}" t="b"><v>{i % 2}</v></c><c r="C{i}"/></row>'
        for i in range(2, 202)
    )
    large = workbook(edit=_replace(
        PART,
        '<row r="1"><c r="A1" t="inlineStr"><is><t>设备编号</t></is></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>004682</t></is></c></row>',
        '<row r="1"><c r="A1" s="1" t="inlineStr"><is><t xml:space="preserve">设备编号</t></is></c>'
        '<c r="B1" s="1" t="inlineStr"><is><t>是否异常</t></is></c></row>' + rows,
    ))
    inv = xlsx.process(large, 1, "inventory")
    assert len(inv["entries"]) == 200
    assert inv["entries"][0]["code"] == "1002" and inv["entries"][0]["fields"][0]["value"] == "FALSE"
    assert inv["entries"][-1]["code"] == "1201" and inv["entries"][-1]["fields"][0]["value"] == "TRUE"


def test_web_gate_and_timeline_remain_separate():
    doc = _document()
    for options in ({}, {"sheet": True}, {"shared": True}):
        with pytest.raises(ValueError):
            _validated_chat_attachments([doc], **options)
    assert _validated_chat_attachments([doc], shared=True, sheet=True) == [doc]
    assert xlsx.MIME not in files.FORMATS
    with pytest.raises(files.Refused):
        files._name("附件.xlsx", xlsx.MIME)
    with pytest.raises(ValueError):
        files._prepared_attachment(doc, 0, allow_documents=True)
    for invalid in ([doc, doc], [dict(doc, fileName="改名.xlsm")], [dict(doc, content="???")],
                    [_document(b"wrong")], [_document(xlsx.SIGNATURE + b"x" * xlsx.MAX_BYTES)]):
        with pytest.raises(ValueError):
            _validated_chat_attachments(invalid, shared=True, sheet=True)
        with pytest.raises(files.Refused):
            files.prepare(invalid)


@pytest.fixture
def web(conversation, monkeypatch):
    routes = [dict(r, smartlight=True, links=True, files=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    return conversation


def test_sheet_never_previewed_offered_to_model_or_copied_to_history(web, monkeypatch):
    service, start, visible = web
    endpoint = "pi-web"
    raw = workbook()
    assert "已收到" in start(endpoint, "上传", attachment=_document(raw), direct=True)
    for prompt in ("提取第1个文件第1页", "核对第1个文件第1页的数字", "把第1个文件第1页发给模型",
                   "把第1个文件第1页的文字发给模型"):
        assert files.SHEET_ONLY in start(endpoint, prompt, direct=True)
    assert "004682" not in str(visible())
    with service.workspace._connect() as db:
        routes = conv.endpoints(db, OWNER)
        view = conv.view(db, OWNER, routes, service=service)
        assert {e["id"] for e in view["endpoints"] if e.get("xlsxLookup")} == {
            "pi-web", "nanobot-web", "openclaw-web"}
        item, = view["messages"][0]["sharedFiles"]
        assert item["mime"] == xlsx.MIME and "body" not in item and "content" not in item
        assert db.execute("SELECT body FROM conversation_media_bytes").fetchone()[0] == raw
        assert not db.execute("SELECT 1 FROM conversation_media_consents").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_tool_runs").fetchone()
        user = db.execute("SELECT * FROM workspace_accounts WHERE user_subject=?", (OWNER,)).fetchone()
        body = dict(action="mediaPreview", conversationId=view["activeId"], expectedRevision=view["revision"],
                    id=item["id"], page=1)
    with pytest.raises(files.Refused, match="不支持预览"):
        files.preview(service.workspace, user, body)
    monkeypatch.setenv(catalog.ROUTES, "[]")
    with store_transaction(service.workspace) as db:
        assert not any(e.get("xlsxLookup") for e in conv.view(db, OWNER, routes, service=service)["endpoints"])
        assert files.delete(db, OWNER, routes, dict(body, action="mediaDelete")) == {"removed": True}
        assert not db.execute("SELECT 1 FROM conversation_media_bytes").fetchone()


def test_changed_sheet_bytes_cannot_issue_a_new_offer(web):
    service, start, _ = web
    prompt = "按第 1 个文件第 1 页的设备编号查询智慧照明 RTU 详情"
    assert "已收到" in start("pi-web", "上传", attachment=_document(), direct=True)
    with store_transaction(service.workspace) as db:
        db.execute("UPDATE conversation_media_bytes SET body=?", (workbook(value="123456"),))
    result = start("pi-web", prompt, direct=True)
    assert "确认查询照明" not in result and "123456" not in result and "004682" not in result
    with service.workspace._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_media_consents").fetchone()


@pytest.mark.parametrize("reason", ["subject", "version", "duplicate", "files", "links", "smartlight", "disabled"])
def test_unapproved_sheet_fails_before_persisting(web, monkeypatch, reason):
    service, start, _ = web
    routes = json.loads(os.environ[catalog.ROUTES])
    if reason == "duplicate":
        routes += routes
    elif reason == "disabled":
        monkeypatch.setenv("AGENTBRIDGE_CONTEXT_DISABLED", "page-model.pi.web")
    else:
        for route in routes:
            route[reason] = "unknown" if reason in ("subject", "version") else False
    monkeypatch.setenv(catalog.ROUTES, json.dumps(routes))
    with pytest.raises(files.Refused):
        start("pi-web", "上传", attachment=_document(), direct=True)
    with service.workspace._connect() as db:
        assert not db.execute("SELECT 1 FROM conversation_media_bytes").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_media_origins").fetchone()


def test_dispatch_boundary_requires_exact_owner_and_web_instance(web, monkeypatch):
    service, _, _ = web
    client = WorkspaceDispatchMixin()
    client.store, client.service, client.gateway = service.workspace, service, object()
    accepted = Mock(return_value=({"instance_id": "pi-fixture", "dispatch_id": "synthetic"}, False))
    monkeypatch.setattr(client.store, "accept_chat_request", accepted)
    client._ensure_dispatch_worker = Mock()
    client._stream_host_dispatch = Mock()
    account = dict(account_id="synthetic", user_subject=OWNER)
    data = dict(message="", conversation={"id": "active"}, instance_id="pi-fixture", attachments=[_document()])
    for user, options in ((account, dict(conversation=None)), (dict(account, user_subject="other"), {}),
                          (account, dict(instance_id="other")), (account, dict(conversation={"create": True}))):
        with pytest.raises(ValueError):
            client.send_chat_stream(user, **dict(data, **options))
    accepted.assert_not_called()
    client.send_chat_stream(account, **data)
    assert accepted.call_args.kwargs["attachments"] == data["attachments"]
