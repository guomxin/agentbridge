"""B08, L01–L03, private login and long reads, with no real downstream."""
import json
from unittest.mock import patch

import pytest

from tests.support.native_tool_scenarios import OWNER, SEARCH, READ, QUESTIONS, workspace, grant_permissions
from tests.test_native_tool_protocol import Host

LOGIN = "yuque_session_login"
STATUS = "yuque_session_status"
PROMPT = dict(QUESTIONS)["B08"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    with workspace(tmp_path) as lab:
        yield Host(lab, monkeypatch, yuque=True)


def test_result_reference_is_bounded_to_original_read_and_erased(client):
    client.open(PROMPT)
    content = "安装说明。" * 3200 + "尾部型号为 A31。"
    response = dict(status="succeeded", result=dict(document=dict(title="安装手册", id=7), content=content))
    with patch.object(client.service, "invoke", return_value=response) as invoke:
        page, = client.call((READ, {"document": "7"}))
        pieces, ref = [], page["resultRef"]
        while True:
            assert page["resultRef"] == ref
            pieces.append(page["text"])
            if page["nextOffset"] is None:
                break
            page, = client.call(("read_result", {"resultRef": ref, "offset": page["nextOffset"]}))
        assert json.loads("".join(pieces))["result"]["content"] == content
        manifest, = client.call(("read_result", {"resultRef": ref, "fields": ["document"]}))
        assert json.loads(manifest["text"]) == {"document": {"id": 7, "title": "安装手册"}}
        assert "content" in manifest["availableFields"]
        first, = client.call(("read_result", {"resultRef": ref, "offset": 0}))
        assert first["text"] == pieces[0] and "resultRef" in first
        assert invoke.call_count == 1
    client.finish("安装手册第 7 篇末尾为 A31。")
    assert client.rows("SELECT sealed FROM conversation_tool_runs") == [dict(sealed=None)]
    other = client.open("重新查询手册")
    assert "安装手册" in other["toolSession"]["system"] and "尾部型号" not in other["toolSession"]["system"]
    assert "A31" in other["toolSession"]["history"][-1]["answer"]
    client.check()
    old = client.batch(("read_result", {"resultRef": ref}))
    assert not client.op("toolStep", **old)["allowed"]


def test_multi_page_queries_are_not_subject_to_fixed_step_counts(client):
    client.open(PROMPT)
    with patch.object(client.service, "invoke", return_value=dict(status="succeeded", result={"items": []})) as read:
        for i in range(1, 12):
            client.call((SEARCH, {"query": "使用指南", "page": i}))
        assert read.call_count == 11
    client.finish("尚未找到对应手册。")


def test_session_rebound_after_read_blocks_next_send(client):
    service = client.service
    client.open(PROMPT)
    with patch.object(service, "invoke", return_value=dict(status="succeeded", result={"items": []})):
        client.call((SEARCH, {"query": "安装"}))
    service.sessions.get_or_create(user_subject=OWNER, system_id="yuque", expected_principal_ref="new")
    assert not client.op("check", **{**client.proof(), "attempt": 2}).get("allowed")
    assert not client.view()


def test_hidden_domain_cannot_reappear_by_constructing_key(client):
    grant_permissions(client.service.user_grants, OWNER, ["oa.workflow.read"])
    opened = client.open(PROMPT)
    assert not any(t["name"].startswith("yuque_") for t in opened["toolSession"]["tools"])
    client.check()
    with patch.object(client.service, "invoke") as invoke:
        assert not client.op("toolStep", **client.batch((SEARCH, {"query": "安装"})))["allowed"]
        invoke.assert_not_called()


@pytest.mark.parametrize("key", [LOGIN, STATUS])
def test_interactions_are_not_groupable_with_reads(client, key):
    client.open(PROMPT)
    client.check()
    with patch.object(client.service, "invoke") as invoke:
        assert not client.op("toolStep", **client.batch((SEARCH, {"query": "安装"}), (key, {})))["allowed"]
        invoke.assert_not_called()


@pytest.mark.parametrize("key,explicit", [(SEARCH, False), (LOGIN, False), (LOGIN, True)])
def test_legacy_login_notice_does_not_open_a_challenge_or_replay(client, key, explicit):
    client.open("登录语雀并查询安装手册" if explicit else PROMPT)
    client.check()
    proof = client.proof()
    group = client.batch((key, {"query": "安装"} if key == SEARCH else {}))
    with patch.object(client.service, "invoke", return_value={
            "status": "requires_user_action", "error": {"code": "LOGIN_REQUIRED"}}), patch.object(
                client.service, "start_login", return_value={"interaction": {"private": "PRIVATE"}}) as login:
        result = client.op("toolStep", **group)
        assert result["mode"] == "direct" and "toolSession" not in result
        assert "登录语雀" in result["directReply"] and "PRIVATE" not in str(result)
        assert client.op("toolStatus", **group) == result
        assert client.op("toolStep", **group) == result
        login.assert_not_called()
        proof["snapshotId"] = result["snapshotId"]
        assert not client.op("finish", **proof, answer="登录成功")["allowed"]
        assert client.op("finish", **proof, answer=result["directReply"])["allowed"]


def test_discovery_matches_each_term_once_inside_the_requested_domain(client):
    client.open(PROMPT)
    result, = client.call(("discover", {"domain": "yuque", "keywords": "UNKNOWN YUQUE_DOCUMENT_SEARCH  公开\t公开"}))
    names = [t["name"] for t in result["items"]]
    assert SEARCH in names and len(names) == len(set(names))
    assert all(t["domain"] == "yuque" for t in result["items"])
    empty, = client.call(("discover", {"domain": "yuque", "keywords": "OA_CERTIFICATE  unknown_word"}))
    assert not empty["items"]


def test_small_window_discovery_installs_real_schema(client):
    view = client.open(PROMPT, budget=3800)["toolSession"]
    assert SEARCH not in {t["name"] for t in view["tools"]}
    index, = client.call(("discover", {"domain": "yuque", "keywords": ""}))
    assert SEARCH in {t["name"] for t in index["items"]}
    client.call(("describe", {"keys": [SEARCH]}))
    assert SEARCH in {t["name"] for t in client.reply["toolSession"]["tools"]}
    with patch.object(client.service, "invoke", return_value=dict(status="succeeded", result={"items": []})) as read:
        client.call((SEARCH, {"query": "安装手册"}))
        assert read.call_count == 1


def test_l02_five_discoveries_and_eleven_reads_with_no_extra_user_turn(client):
    client.open(PROMPT)
    for key in [READ, SEARCH, LOGIN, STATUS, "yuque_public_books_list"]:
        client.call(("describe", {"keys": [key]}))

    def invoke(**request):
        if request["capability_name"] == "yuque.document.search":
            return dict(status="succeeded", result={"items": [{"slug": "1"}]})
        number = int(request["arguments"]["document"])
        text = str(number + 1) if number < 10 else "安装后核查 X47。"
        return dict(status="succeeded", result=dict(document={"id": number}, content=text))

    with patch.object(client.service, "invoke", side_effect=invoke) as downstream:
        page, = client.call((SEARCH, {"query": "控制器安装手册"}))
        slug = page["result"]["items"][0]["slug"]
        while slug.isnumeric():
            doc, = client.call((READ, {"document": slug}))
            slug = doc["result"]["content"]
        assert downstream.call_count == 11 and slug == "安装后核查 X47。"
    client.finish(slug)
    assert client.attempt == 17


@pytest.mark.parametrize("branch", ["complete", "empty", "A31", "B62", "revoked"])
def test_first_document_controls_next_query_and_stop(client, branch):
    client.open(PROMPT)
    sent = []

    def read(**request):
        name, args = request["capability_name"], request["arguments"]
        sent.append((name, args))
        if name == "yuque.document.search":
            result = {"items": [] if branch == "empty" and args["query"] == "安装手册" else [{"id": 7}]}
        else:
            body = "紧固扭矩为 6 Nm。" if branch in {"empty", "complete"} else "另查型号 " + branch
            result = {"document": {"id": 7, "title": "安装手册"}, "content": body}
        return {"status": "succeeded", "result": result}

    with patch.object(client.service, "invoke", side_effect=read):
        page, = client.call((SEARCH, {"query": "安装手册"}))
        if not page["result"]["items"]:
            page, = client.call((SEARCH, {"query": "装配指南"}))
        hit, = page["result"]["items"]
        doc, = client.call((READ, {"document": str(hit["id"])}))
        if branch == "revoked":
            grant_permissions(client.service.user_grants, OWNER, [])
            assert client.op("check", **{**client.proof(), "attempt": client.attempt + 1})["mode"] == "stop"
            assert len(sent) == 2
            return
        text = doc["result"]["content"]
        if text.startswith("另查型号 "):
            client.call((SEARCH, {"query": text.split()[-1] + " 安装"}))
        client.finish("《安装手册》编号 7。" + text)
        assert len(sent) == (2 if branch == "complete" else 3)
        if branch in {"A31", "B62"}:
            assert sent[-1][1] == {"query": branch + " 安装"}
