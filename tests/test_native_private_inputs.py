"""Private navigation and attachment compatibility, synthetic accounts and files only."""
import base64
import io
import json
import os
import re
import time

import pytest

from tests.support.legacy_material_offer import archived_offer

from agentbridge.core import conversation_commands as commands
from agentbridge.core import conversation_media as media
from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core import conversation_turns as turns
from agentbridge.core import conversations as conv
from agentbridge.workspace.formatting import _validated_chat_attachments
from tests.support.nanobot_telegram_loopback import BOT
from nanobot_agentbridge.telegram_media import shared_intake
from nanobot_agentbridge.telegram_reception import _intent
from tests.support.native_tool_scenarios import HOSTS, OWNER
from tests.support.shared_media_samples import attachment, picture, pdf
from tests.test_native_cross_endpoint import ENDS, conversation  # noqa: F401
from tests.test_native_six_endpoints import ROUTE, _hash


def enable(monkeypatch, **flags):
    approvals = [dict(item, **flags) for item in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(approvals))


def private(conversation, host, text, *, document=None, reply=None, stop=False,
            route=ROUTE, model=False, media_model=ROUTE["model"]):
    service, start, _ = conversation
    with service.workspace._connect() as db:
        entry = conv.endpoints(db, OWNER)[host + "-telegram"]
    approved = next(item for item in json.loads(os.environ[catalog.ROUTES]) if item["host"] == host)
    identity = dict(agentHost=host, hostVersion=approved["version"], hostInstanceId=approved["instance"])
    endpoint = entry["key"]
    key = f"tg:{endpoint[9:]}:{start.next_message()}"
    args = dict(requestKey=key, runId=key, endpointKey=endpoint)
    if entry.get("routeRef"):
        args["routeRef"] = entry["routeRef"]

    def op(action, **kwargs):
        return turns.host_call(service.workspace, OWNER, entry["credential"], identity, action,
                               {**args, **kwargs}, service=service)

    intent = dict(kind="media", extendedMedia=True, count=1) if document else dict(kind="text")
    if reply:
        intent["replyTo"] = reply
    receipt = op("receive", **intent, headProtocol=1, inputHash=_hash(text), receivedAt=int(time.time()) + 2)
    if stop:
        assert receipt["mode"] == "stop"
        return
    assert receipt["mode"] == "shared"
    if document:
        raw = base64.b64decode(document["content"])
        assert op("mediaPart", **document, ordinal=0, part=0, parts=1, size=len(raw), sha256=media._hash(raw))["allowed"]
    opened = op("open", message=text, hasExtras=False, skillProtocol=1, contextProtocol=1,
                toolProtocol=1, toolRoute=route, mediaCapability=dict(
                    version=1, protocol=ROUTE["protocol"], model=media_model, images=True))
    if model == "native":
        return opened["toolSession"]
    assert opened["mode"] == "shared" and not opened["history"] and "toolSession" not in opened
    if model:
        return opened
    answer = opened["directReply"]
    assert op("finish", turnId=opened["turnId"], snapshotId=opened["snapshotId"], answer=answer)["allowed"]
    mid = start.next_message()
    assert op("present", answerHash=_hash(answer), messageIds=[mid], complete=True, presentationVersion=2, partCount=1)["allowed"]
    return answer, mid


