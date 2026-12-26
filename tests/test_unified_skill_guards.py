"""User-specified constraints must hold before semantic actions are attempted."""
from datetime import datetime
from unittest.mock import patch

import pytest

from tests import test_conversation_proposals as cases

oa_lab = cases.oa_lab
NOW = datetime(2026, 8, 31, 10, tzinfo=cases._SHANGHAI).timestamp()


@pytest.mark.parametrize("button", [True, False], ids=["picker", "text"])
def test_disabled_turn_has_no_business_proposals(oa_lab, button):
    prompt = "帮我看看 OA 里有没有验收样本甲"
    choice = {"disabled": True} if button else None
    if not button:
        prompt = "本轮不使用任何助手，" + prompt
    _, opened = oa_lab.open_turn(prompt, choice=choice)
    assert opened["mode"] == "shared"
    assert not bool(opened.get("proposals")), "明确禁用助手的回合仍收到业务动作"


@pytest.mark.parametrize("action,arguments", [
    ("oa_pending_prepare", {"title_keyword": "样本一", "item_numbers": [2]}),
    ("oa_pending_prepare", {"title_keyword": "样本二"}),
    ("oa_pending_prepare", {"title_keyword": "样本一", "query": "样本二"}),
    ("oa_pending_prepare", {"item_numbers": [2]}),
    ("oa_pending_prepare", {"title_keyword": "样本", "item_numbers": [2]}),
    ("oa_pending_prepare", {"title_keyword": "样本一", "workflow_type": "leave"}),
    ("oa_pending_detail", {"title_keyword": "样本一", "item_number": 2}),
    ("oa_pending_detail", {"title_keyword": "样本一", "item_number": True}),
])
def test_disagreeing_title_and_number_must_not_prepare(oa_lab, action, arguments):
    req, first = oa_lab.open_turn("查询我的 OA 待办")
    assert "样本一" in first["directReply"] and "样本二" in first["directReply"]
    assert oa_lab.op(req, "finish", turnId=first["turnId"], snapshotId=first["snapshotId"],
                     answer=first["directReply"])["allowed"]
    req, second = oa_lab.open_turn("帮我把 OA 里样本一那条办一下")
    result = oa_lab.op(req, "propose", turnId=second["turnId"], snapshotId=second["snapshotId"],
                       proposal={"action": action, "arguments": arguments})
    assert result["mode"] == "direct" and "不一致" in result["directReply"]
    assert not oa_lab.oa.writes
    with oa_lab.service.tasks._connect() as db:
        assert db.execute("SELECT count(*) FROM write_authorizations").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM conversation_pending WHERE profile IN ('single','batch')").fetchone()[0] == 0, "范围冲突仍发起了待办准备"


def host_session(service, owner, token, monkeypatch):
    account = cases._create_account(service, user_subject=owner, username="reviewer",
                                    endpoint_key="web:openclaw:reviewer")
    eid, key = account["endpoint_id"], account["endpoint_key"]
    host = cases._openclaw_host()
    cases._negotiate_openclaw(service, owner, token, host)
    routes = {eid: dict(id=eid, instanceId="openclaw-default", channel="web", hostType="openclaw",
                        key=key, credential=token, generation="fixture", label="合成网页")}
    monkeypatch.setattr(cases.conv, "endpoints", lambda db, subject: routes if subject == owner else {})
    with cases.store_transaction(service.workspace) as db:
        cases.conv.initialize(db)
        cases.heads.initialize(db)
        cid = cases.conv.create(db, owner, "技能回归", routes, [eid])
        cases.conv.point(db, owner, "web", cid)
        cases.heads.activate(db, owner, routes)

    def propose(prompt, action, **args):
        req, opened = cases._enqueue_and_open(service, owner, cid, eid, key, host, token,
                                              prompt, proposal_protocol=1, created_ts=NOW)
        assert opened["mode"] == "shared"
        if action not in {a["action"] for a in opened.get("proposals", {}).get("actions", [])}:
            return opened
        return cases._host_op(service, owner, token, host, key, req, "propose",
                              turnId=opened["turnId"], snapshotId=opened["snapshotId"],
                              proposal={"action": action, "arguments": args})
    return propose


