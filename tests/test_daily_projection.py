"""Daily summary and selected work-log draft over real comparison projections."""
from copy import deepcopy

import pytest

from agentbridge.workspace.daily_comparison import _groups, compare_day
from agentbridge.workspace.daily_projection import preview_day, project_day, selected_rows
from tests.test_workspace_daily_comparison import DAY, _entry, _log, workspace


def _sections(report):
    result = project_day(report)
    by_section = {s["key"]: s["items"] for s in result["sections"]}
    assert list(by_section) == ["recorded", "linked", "candidate", "suggested", "excluded"]
    assert result["counts"] == {key: len(items) for key, items in by_section.items()}
    items = [item for group in by_section.values() for item in group]
    assert len({item["ref"] for item in items}) == len(items)
    for item in items:
        assert type(item["selectable"]) is bool
        assert all(isinstance(item[k], str) for k in ("ref", "title", "source", "project", "detail", "reason"))
    return by_section


def test_summary_cites_authoritative_records_and_draft_only_uses_confirmed_items(workspace):
    service, account, data, calls = workspace
    data["done"].append(dict(_entry("done", "2468", "施工验收"), category="工程"))
    data["sent"].append(dict(_entry("sent", "1357", "自动生成的事项"), category="系统通知", is_automatic=True))
    data["logs"].append(dict(_log("log-3", "参加例会"), projectName="研发部", hours=1.5))
    report = compare_day(service, account, DAY, refresh=True)
    original = deepcopy(report)
    summary = _sections(report)
    assert [len(v) for v in summary.values()] == [3, 1, 1, 1, 1]
    meeting = next(item for item in summary["recorded"] if item["project"] == "研发部")
    assert "1.5 小时" in meeting["title"] and meeting["detail"] == "参加例会" and "log-3" in meeting["source"]
    linked, similar, missing, automatic = (summary[key][0] for key in ("linked", "candidate", "suggested", "excluded"))
    assert "已办" in linked["source"] and "12345" in linked["source"]
    assert "已发" in similar["source"] and "67890" in similar["source"]
    assert "工程" in missing["detail"] and "施工验收" in missing["title"]
    assert similar["selectable"] and missing["selectable"]
    assert not any(item["selectable"] for item in [linked, automatic, *summary["recorded"]])
    refs = [missing["ref"], similar["ref"]]
    chosen = selected_rows(report, refs)
    assert [row["id"] for row in chosen] == ["2468", "67890"]
    assert [row["collection"] for row in chosen] == ["done", "sent"]
    chosen[0]["title"] = "任意客户端文字"
    draft = preview_day(report, refs)
    assert "任意客户端文字" not in draft
    assert "处理《施工验收》" in draft and "发起《合成月度研发报告》" in draft
    assert draft.index("施工验收") < draft.index("合成月度研发报告")
    assert "自动生成的事项" not in draft and "合成采购申请" not in draft and "参加例会" not in draft
    assert report == original
    assert calls == [(k, DAY, DAY) for k in ("done", "sent", "logs")]
    for item in (meeting, linked, automatic):
        with pytest.raises(ValueError):
            preview_day(report, [missing["ref"], item["ref"]])
    # A log carrying these references is recognized during the next comparison.
    data["logs"].append(_log("log-4", draft))
    after = _sections(compare_day(service, account, DAY, refresh=True))
    assert len(after["linked"]) == 3
    assert not any(i["selectable"] for items in after.values() for i in items)
    with service.tasks._connect() as db:
        for table in ("field_submissions", "write_authorizations", "business_drafts", "agent_tasks"):
            assert not db.execute("SELECT 1 FROM " + table).fetchone()


def _row(ident, title, role="done", **fields):
    return {"collection": role, "id": ident, "title": title, "time": DAY + " 09:10", **fields}


def _report(rows, logs=()):
    sources = [{"key": k, "status": "complete", "count": sum(row["collection"] == k for row in rows)}
               for k in ("done", "sent")]
    sources.append({"key": "logs", "status": "complete", "count": len(logs)})
    return {"status": "complete", "readOnly": True, "date": DAY, "timeZone": "Asia/Shanghai",
            "sources": sources, "items": _groups(rows, list(logs))}