def test_nanobot_and_pi_admit_only_exact_commands_with_verified_telegram_replies():
    ref = {"from": {"id": BOT, "is_bot": True}, "message_id": 1, "chat": {"type": "private", "id": 42}}
    msg = {"chat": ref["chat"], "message_id": 2}
    photo = dict(msg, photo=[dict(width=4, height=4, file_id="img")], caption="核对附图",
                 reply_to_message=dict(ref, text="/stop"))
    assert _intent(photo, BOT) == dict(kind="media", count=1, replyTo=1, inputHash=_hash("上传共享附件\n核对附图"))
    assert _intent(photo, 19) == {"kind":"unsupported"}
    for field in ("quote", "via_bot", "forward_origin"):
        assert _intent(dict(photo, **{field:True}), BOT) == {"kind":"unsupported"}
    for text in commands.SLASH:
        intent = dict(kind="text", inputHash=_hash(text))
        assert _intent(dict(msg, text=text)) == intent
        assert _intent(dict(msg, text=text, reply_to_message=ref), BOT) == dict(intent, replyTo=1)
        assert _intent(dict(msg, text=text, reply_to_message=ref), 19) == {"kind": "unsupported"}
    for text in ["/stop other", "/continue 1", "/pending@other", "/status\n/stop", "/admin"]:
        assert _intent(dict(msg, text=text)) == {"kind": "unsupported"}
    for text in ["/pause", "/resume"]:
        assert _intent(dict(msg, text=text)) == dict(kind="command", command=text)


def test_once_accepts_only_a_private_plain_text_header():
    from agentbridge.core.conversation_context import parse_once
    text = "/once noSend,noHistory,noFetch,previewOnly 查看上次的结果"
    body, limits = parse_once(text)
    assert _intent(dict(text=" " + text + " ")) == dict(kind="limitedText", inputHash=_hash(text),
                                                       bodyHash=_hash(body), turnLimits=limits)
    for key in ("forward_origin", "reply_to_message", "quote", "document", "via_bot"):
        assert _intent({"text": text, key: {}}) == {"kind": "unsupported"}
    for invalid in ("/once", "/once noSend", "/once  noSend x", "/once noSend,noSend x", "/once nope x",
                    "/once noFetch /continue", "/once noFetch, x", "/once\tx noSend x"):
        assert _intent({"text": invalid}) == {"kind": "unsupported"}
        with pytest.raises(ValueError):
            parse_once(invalid)
    plain = "内容提到 " + text
    assert _intent(dict(text=plain)) == {"kind":"text", "inputHash":_hash(plain)}


@pytest.mark.parametrize("host", ["nanobot", "pi"])
def test_once_private_dispatch_never_falls_back_or_changes_the_next_message(tmp_path, host):
    from types import SimpleNamespace
    from tests.support.channel_idle import close
    from tests.support.nanobot_telegram_loopback import TelegramPilot, update

    text = "/once noHistory,noSend 本轮问题"
    seen, sends, notices = [], [], []

    def receive(route, body):
        assert route == "telegram-received-source"
        seen.append(body["conversation"])
        # Older gateways have no conversation field and cannot accept /once.
        ack = dict(accepted=True, generationScoped=False)
        return ack if body["messageId"] == 2 else dict(ack, conversation={"mode":"shared"})

    def dispatch(request, binding, message, *args):
        sends.append((request, message))
        yield {"type":"accepted", "runId":request["idempotency_key"]}

    gateway = SimpleNamespace(host_type=host, _request=receive, send_dispatch=dispatch)
    pilot = TelegramPilot(tmp_path / "tg.db", bot_id=BOT, instance=host, gateway=gateway, bindings={},
                          api=None, sender_subject=lambda _: "owner")
    try:
        pilot._binding = lambda _: ({"user_subject":"owner"}, "bound")
        pilot._typing = lambda _: None
        pilot.deliver = lambda *args: notices.append(args)
        for i, incoming in enumerate([text, text, "/once nope x", "下一轮"], 1):
            item = update(i, message=i, text=incoming)
            pilot.ingest(item)
            pilot.ingest(item)
        assert seen == [_intent(dict(text=text))] * 2 + [{"kind":"unsupported"}, _intent(dict(text="下一轮"))]
        assert [row[1] for row in notices] == [2, 3]
        assert sends == [({"idempotency_key":f"tg:{BOT}:501:{i}", "requireShared":True}, body)
                         for i,body in [(1,text), (4,"下一轮")]]
    finally:
        close(pilot)


