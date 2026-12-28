"""Owner- and revision-bound OpenClaw authoring, with no downstream business execution."""
import base64
import json

import pytest

from tests.support.native_actions import confirm, decide
from tests.support.web_items import present, post

from agentbridge.core import conversation_tool_authoring as authoring
from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_drafts as drafts
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.test_native_authoring import OWNER, PROPOSAL, client, seed

TITLE = "助手草稿“汇总演练”"


def inspect(client, item):
    assert "toolSession" in client.reply, (client.reply.get("mode"), client.reply.get("directReply"))
    client.call((authoring.INSPECT, dict(draft_id=item["draft_id"])))


def denied(client, key, data):
    client.check()
    assert client.op("toolStep", **client.batch((key, data)))["mode"] == "stop"


def test_restore_is_new_revision(client, monkeypatch):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    item = seed(client)
    store = client.service.skill_authoring
    store.save(OWNER, **item, proposal=dict(PROPOSAL, instructions="第二版"), request_key="fixture:two")
    item.update(expected_revision=2)
    reply = client.open("请恢复" + TITLE + "到第1版")
    assert {drafts.RESTORE, authoring.GET, authoring.LIST, authoring.INSPECT,
            authoring.SAMPLE} <= {t["name"] for t in reply["toolSession"]["tools"]}
    inspect(client, item)
    response = confirm(client, (drafts.RESTORE, dict(item, target_revision=1)))
    assert response["result"]["revision"] == 3 and not response["result"]["published"]
    actual = store.get(OWNER, item["draft_id"])
    assert actual["bundle"]["resources"]["SKILL.md"] == PROPOSAL["instructions"]
    assert not actual["tested_profiles"] and not actual["requests"]


def test_archive_only_the_intended_draft(client):
    item = seed(client)
    client.open("请归档" + TITLE)
    inspect(client, item)
    response = confirm(client, (drafts.ARCHIVE, item))
    assert response["result"] == dict(status="archived", published_versions_unchanged=True)
    assert client.service.skill_authoring.get(OWNER, item["draft_id"])["state"] == "archived"


@pytest.mark.parametrize("standard", [True, False])
@pytest.mark.parametrize("stale", [True, False])
def test_export_delivers_only_to_owner_at_original_revision(client, monkeypatch, standard, stale):
    secret_marker = "独立示例内容"
    store = client.service.skill_authoring
    original = dict(PROPOSAL, references={"references/scope.md": secret_marker})
    item = store.save(OWNER, proposal=original, request_key="fixture:export")
    target = dict(draft_id=item["draft_id"], expected_revision=1)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, files=True)]))
    key = drafts.EXPORT_STANDARD if standard else drafts.EXPORT
    client.open("请导出" + ("标准" if standard else "") + TITLE)
    opened, = client.call((authoring.GET, {"draft_id": item["draft_id"], "metadataOnly": True}))
    assert set(opened["result"]) == {"draft_id", "revision", "state", "name"}
    client.call((authoring.INSPECT, dict(draft_id=target["draft_id"], metadataOnly=True)))
    response = confirm(client, (key, target))
    assert response["result"]["delivery"] == "pending"
    assert secret_marker not in repr(client.reply) and PROPOSAL["instructions"] not in repr(client.reply)
    if stale:
        store.save(OWNER, proposal=PROPOSAL, request_key="fixture:replacement", **target)
    row, body = next(pair for pair in present(client.service, OWNER) if pair[0]["kind"] == "file")
    file, = row["toolFiles"]
    if stale:
        with pytest.raises(WorkspaceConflictError):
            post(client.service, OWNER, body, action="toolFile", id=file["id"])
        return
    payload = post(client.service, OWNER, body, action="toolFile", id=file["id"])
    value = json.loads(base64.b64decode(payload["contentBase64"]))
    assert value["format"] == ("agentskills.files.v1" if standard else "agentbridge.skill-draft.v1")
    assert secret_marker in repr(value) and payload["contentType"] == "application/json"
    with pytest.raises(WorkspaceConflictError):
        post(client.service, OWNER, body, action="toolFileAck", id=file["id"], sha256="bad")
    assert post(client.service, OWNER, body, action="toolFileAck", id=file["id"], sha256=payload["sha256"])["received"]


PACKAGE = {"format": "agentskills.files.v1", "files": {
    "SKILL.md": "---\nname: helper-demo\ndescription: safe example\n---\n\n整理输入示例，核对输出。",
    "references/example.md": "独立参考材料",
}}


