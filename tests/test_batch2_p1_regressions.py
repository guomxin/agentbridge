"""Batch 2 P1 regression tests: confirmation UX/reasons/zombie-clear/restore, Web->TG card mirroring,
attachment limits & cross-endpoint consumption & history retention, autonomous skills, sidebar search & TG auto-title.
"""
import base64
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import uuid4

import pytest

from agentbridge.core import conversation_actions as actions
from agentbridge.core import conversation_directory as directory
from agentbridge.core import conversation_presentation as presentation
from agentbridge.core import conversation_skills as skills
from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core import conversation_turns as turns
from agentbridge.core import conversations as conv
from agentbridge.core.store_transactions import store_transaction
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.native_tool_scenarios import OWNER, mark_rendered, workspace
from tests.support.shared_media_samples import attachment, pdf
from tests.support.web_items import post, present
from tests.test_native_actions import _group
from tests.test_native_cross_endpoint import ENDS, ROUTE, _checked, _finish, _hash, conversation  # noqa: F401
from tests.test_native_tool_oa import CONSENT, DETAIL, ITEM, SENT, _client, _ok


def test_confirmation_human_readable_summary_failure_reason_zombie_clear_and_result_restore(tmp_path, monkeypatch):
    from tests.support.native_actions import legacy_oa_offers
    legacy_oa_offers(monkeypatch)
    with workspace(tmp_path) as lab:
        client = _client(lab, monkeypatch)
        service = client.service
        monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True, oa=True, links=True)]))

        # 1. Human-readable title (no raw snake_case key) & summary (no raw JSON array brackets).
        client.open("查询已发事项详情" + CONSENT)
        with patch.object(service, "invoke", return_value=_ok(collection="sent", items=[ITEM])):
            listed, = client.call((SENT, {}))
            ref = dict(rowRef=listed["result"]["items"][0]["rowRef"])
            prop, = client.call((DETAIL, ref))
            assert prop["status"] == "confirmation_required"
        client.finish("待确认查看详情。")
        (item, body), = present(service, OWNER)
        assert "oa_workflow_detail_get" not in item["title"]
        assert "查看 OA 流程详情" in item["title"] and "已读" in item["title"]
        assert ITEM["title"] in item["summary"] and not item["summary"].startswith("[")

        # 2. Failed confirmed execution preserves real failure reason (e.g. login_required) instead of bare "未完成".
        with patch.object(service, "invoke", return_value={"status": "requires_user_action", "error": {"code": "LOGIN_REQUIRED"}}):
            res = post(service, OWNER, body, decision="confirm")
            assert res["state"] == "failed"
        (failed_item, _), = present(service, OWNER)
        assert failed_item["state"] == "failed"
        assert "OA" in failed_item["summary"] and "登录" in failed_item["summary"]

        # 3. Successful confirmed OA detail is human-readable AND restored into Turn 2 even without child objects!
        client.open("再次查询已发事项详情" + CONSENT)
        with patch.object(service, "invoke", return_value=_ok(collection="sent", items=[ITEM])):
            listed, = client.call((SENT, {}))
            ref = dict(rowRef=listed["result"]["items"][0]["rowRef"])
            client.call((DETAIL, ref))
        client.finish("请再次确认详情。")
        (_, body2), = present(service, OWNER)
        with patch.object(service, "invoke", return_value=_ok(collection="sent", source_item=ITEM, detail=dict(text="确认后的审批正文内容"))):
            res2 = post(service, OWNER, body2, decision="confirm")
            assert res2["state"] == "completed"
        (done_item, _), = present(service, OWNER)
        assert "确认后的审批正文内容" in done_item["summary"] and not done_item["summary"].startswith("{")
        mark_rendered(client)
        # Next turn restores confirmed detail resultRef into system prompt and read_result returns the full detail!
        opened2 = client.open("结合刚才确认的详情起草回复")
        sys_text = opened2["toolSession"]["system"]
        assert "本人已确认并看到的结果" in sys_text
        import re
        ref_match = re.search(r'"resultRef":"([0-9a-f]{32})"', sys_text)
        assert ref_match is not None
        detail_page, = client.call(("read_result", {"resultRef": ref_match.group(1)}))
        assert "确认后的审批正文内容" in str(detail_page)
        client.finish("已结合详情完成。")

        # 4. Precondition drift on authentic Confirm click transitions waiting -> expired (no zombie button).
        client.open("第三次查询已发事项详情" + CONSENT)
        with patch.object(service, "invoke", return_value=_ok(collection="sent", items=[ITEM])):
            listed, = client.call((SENT, {}))
            ref = dict(rowRef=listed["result"]["items"][0]["rowRef"])
            client.call((DETAIL, ref))
        client.finish("请第三次确认详情。")
        (item3, body3), = present(service, OWNER)
        # Precondition drift detected at preflight on an authentic click clears the zombie Confirm button!
        with patch.object(catalog, "preflight", side_effect=ValueError("stale target")):
            with pytest.raises(WorkspaceConflictError):
                post(service, OWNER, body3, decision="confirm")
        (expired_item, _), = present(service, OWNER)
        assert expired_item["state"] == "expired"
        assert "前置条件" in expired_item["summary"]