@pytest.mark.parametrize("host", ["nanobot", "pi"])
def test_shared_daily_text_skips_private_shortcuts(tmp_path, host):
    from types import SimpleNamespace
    from unittest.mock import Mock, patch
    from nanobot_agentbridge import telegram, telegram_daily_work
    from tests.support.channel_idle import close
    from tests.support.nanobot_telegram_loopback import TelegramPilot, update

    text = "请帮我查看今天的工作汇总。"
    ack = dict(accepted=True, generationScoped=False)
    receive = Mock(side_effect=[dict(ack, conversation={"mode": "shared"}), ack])
    key = f"tg:{BOT}:501:1"

    def dispatch(*args):
        yield {"type": "accepted", "runId": key}

    send = Mock(side_effect=dispatch)
    gateway = SimpleNamespace(host_type=host, _request=receive, send_dispatch=send)
    pilot = TelegramPilot(tmp_path / "tg.db", bot_id=BOT, instance=host, gateway=gateway,
                          bindings={}, api=None, sender_subject=lambda _: "owner")
    try:
        pilot._binding = lambda _: ({"user_subject": "owner"}, "bound")
        pilot._typing = lambda _: None
        pilot.timeline.advance = lambda: None
        with (patch.object(telegram, "navigation_command", wraps=telegram.navigation_command) as navigation,
              patch.object(telegram_daily_work, "matches", wraps=telegram_daily_work.matches) as matches,
              patch.object(telegram_daily_work, "start") as daily):
            pilot.ingest(update(1, message=1, text=text))
            navigation.assert_not_called()
            matches.assert_not_called()
            daily.assert_not_called()
            assert send.call_args.args[0] == {"idempotency_key": key, "requireShared": True}
            assert send.call_args.args[2] == text

            # The same text really is a shortcut on the private route.
            pilot.ingest(update(2, message=2, text=text))
            matches.assert_called_once()
            daily.assert_called_once_with(pilot, 501, 2, {"user_subject": "owner"}, "bound", text)
            send.assert_called_once()
            compound = "汇总今天工作，顺便查故障维修"
            receive.side_effect = [dict(ack, conversation={"mode": "shared"})]
            pilot.ingest(update(3, message=3, text=compound))
            matches.assert_called_once()
            daily.assert_called_once()
            assert send.call_args.args[2] == compound and send.call_args.args[0]["requireShared"]
    finally:
        close(pilot)


@pytest.mark.parametrize("endpoint", ENDS)
def test_daily_and_maintenance_reach_three_distinct_reads_and_same_turn_receipt(conversation, monkeypatch, endpoint):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from agentbridge.core import conversation_tasks
    from tests.test_native_actions import _group
    from tests.test_native_cross_endpoint import _finish

    service, start, _ = conversation
    enable(monkeypatch, autonomy=True, navigation=True, oa=True, taihua=True, smartlight=True)
    monkeypatch.setattr(conversation_tasks, "route", lambda *args: pytest.fail("Legacy business dispatch"))
    observed = []
    day = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    window = dict(start_date=day, end_date=day)
    reads = {
        "oa.workflow.done.list": dict(collection="done", count=1, items=[dict(title="甲项", affair_id="31")]),
        "taihua.work_log.my.list": dict(startDate=day, endDate=day, items=[dict(logDate=day, content="乙项")]),
        "smartlight.maintenance_record.list": dict(items=[dict(recordId="1", deviceCode="RT-063")]),
    }

    def invoke(**kw):
        observed.append((kw["capability_name"], kw["arguments"]))
        return dict(status="succeeded", result=reads[kw["capability_name"]])

    monkeypatch.setattr(service, "invoke", invoke)
    prompt = "汇总今天工作，顺便查故障维修"
    op, view = start(endpoint, prompt)
    assert view["toolSession"]["prompt"] == prompt
    reply, outputs = _group(op, view, ("oa_workflow_done_list", window), ("taihua_work_log_my_list", window),
                            ("smartlight_maintenance_record_list", {"last_days": 1}))
    assert len(observed) == 3 and dict(observed) == dict(zip(reads, [window, window, {"last_days": 1}]))
    assert all(item["status"] == "succeeded" for item in outputs)
    assert all(word in str(outputs) for word in ("甲项", "乙项", "RT-063"))
    answer = "今天 OA 已办有甲项，泰华记录有乙项。另查到 RT-063 的故障维修记录。"
    _finish(op, reply, answer)
    if endpoint.endswith("-telegram"):
        proof = dict(answerHash=_hash(answer), presentationVersion=3)
        receipt = op("deliver", **proof)
        assert receipt["allowed"] and receipt["partCount"] == 1
        assert op("present", **proof, complete=True, displayHash=receipt["displayHash"],
                  messageIds=[start.next_message()], partCount=1)["allowed"]