@pytest.mark.parametrize("prompt,day", [
    ("帮我复盘下合成日志库里人员编号 17 在 2026-08-30 的具体工作进展", "2026-08-29"),
    ("帮我复盘下人员编号 17 昨天的具体工作进展", "today"),
    ("帮我复盘下人员编号 17 在 2026-08-30 的具体工作进展，只看蓝湾项目", "yesterday"),
    ("帮我复盘下另一个库里人员编号 17 在 2026-08-30 的具体工作进展", "yesterday"),
    ("帮我复盘下合成日志库里人员编号 17 上周的具体工作进展", "2026-08-24"),
    ("帮我复盘下人员编号 17 的具体工作进展", "today"),
    ("帮我复盘下人员编号 17 昨天和今天的具体工作进展", "today"),
    ("帮我复盘下人员编号 17 昨天的工作进展，只查下午", "yesterday"),
], ids=["date", "relative-date", "unsupported-project", "unresolved-source",
        "week-vs-day", "missing-day", "multiple-days", "subday"])
def test_proposal_must_clarify_before_reading_out_of_scope(tmp_path, monkeypatch, prompt, day):
    service, owner = cases._service(str(tmp_path)), "log-fixture"
    token = cases.McpIdentityTokenStore(service.db_path).issue(
        user_subject=owner, expected_principal_ref=owner, ttl_seconds=3600)["token_id"]
    with cases.scenario(service, owner) as data:
        data.select({})
        propose = host_session(service, owner, token, monkeypatch)
        result = propose(prompt, "taihua_log_query", date=day, purpose="review", source_id=cases.SOURCE)
        reads = [q["arguments"].get("start_date") for q in data.queries
                 if q["capability"] == "database.logs.query"]
        assert not reads, f"需先澄清，已发起日志读取，起始日 {reads}"
        assert result.get("directReply") or result.get("allowed") is False


def test_draft_only_must_not_open_fill_card(monkeypatch):
    runner = cases.boundaries.PlanWriteBoundaryTests()
    runner.setUp()
    try:
        service, owner = runner.service, "user-a"
        propose = host_session(service, owner, runner.origin["token_id"], monkeypatch)
        service.skills.save("user:" + owner, {"oa-work-log": {"profiles": ["preview", "fill"]}},
                            expected_revision=0, actor="fixture", reason="验证预览限制")
        with patch.object(service.adapter, "invoke_capability", side_effect=runner.read):
            result = propose("昨天只要草稿，已办整理一下就行", "oa_work_log_prepare",
                             date="yesterday", collections=["done"], hours=1.5)
        assert runner.write.created_payload is None
        with service.tasks._connect() as db:
            assert db.execute("SELECT count(*) FROM write_authorizations").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM conversation_business_tasks WHERE kind='fill'").fetchone()[0] == 0, "只要草稿却创建了填写任务"
        assert result.get("directReply") or result.get("allowed") is False
    finally:
        runner.doCleanups()


@pytest.mark.parametrize("extra", [
    {"date": "today"}, {"collections": ["sent"]}, {"hours": 3}, {"project": "AB-02"}, {"hours": True},
    {"project": None}, {"collections": ["done", "sent", "other"]},
])
def test_fill_fields_cannot_be_replaced(monkeypatch, extra):
    runner = cases.boundaries.PlanWriteBoundaryTests()
    runner.setUp()
    try:
        service, owner = runner.service, "user-a"
        propose = host_session(service, owner, runner.origin["token_id"], monkeypatch)
        service.skills.save("user:" + owner, {"oa-work-log": {"profiles": ["preview", "fill"]}},
                            expected_revision=0, actor="fixture", reason="核验原话")
        args = dict(date="yesterday", collections=["done", "sent"], hours=1.5, project="AB-01")
        with patch.object(service.adapter, "invoke_capability", side_effect=runner.read) as read:
            result = propose("麻烦帮我把昨天的已办还有已发记成 1.5 小时日志卡片，项目选 AB-01",
                             "oa_work_log_prepare", **{**args, **extra})
            assert result.get("directReply") and not read.called
        with service.tasks._connect() as db:
            assert db.execute("SELECT count(*) FROM conversation_business_tasks").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM write_authorizations").fetchone()[0] == 0
    finally:
        runner.doCleanups()