def test_telegram_tail_numbering_is_sequential_and_nanobot_accepts_json_and_webp():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"))
    from nanobot_agentbridge.telegram_files import _shared_body

    payload = b'{"ok":true}'
    from hashlib import sha256
    file_json = dict(id="f1", filename="draft.json", contentType="application/json",
                     contentBase64=base64.b64encode(payload).decode(), sha256=sha256(payload).hexdigest())
    assert _shared_body(file_json) == payload
    webp = b"RIFFxxxxWEBP"
    file_webp = dict(id="f2", filename="pic.webp", contentType="image/webp",
                     contentBase64=base64.b64encode(webp).decode(), sha256=sha256(webp).hexdigest())
    assert _shared_body(file_webp) == webp

    # Verify sequential tail numbering when card + real login precede a confirm item.
    with store_transaction(conv.WorkspaceStore if False else None) if False else patch.object(
        presentation, "_manifest", return_value=[[1, 1, "card"], [2, 1, None], [3, 1, "confirm"]]
    ):
        row = dict(id="t1", channel="telegram", host="pi", answer="正文")
        res = presentation.negotiate(None, row, dict(answerHash=presentation._hash("正文"), presentationVersion=3))
        assert res["allowed"] and res["tails"] == ["第1项：" + presentation._TAILS["confirm"]]