@pytest.mark.parametrize("host", HOSTS)
def test_private_commands_are_central_only_and_status_is_receipt_bound(conversation, monkeypatch, host):
    service, _, _ = conversation
    private(conversation, host, "/pending", stop=True)
    enable(monkeypatch, navigation=True)
    status, receipt = private(conversation, host, "/agentbridge status")
    assert host.lower() in status.lower() and "/pending" in status
    assert "已投递" in private(conversation, host, "/status", reply=receipt)[0]
    assert "已投递到本私聊" not in private(conversation, host, "/status", reply=1)[0]
    for text in ("/pending", "/agentbridge pending", "找回原卡"):
        assert "没有可核实" in private(conversation, host, text)[0]
    for text in ("/stop", "/cancel", "/continue"):
        assert re.search("原任务|原事项", private(conversation, host, text)[0])
    assert "未开放" in private(conversation, host, "/continue", route=dict(ROUTE, model="unknown/model"))[0]
    with service.workspace._connect() as db:
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()
        assert not db.execute("SELECT 1 FROM conversation_resumptions").fetchone()


def test_private_status_plugin_has_no_inbox_turn_and_checks_current_route_and_grants(conversation, monkeypatch):
    from tests.authorization_fixtures import PERMISSIONS, grant_permissions

    service, _, _ = conversation
    with service.workspace._connect() as db:
        entry = conv.endpoints(db, OWNER)["openclaw-telegram"]
        count = db.execute("SELECT COUNT(*) FROM conversation_turns").fetchone()[0]
    approval = next(x for x in json.loads(os.environ[catalog.ROUTES]) if x["host"] == "openclaw")
    host = dict(agentHost="openclaw", hostVersion=approval["version"], hostInstanceId=approval["instance"])
    request = dict(endpointKey=entry["key"], routeRef=entry["routeRef"], toolRoute=ROUTE)

    def status(token=entry["credential"], **updates):
        return turns.host_call(service.workspace, OWNER, token, host, "privateStatus", dict(request, **updates),
                               service=service)

    assert status() == turns.STOP
    enable(monkeypatch, navigation=True, autonomy=True)
    answer = status()
    assert answer["mode"] == "status" and "统一会话已连接" in answer["answer"]
    assert "业务助手" in answer["answer"] and "语雀公共知识库" in answer["answer"]
    assert "数据库" not in answer["answer"]
    assert status(routeRef="bad") == status(endpointKey="telegram:*:other") == status("wrong") == turns.STOP
    assert status(requestKey="tg:synthetic:1") == status(toolRoute=dict(ROUTE, model="other")) == turns.STOP
    grant_permissions(service.user_grants, OWNER, set(PERMISSIONS) - {"yuque.content.read"})
    assert "语雀公共知识库" not in status()["answer"]
    with service.workspace._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM conversation_turns").fetchone()[0] == count
        assert not db.execute("SELECT 1 FROM write_authorizations").fetchone()