def test_duplicate_roles_conflicts_and_ambiguous_explicit_references():
    rows = [_row("a", "资料整理", "sent"), _row("a", "资料整理"),
            _row("b", "工程项目"), _row("b", "其他项目", "sent"),
            _row("c", "制度修订", "sent"), _row("c", "制度修订"),
            _row("d", "自动发起每周事项", is_automatic=True), _row("e", "工作项", is_automatic=True),
            _row("f", "采购"), _row("f", "采购", "sent", category="财务")]
    logs = [{"id": "daily", "content": "核实 OA 事项编号：c", "hours": 2.0}]
    report = _report(rows, logs)
    sections = _sections(report)
    assert _sections(_report(rows[::-1], logs)) == sections
    assert len(sections["excluded"]) == 5
    row, = sections["suggested"]
    assert "已办" in row["source"] and "已发" in row["source"]
    assert preview_day(report, [row["ref"]]).count("资料整理") == 1
    for excluded in sections["excluded"]:
        assert not excluded["selectable"]
        with pytest.raises(ValueError):
            preview_day(report, [excluded["ref"]])


def test_connected_records_cite_only_the_exact_logs_that_reference_each_item():
    rows = [_row("r1", "研发项目"), _row("r2", "审核文件")]
    logs = [{"id": "x", "content": "核对 OA 事项编号：r1 和 OA 事项编号：r2", "hours": 1},
            {"id": "y", "content": "复核 OA 事项编号：r2", "hours": 2}]
    first, second = _sections(_report(rows, logs))["linked"]
    assert "L1" in first["reason"] and "L2" not in first["reason"]
    assert "L1" in second["reason"] and "L2" in second["reason"]


def test_partial_or_inconsistent_coverage_is_not_evidence_of_omission():
    base = _report([_row("one", "核对采购记录")])
    assert _sections(base)["suggested"][0]["selectable"]
    for change in (
        lambda r: r.update(status="partial"),
        lambda r: r["sources"][2].update(status="unavailable"),
        lambda r: r["sources"].pop(),
        lambda r: r["sources"][1].update(count=False),
        lambda r: r["sources"][0].update(count=2),
        lambda r: r.update(date="2026-08-29"),
        lambda r: r.update(timeZone="UTC"),
        lambda r: r.update(readOnly=False),
    ):
        report = deepcopy(base)
        change(report)
        sections = _sections(report)
        assert not sections["suggested"]
        assert all(not item["selectable"] for group in sections.values() for item in group)
        with pytest.raises(ValueError):
            preview_day(report, ["A1"])
    assert not any(_sections(_report([])).values())


@pytest.mark.parametrize("refs", [None, [], "A1", [None], [True], [{}], ["A1", "A1"],
                                  ["A01"], ["a1"], ["L1"], ["A22"], [f"A{k + 1}" for k in range(21)]])
def test_selection_must_be_an_explicit_nonempty_bounded_list(refs):
    with pytest.raises(ValueError):
        preview_day(_report([_row(str(k), "同名不同编号") for k in range(21)]), refs)


def test_never_deliver_a_truncated_preview():
    report = _report([_row(str(i), "旅行" + "🌙" * 200) for i in range(7)])
    refs = [i["ref"] for i in _sections(report)["suggested"]]
    assert len(refs) == 7 and "旅行" in preview_day(report, refs[:1])
    with pytest.raises(ValueError):
        preview_day(report, refs)
    too_long = _report([_row("long", "字" * 241)])
    assert not _sections(too_long)["excluded"][0]["selectable"]


def test_verified_origin_can_leave_notifications_selectable(workspace):
    service, account, data, calls = workspace
    data["done"] = [dict(_entry("done", str(i), "修复系统通知重复发送"), category="自动触发")
                    for i in range(3)]
    data["done"][1]["is_automatic"] = False
    data["done"][2]["is_automatic"] = True
    data["done"].append(dict(data["done"][0]))
    data["sent"] = data["logs"] = []
    report = compare_day(service, account, DAY, refresh=True)
    sections = _sections(report)
    assert len(sections["excluded"]) == 1
    assert "自动记录" in sections["excluded"][0]["reason"]
    draft = preview_day(report, [r["ref"] for r in sections["suggested"]])
    assert draft.count("修复系统通知重复发送") == 2