def test_attachment_turn_limits_cross_endpoint_confirm_and_history_visibility(conversation, monkeypatch):
    service, start, _ = conversation
    rules = [dict(item, autonomy=True, files=True) for item in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    orig = turns.host_call

    def with_cap(store, subject, token, host, action, data, *, service):
        if action == "open":
            data = dict(data, mediaCapability=dict(version=1, model=ROUTE["model"], images=True, protocol=ROUTE["protocol"]))
        return orig(store, subject, token, host, action, data, service=service)

    monkeypatch.setattr(turns, "host_call", with_cap)

    # 1. Uploading on Telegram with turnLimits={noSend: True} still exposes inspect_material (only disables send_original).
    doc = attachment(pdf("SPEC-9001 CONTENT"))
    op_tg, opened_tg = start("pi-telegram", "检查这份PDF", attachment=doc)
    assert "inspect_material" in {t["name"] for t in opened_tg["toolSession"]["tools"]}
    step, (prop,) = _group(op_tg, opened_tg, ("inspect_material", dict(selections=[dict(slot=1, pages=[1])])))
    assert prop["status"] == "confirmation_required"
    tg_answer = "请在工作台确认放行材料。"
    assert op_tg("finish", **_checked(op_tg, step), answer=tg_answer)["allowed"]
    proof = dict(answerHash=_hash(tg_answer), presentationVersion=3)
    delivered = op_tg("deliver", **proof)
    assert delivered["allowed"] and delivered["tails"]
    assert op_tg("present", **proof, displayHash=delivered["displayHash"], partCount=delivered["partCount"],
                 messageIds=[start.next_message()], complete=True)["allowed"]
    # Confirm in Web!
    (_, button), = present(service, OWNER)
    assert post(service, OWNER, button, decision="confirm")["state"] == "completed"

    # 2. Immediately continue on Web (different endpoint, same host/instance/model!) -> receives the released page!
    from tests.support.web_items import summarize
    op_web, opened_web = summarize(service, OWNER, start, "pi-web", "继续分析这份 PDF")
    assert "materials" in opened_web["toolSession"]
    assert "SPEC-9001 CONTENT" in opened_web["toolSession"]["materials"][0]["text"]
    _finish(op_web, opened_web, "PDF 中包含编号 SPEC-9001。")

    # 3. Turn 3 still sees Turn 2's answered media turn in history (no Turn-3 amnesia!).
    op_web2, opened_web2 = start("pi-web", "刚才那个编号是什么？")
    answers = [h["answer"] for h in opened_web2["toolSession"]["history"]]
    assert any("SPEC-9001" in a for a in answers), answers
    _finish(op_web2, opened_web2, "是 SPEC-9001。")


def test_preferred_method_keeps_profile_and_source_and_sidebar_search_finds_autonomous_turns(tmp_path, monkeypatch):
    with workspace(tmp_path) as lab:
        client = _client(lab, monkeypatch)
        service = client.service
        monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True, oa=True, links=True)]))

        # 1. Autonomous turn with tool provenance is searchable in sidebar directory search!
        client.open("核对星辰项目进度")
        client.call((catalog.PROFILE, {}))
        client.finish("星辰项目当前正常推进。")
        with store_transaction(client.store) as db:
            account = db.execute("SELECT account_id,user_subject FROM workspace_accounts WHERE state='active'").fetchone()
        hits = conv.workspace(client.store, dict(account), dict(desktop=1, action="directory", query="星辰项目"),
                              service=service)["items"]
        assert len(hits) == 1 and "星辰项目" in hits[0]["matchSnippet"]

        # 2. preferred_method preserves profile and source_id and guides search_context(kind='method').
        fake_skill = dict(id="log-review", name="日志核查", version="1.0.0", assigned=True, status="ready",
                          profiles=dict(review=dict(available=True, conversation_mode="logs", sources=["logs-db"])),
                          settings=dict(source_id="logs-db"))
        monkeypatch.setattr(skills, "shared_catalog",
                            lambda *a, **kw: dict(items=[fake_skill], source_names={"logs-db": "合成日志库"}))
        from types import SimpleNamespace
        claim = SimpleNamespace(
            row=dict(subject=OWNER),
            choice=dict(skill_id="log-review", version="1.0.0", profile="review", source_id="logs-db"),
            preference=None,
        )
        note = skills.preferred_method(service, claim)
        assert "log-review@1.0.0" in note and "模式：review" in note and "来源：logs-db" in note
        assert "search_context(kind='method'" in note


def test_telegram_first_turn_auto_titles_placeholder_conversation(conversation):
    service, start, _ = conversation
    with store_transaction(service.workspace) as db:
        db.execute("UPDATE conversation_directory SET source='placeholder'")
        db.execute("UPDATE conversations SET title='新对话'")
    op, opened = start("pi-telegram", "你好")
    _finish(op, opened, "你好！")
    with store_transaction(service.workspace) as db:
        title, source = db.execute(
            "SELECT c.title, d.source FROM conversations c JOIN conversation_directory d ON d.conversation=c.id"
        ).fetchone()
    assert source == "auto" and title.startswith("新对话 · ")