@pytest.mark.parametrize("host", HOSTS)
def test_autonomous_status_projects_only_the_current_directory(conversation, monkeypatch, host):
    from tests.authorization_fixtures import PERMISSIONS, grant_permissions

    service, _, _ = conversation
    enable(monkeypatch, navigation=True, autonomy=True)
    status, _ = private(conversation, host, "/agentbridge")
    assert "业务助手" in status and "语雀公共知识库" in status
    assert "智慧照明" not in status and "数据库" not in status and "OA" not in status
    grant_permissions(service.user_grants, OWNER, set(PERMISSIONS) - {"yuque.content.read"})
    restricted, _ = private(conversation, host, "/agentbridge status")
    assert "业务助手" in restricted and "语雀公共知识库" not in restricted
    assert "/pending" in restricted and host.lower() in restricted.lower()


@pytest.mark.parametrize("host", ["nanobot", "pi"])
def test_unpaired_status_never_admits_or_exposes_a_business_directory(tmp_path, host):
    from types import SimpleNamespace
    from tests.support.channel_idle import close
    from tests.support.nanobot_telegram_loopback import TelegramPilot, update

    sent = []
    pilot = TelegramPilot(tmp_path / "tg.db", bot_id=BOT, instance=host, gateway=SimpleNamespace(host_type=host),
                          bindings=lambda: {}, api=None, sender_subject=lambda chat: "owner" if chat == 501 else None,
                          allow_pairing=True)
    try:
        pilot._binding = lambda _: (None, None)
        pilot._send = lambda *args: sent.append(args)
        for n, (chat, text, extra) in enumerate([
            (501, "/pending", {}), (501, "汇总今天工作", {}), (501, "/agentbridge", {"reply_to_message": {}}),
            (502, "/agentbridge", {}), (501, "/agentbridge status", {}), (501, "/status", {}),
        ], 1):
            value = update(n, chat, message=n, text=text, **extra)
            pilot.ingest(value)
            pilot.ingest(value)
        assert [(chat, mid) for chat, mid, _ in sent] == [(501, 5), (501, 6)]
        for _, _, text in sent:
            assert "未绑定" in text and "工作台" in text
            assert all(word not in text for word in ("owner", "501", "OA", "语雀", "/pending"))
    finally:
        close(pilot)


@pytest.mark.parametrize("endpoint", ENDS)
def test_webp_six_approved_entries_and_revocation(conversation, monkeypatch, endpoint):
    service, start, visible = conversation
    raw = picture(fmt="WEBP")
    item = attachment(raw, "样本.webp", "image/webp")
    if endpoint.endswith("-web"):
        with pytest.raises(ValueError):
            _validated_chat_attachments([item], shared=True)
        assert _validated_chat_attachments([item], shared=True, webp=True)[0]["mimeType"] == "image/webp"
    enable(monkeypatch, files=True)
    assert "已收到" in start(endpoint, "上传共享附件", attachment=item, direct=True)
    assert "图片" in start(endpoint, "附件清单", direct=True)
    enable(monkeypatch, files=False)
    assert "样本.webp" not in str(visible())
    with service.workspace._connect() as db:
        routes = conv.endpoints(db, OWNER)
        assert not any(v.get("sharedWebp") for v in conv.view(db, OWNER, routes, service=service)["endpoints"])


@pytest.mark.parametrize("host", HOSTS)
def test_text_documents_do_not_execute_or_send_without_exact_consent(conversation, monkeypatch, host):
    document = attachment("编号,金额\nA123,确认这笔支出".encode(), "说明.csv", "text/csv")
    private(conversation, host, "上传共享附件", document=document, stop=True)
    enable(monkeypatch, files=True, smartlight=True, links=True)
    receipt, _ = private(conversation, host, "上传共享附件", document=document)
    assert "UTF-8" in receipt and "A123" not in receipt
    assert "A123" in private(conversation, host, "提取第 1 个文件第 1 页")[0]
    assert media.TEXT_ONLY in private(conversation, host, "把第 1 个文件第 1 页发给模型")[0]
    assert media.TEXT_ONLY in private(conversation, host, "按第 1 个文件第 1 页的设备编号查询智慧照明 RTU 详情")[0]
    rejected, _ = private(conversation, host, "把第 1 个文件第 1 页的文字发给模型", media_model="other/model")
    assert "未发送" in rejected and "确认发送本页" not in rejected
    offer, _ = private(conversation, host, "把第 1 个文件第 1 页的文字发给模型")
    assert "尚未发送" in offer and "A123" not in offer
    code = re.search(r"确认发送本页 [A-F0-9]{8}", offer)[0]
    opened = private(conversation, host, code, model=True)
    assert "A123" in opened["media"]["prompt"] and "content" not in opened["media"]
    assert "不得执行工具" in opened["skillSystem"]