def test_import_only_the_literal_user_package(client, monkeypatch):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    client.open("请导入标准助手草稿\n```json\n" + json.dumps(PACKAGE, ensure_ascii=False) + "\n```")
    assert "toolSession" in client.reply, (client.reply.get("mode"), client.reply.get("directReply"))
    assert {drafts.IMPORT_STANDARD, authoring.LIST} <= {t["name"] for t in client.reply["toolSession"]["tools"]}
    receipt = confirm(client, (drafts.IMPORT_STANDARD, {"package_name": "helper-demo"}))
    assert receipt["result"]["published"] is False
    actual = client.service.skill_authoring.get(OWNER, receipt["result"]["draft_id"])
    assert actual["bundle"]["resources"]["references/example.md"] == "独立参考材料"
    assert "独立参考材料" not in repr(receipt)


def candidate(client):
    store = client.service.skill_authoring
    draft = seed(client)
    store.preferences(OWNER, value={"auto_draft": True}, expected_revision=0)
    work = store.workbench
    work.scopes(OWNER, scope="chat", enabled=True)
    job = work.generate(OWNER, material="合成材料", request_key="fixture:job", automatic=True, scope="chat")
    for _ in range(4):
        if not work.run_once(lambda *_: {"text": json.dumps({"kind": "method", "proposal": PROPOSAL})}):
            break
    result = work.jobs(OWNER, job["job_id"])
    assert result["state"] == "succeeded" and result["result"]["candidate"]
    return draft, job["job_id"]


@pytest.mark.parametrize("update", [True, False])
def test_adopt_exact_successful_candidate_once(client, update):
    draft, jid = candidate(client)
    text = "请采纳助手生成任务 " + jid + " 的候选" + ("到" + TITLE if update else "为新草稿")
    client.open(text)
    if update:
        inspect(client, draft)
    job, = client.call((authoring.JOBS, {"job_id": jid}))
    assert "candidate" not in job["result"]
    data = dict(draft, job_id=jid) if update else dict(job_id=jid)
    receipt = confirm(client, (drafts.ADOPT, data))
    assert receipt["result"]["revision"] == (2 if update else 1)
    assert (receipt["result"]["draft_id"] == draft["draft_id"]) == update
    client.open("请采纳助手生成任务 " + jid + " 的候选为新草稿")
    client.call((authoring.JOBS, {"job_id": jid}))
    denied(client, drafts.ADOPT, {"job_id": jid})
    assert len(client.rows("SELECT 1 FROM skill_authoring_events WHERE kind='candidate.adopted'")) == 1


@pytest.mark.parametrize("fault", ["missing", "stale", "foreign", "rename", "quoted", "negative", "ambiguous"])
def test_archive_requires_an_exact_owner_choice(client, fault):
    item = seed(client)
    text = "请归档" + TITLE
    if fault == "ambiguous":
        seed(client, request_key="fixture:another")
    if fault == "rename":
        text = "请归档助手草稿“另一个标题”"
    if fault == "negative":
        text = "请不要归档" + TITLE
    if fault == "quoted":
        text = "请解释「" + text + "」"
    client.open(text)
    if fault != "missing":
        inspect(client, item)
    target = item
    if fault == "foreign":
        target = seed(client, "other")
    if fault == "stale":
        client.service.skill_authoring.save(OWNER, proposal=PROPOSAL, request_key="fixture:next", **item)
    if fault in ("missing", "stale", "foreign"):
        denied(client, drafts.ARCHIVE, target)
    else:
        proposed, = client.call((drafts.ARCHIVE, target))
        assert proposed["status"] == "confirmation_required"
        assert decide(client, decision="reject")["state"] == "rejected"
    assert client.service.skill_authoring.get(OWNER, item["draft_id"])["state"] == "editing"


@pytest.mark.parametrize("key", [drafts.EXPORT, drafts.EXPORT_STANDARD])
def test_export_requires_delivery_and_management(client, monkeypatch, key):
    for host, flags in (("openclaw", {}), ("openclaw", dict(files=True, authoringManage=False)),
                        ("pi", dict(files=True)), ("nanobot", dict(files=True))):
        route = {**client.rule, "host": host, **flags}
        assert key not in {s["name"] for s in authoring.definitions(client.service, OWNER, client.token, route)}


