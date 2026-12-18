"""Daily views of a server-verified OA/Taihua comparison, with no write authority."""
from __future__ import annotations

from collections import Counter, defaultdict
import unicodedata

from agentbridge.core.transforms import _is_automatic_item, selected_work_log_draft
from agentbridge.workspace.daily_comparison import _REFERENCE, _local_day


_LABELS = {
    "recorded": "已记录的工作",
    "linked": "已关联日志的 OA 事项",
    "candidate": "待本人确认",
    "suggested": "建议补充",
    "excluded": "未纳入草稿",
}
_ROLES = {"done": "已办", "sent": "已发"}
_LOG_REASONS = {"linked": "已关联 OA 事项。", "candidate": "有相似的 OA 事项。"}


def _complete(report):
    """Require all three sources, including the *empty* ones, before offering a draft."""
    sources = report["sources"]
    if (report["status"] != "complete" or report["readOnly"] is not True
            or report["timeZone"] != "Asia/Shanghai" or len(sources) != 3
            or {s["key"] for s in sources} != {"done", "sent", "logs"}):
        return False
    actual = Counter()
    for group in report["items"]:
        if group["state"] not in {"linked", "candidate", "unmatched"}:
            return False
        actual["logs"] += len(group["logs"])
        for row in group["oa"]:
            if row["collection"] not in _ROLES or _local_day(row["time"]) != report["date"]:
                return False
            actual[row["collection"]] += 1
    return all(s["status"] == "complete" and type(s["count"]) is int
               and s["count"] == actual[s["key"]] for s in sources)


def _log_list(refs):
    ordered = sorted(refs, key=lambda ref: int(ref[1:]))
    return "、".join(ordered[:5]) + (f" 等 {len(refs)} 条" if len(refs) > 5 else "")


def _classify(rows, states, group_refs, mentions, complete):
    # A shared identifier in done and sent is a single draft choice only when
    # the descriptions agree. A title match by itself never establishes a link.
    if (len({(r["title"], r.get("category") or "") for r in rows}) != 1
            or len({r["collection"] for r in rows}) != len(rows)):
        return "excluded", "同一事项编号的记录有冲突，请先核对来源。"
    if any(_is_automatic_item(title=r["title"], category=r.get("category") or "") for r in rows):
        return "excluded", "系统通知或自动记录。"
    if "linked" in states and mentions:
        return "linked", f"日志 {_log_list(mentions)} 已明确引用此事项。"
    if mentions or "linked" in states:
        return "excluded", "日志中已出现该编号，无法唯一对应，请核对原记录。"
    if not complete:
        return "candidate", "来源未查全，当前仅供核对。"
    if any(len(r["title"]) > 240 or len(r.get("category") or "") > 120 for r in rows):
        return "excluded", "标题或分类过长，无法完整生成草稿。"
    if "candidate" in states:
        return "candidate", f"相似日志组包含 {_log_list(group_refs)}，请确认仍需补充后再选择。"
    return "suggested", "未找到明确对应的日志，请确认是否需要补充。"


def _project(report):
    complete = _complete(report)
    sections = {key: {"key": key, "label": label, "items": []} for key, label in _LABELS.items()}
    groups = report["items"]
    recorded = [(log, g["state"]) for g in groups for log in g["logs"]]
    recorded.sort(key=lambda pair: (pair[0].get("project") or "", pair[0].get("time") or "", pair[0]["id"]))
    log_refs = {}
    mentions = defaultdict(set)
    for index, (log, state) in enumerate(recorded, 1):
        ref = log_refs[log["id"]] = f"L{index}"
        project = log.get("project") or ""
        for ident in _REFERENCE.findall(unicodedata.normalize("NFKC", log["content"])):
            mentions[ident].add(ref)
        sections["recorded"]["items"].append({
            "ref": ref, "title": f"{project or '未标注项目'} · {log['hours']:g} 小时",
            "detail": log["content"], "source": f"泰华日志 {log['id']}", "project": project,
            "selectable": False, "reason": _LOG_REASONS.get(state, "未核实对应的 OA 事项。"),
        })

    by_id = defaultdict(list)
    for group in groups:
        related = [log_refs[log["id"]] for log in group["logs"]]
        for entry in group["oa"]:
            by_id[entry["id"]].append((entry, group["state"], related))

    # Keep category and role together within each section and give every
    # displayed OA item one deterministic short reference across all channels.
    ordered = defaultdict(list)
    for ident, observations in by_id.items():
        rows = sorted((obs[0] for obs in observations), key=lambda row: row["collection"])
        states = {obs[1] for obs in observations}
        related = {ref for _, _, labels in observations for ref in labels}
        section, reason = _classify(rows, states, related, mentions[ident], complete)
        roles = "、".join(_ROLES[r["collection"]] for r in rows)
        categories = "、".join(dict.fromkeys(r["category"] for r in rows if r.get("category")))
        dates = " · ".join(("处理 " if r["collection"] == "done" else "发起 ") + r["time"] for r in rows)
        item = {
            "title": " / ".join(dict.fromkeys(r["title"] for r in rows)),
            "detail": " · ".join(filter(None, (categories, dates))),
            "source": f"OA {roles} · 事项编号 {ident}", "project": "",
            "selectable": complete and section in {"candidate", "suggested"}, "reason": reason,
        }
        ordered[section].append((categories, rows[0]["collection"], ident, item, rows[0]))

    choices = {}
    number = 0
    for key, section in sections.items():
        for _, _, _, item, row in sorted(ordered[key]):
            number += 1
            item["ref"] = f"A{number}"
            section["items"].append(item)
            if item["selectable"]:
                choices[item["ref"]] = row
    return {"sections": list(sections.values()),
            "counts": {k: len(v["items"]) for k, v in sections.items()}}, choices


def project_day(report):
    """Project only comparison fields already authorized for this account."""
    return _project(report)[0]


def selected_rows(report, refs):
    """Resolve explicit selections again from server evidence. No client text is accepted."""
    if (not isinstance(refs, list) or not 1 <= len(refs) <= 20
            or not all(isinstance(ref, str) for ref in refs) or len(set(refs)) != len(refs)):
        raise ValueError("请选择 1 至 20 个不重复的 OA 事项。")
    _, choices = _project(report)
    if not all(ref in choices for ref in refs):
        raise ValueError("来源不完整或选择已失效，请重新核对工作汇总。")
    return [{"collection": row["collection"], "id": row["id"], "time": row["time"],
             "title": row["title"], "category": row.get("category") or ""}
            for row in (choices[ref] for ref in refs)]


def preview_day(report, refs):
    """Produce the same deterministic text that a later fill must verify."""
    return selected_work_log_draft(selected_rows(report, refs))