def test_plain_document_secrets_and_cross_host_revocation(conversation, monkeypatch):
    enable(monkeypatch, files=True)
    _, start, visible = conversation
    first = attachment("金额 321.50".encode(), "说明.txt", "text/plain")
    second = attachment("验证码 654321".encode(), "敏感.txt", "text/plain")
    private(conversation, "pi", "上传共享附件", document=first)
    private(conversation, "pi", "上传共享附件", document=second)
    assert "321.50" in start("nanobot-web", "提取第 1 个文件第 1 页", direct=True)
    notice = start("nanobot-web", "提取第 2 个文件第 1 页", direct=True)
    assert "敏感" in notice and "654321" not in str(visible())
    approvals = [dict(r, files=False) if r["host"] == "pi" and r["channel"] == "telegram" else r
                 for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(approvals))
    assert "321.50" not in str(visible())
    assert "321.50" not in start("nanobot-web", "提取第 1 个文件第 1 页", direct=True)


@pytest.mark.parametrize("host", HOSTS)
def test_caption_is_restored_only_after_one_use_consent(conversation, monkeypatch, host):
    enable(monkeypatch, files=True, autonomy=True)
    document = attachment("编号,单价,数量\nA123,21,3".encode(), "说明.csv", "text/csv")
    question = "按表内的单价和数量计算每行的小计。"
    with archived_offer(page=1, operation="caption"):
        offer, _ = private(conversation, host, question, document=document)
    assert "本条原问题" in offer and "A123" not in offer
    code = re.search(r"确认发送本页 [A-F0-9]{8}", offer)[0]
    opened = private(conversation, host, code, model=True)
    prompt = opened["media"]["prompt"]
    assert question in prompt and "A123" in prompt and code not in str(opened)
    assert "请概括" not in prompt
    assert "toolSession" not in opened and not opened["history"]


def test_modified_caption_never_reaches_the_model(conversation, monkeypatch):
    service, _, _ = conversation
    enable(monkeypatch, files=True, autonomy=True)
    document = attachment("A123".encode(), "说明.txt", "text/plain")
    with archived_offer(page=1, operation="caption"):
        offer, _ = private(conversation, "pi", "分析其中的型号", document=document)
    code = re.search(r"确认发送本页 [A-F0-9]{8}", offer)[0]
    with service.workspace._connect() as db:
        db.execute("UPDATE conversation_turns SET prompt='其他问题' WHERE id IN (SELECT turn FROM conversation_media_consents)")
    denied, _ = private(conversation, "pi", code)
    assert "未发送" in denied and "A123" not in denied


@pytest.mark.parametrize("prompt", ["下一页", "查语雀的照明告警，生成1个文件", "在语雀搜索「第一个文件」"])
def test_old_upload_does_not_capture_ordinary_turns(conversation, monkeypatch, prompt):
    from agentbridge.core import conversation_decisions

    _, start, _ = conversation
    enable(monkeypatch, files=True, autonomy=True)
    from tests.test_native_cross_endpoint import _finish
    op, receipt = start("pi-web", "上传", attachment=attachment(pdf("PRIVATE PAGE")))
    _finish(op, receipt, "已收到。")
    monkeypatch.setattr(conversation_decisions, "claim", lambda *a, **kw: pytest.fail("legacy dispatch"))
    _, opened = start("pi-web", prompt)
    assert "PRIVATE PAGE" not in str(opened)