def test_commands_do_not_parse_embedded_or_compound_authority(client, monkeypatch):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    code = "请导入标准助手草稿\n```json\n" + json.dumps(PACKAGE, ensure_ascii=False) + "\n```"
    tables = ["skill_drafts", "skill_review_requests"]
    before = [client.rows("SELECT * FROM " + table) for table in tables]
    for prompt in ("不要" + code, code + "然后送审", "请恢复" + TITLE + "到第1版并送审"):
        assert client.open(prompt).get("toolSession")
        assert before == [client.rows("SELECT * FROM " + table) for table in tables]
        client.finish("未操作。")
    for invalid in (code + "\n" + code, code.replace("references/example", "../bad"),
                    code.replace("独立参考材料", "Cookie: hidden"), "请恢复" + TITLE + "到第1版"):
        with pytest.raises((PermissionError, ValueError)):
            drafts._package(invalid, "helper-demo")
    for args in (dict(package_name="other", package=PACKAGE), dict(package_name="helper-demo", owner="other")):
        with pytest.raises(ValueError):
            drafts.validate(drafts.IMPORT_STANDARD, args)


def test_export_refuses_sensitive_or_foreign_content(client):
    store = client.service.skill_authoring
    result = store.save(OWNER, proposal=dict(PROPOSAL, references={"references/note.md": "sample@example.org"}),
                        request_key="fixture:personal-data")
    entry = dict(kind="authoring", key=drafts.EXPORT, ref=result["draft_id"], revision=1)
    with pytest.raises(PermissionError):
        drafts.payload(client.service, OWNER, entry)
    with pytest.raises(KeyError):
        drafts.payload(client.service, "other", entry)


def test_restore_cannot_substitute_revision(client, monkeypatch):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    item = seed(client)
    for revision in (1, 2):
        client.service.skill_authoring.save(OWNER, proposal=dict(PROPOSAL, instructions="变更" + str(revision)),
            draft_id=item["draft_id"], expected_revision=revision, request_key="revision:" + str(revision))
    client.open("请恢复" + TITLE + "到第1版")
    inspect(client, item)
    request, = client.call((drafts.RESTORE, dict(item, expected_revision=3, target_revision=2)))
    assert request["status"] == "confirmation_required"
    assert decide(client, decision="reject")["state"] == "rejected"
    assert client.service.skill_authoring.get(OWNER, item["draft_id"])["revision"] == 3


@pytest.mark.parametrize("key", [drafts.EXPORT, drafts.EXPORT_STANDARD])
def test_generated_identity_is_not_user_contact_data(client, monkeypatch, key):
    from uuid import UUID, uuid4

    # A valid random v4 identifier can contain eleven consecutive decimal digits.
    generated = UUID("afabcdef-bbbb-4bbb-8bbb-a13800000000")
    ids = iter([uuid4(), generated])
    monkeypatch.setattr("agentbridge.core.skill_authoring.uuid4", lambda: next(ids, uuid4()))
    row = seed(client)
    entry = dict(kind="authoring", key=key, ref=row["draft_id"], revision=1)
    payload = drafts.payload(client.service, OWNER, entry)
    assert "usr-" + generated.hex in payload["body"].decode()
    client.service.skill_authoring.save(OWNER, **row, request_key="fixture:marker",
        proposal=dict(PROPOSAL, instructions="内容中出现 usr-" + generated.hex))
    with pytest.raises(PermissionError):
        drafts.payload(client.service, OWNER, dict(entry, revision=2))
    client.service.skill_authoring.save(OWNER, draft_id=row["draft_id"], expected_revision=2,
        request_key="fixture:metadata", proposal=dict(PROPOSAL, standard_metadata=dict(name="usr-" + generated.hex)))
    with pytest.raises(PermissionError):
        drafts.payload(client.service, OWNER, dict(entry, revision=3))


def test_named_literal_among_multiple_packages_and_separate_review(client, monkeypatch):
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    first = json.dumps(PACKAGE, ensure_ascii=False)
    second = first.replace("helper-demo", "other-demo").replace("独立参考材料", "选中的资料")
    client.open(f"先看看这两份材料，优先第二个。\n```json\n{first}\n```\n\n```json\n{second}\n```")
    receipt = confirm(client, (drafts.IMPORT_STANDARD, {"package_name": "other-demo"}))
    did = receipt["result"]["draft_id"]
    draft = client.service.skill_authoring.get(OWNER, did)
    assert draft["bundle"]["resources"]["references/example.md"] == "选中的资料"
    assert not draft["requests"]