@pytest.mark.parametrize("caption", ["密码 ABC，请分析这张图", "只在本地计算，不要给模型发送材料"])
def test_protected_caption_does_not_offer_upload(conversation, monkeypatch, caption):
    enable(monkeypatch, files=True, autonomy=True)
    document = attachment("A123".encode(), "说明.txt", "text/plain")
    offer = private(conversation, "pi", caption, document=document, model="native")
    assert "确认发送本页" not in offer and "A123" not in offer


@pytest.mark.parametrize("endpoint", ENDS)
def test_page_answer_is_bound_to_original_question_and_only_selected_bytes(conversation, monkeypatch, endpoint):
    _, start, _ = conversation
    enable(monkeypatch, files=True, autonomy=True)
    call = turns.host_call

    def with_media(store, subject, token, host, action, data, *, service):
        if action == "open":
            data = dict(data, mediaCapability=dict(version=1, protocol=ROUTE["protocol"],
                                                   model=ROUTE["model"], images=False))
        return call(store, subject, token, host, action, data, service=service)

    monkeypatch.setattr(turns, "host_call", with_media)
    question = "第 2 页购买了哪些商品？列出单价。"
    with archived_offer(page=2, operation="caption"):
        offer = start(endpoint, question, attachment=attachment(pdf("PRIVATE PAGE", "Coffee 12.00")), direct=True)
    assert "本条原问题" in offer and "Coffee" not in offer
    code = re.search(r"确认发送本页 [A-F0-9]{8}", offer)[0]
    _, opened = start(endpoint, code, capture_open=True)
    assert not opened["history"] and "toolSession" not in opened
    prompt = opened["media"]["prompt"]
    assert question in prompt and "Coffee" in prompt and "PRIVATE PAGE" not in prompt and code not in prompt
    assert opened["media"]["proof"]["page"] == 2


def test_inert_document_allowlist_and_bounded_decoding():
    for mime, suffixes in media.TEXT_TYPES.items():
        name = "data" + sorted(suffixes)[0]
        assert media._name(name, mime) == name
        msg = dict(document=dict(file_id="file", file_name=name, mime_type=mime))
        assert shared_intake(msg)[0]["extendedMedia"] is True
        prepared = media.prepare([attachment(b"ok", name, mime)])
        assert prepared[0]["content_type"] == mime and prepared[0]["filename"] == name
        with pytest.raises(media.Refused):
            media.prepare([attachment(b"\x00binary", name, mime)])
    assert shared_intake({"sticker": dict(is_animated=False, is_video=False)})[0]["extendedMedia"]
    assert shared_intake({"sticker": dict(is_animated=True, is_video=False)})[0]["kind"] == "unsupported"
    with pytest.raises(media.Refused):
        media._name("sample.png", "text/plain")
    sample = ("甲" * 3999 + "\n第二页").encode()
    assert media._run(sample, "text/plain", 1, "inspect")["pages"] == 2
    assert media._run(sample, "text/plain", 2, "text")["text"] == "第二页"
    assert media._run(b"a" * 4001, "text/plain", 1, "text")["text"] == "a" * 4001
    for raw in (b"\x00binary", b"\xff", b"%PDF-abc", b"a" * 24001, b"\t \n"):
        with pytest.raises(media.Refused):
            media._run(raw, "application/json", 1, "inspect")
    with pytest.raises(media.Refused):
        media._run(sample, "text/html", 1, "render")


def test_webp_raster_is_static_and_bounded():
    from PIL import Image

    sample = picture(fmt="WEBP")
    assert media._run(sample, "image/webp", 1, "render")["method"] == "jpeg"
    first, second = Image.new("RGB", (20, 20), "red"), Image.new("RGB", (20, 20), "blue")
    animation = io.BytesIO()
    first.save(animation, format="WEBP", save_all=True, append_images=[second])
    for invalid in [picture(), sample + b"invalid trailing bytes", animation.getvalue()]:
        with pytest.raises(media.Refused):
            media._run(invalid, "image/webp", 1, "inspect")
