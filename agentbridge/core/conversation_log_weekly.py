"""Closed, read-only weekly drafts and explicit follow-up checks.

No additional assistant, SQL or task is selected. A citation addresses one
verified parent in this turn, never a log ID supplied by an answer or client.
"""

from datetime import date, datetime, timedelta
from hashlib import sha256
import json
import re
from zoneinfo import ZoneInfo

from . import conversation_skill_logs as logs, skill_turn
from .business_skills import SkillRejected
from .chat_mirror import public_mirror_text
from .conversation_controls import enabled
from .conversation_log_excerpts import CAUTION, category as _category, lines as _lines
from .skill_observations import record_round


_SCOPE = (
    "请指定一个已授权来源和一个人员编号。例如“请根据来源____中人员编号____上周的工作日志生成周报草稿”。"
    "要核对后续，请明确写“核对上周工作日志，补查本周日志核对后续”。"
)
_DRAFT = re.compile(
    r"(?:请)?(?:帮我)?(?:根据|依据|基于|把|将|用|按|汇总|总结|整理)?(?P<scope>.*?)"
    rf"(?P<week>上周|本周|这周|{logs.FIXED_WEEK})的?(?:全部|所有)?(?:工作)?日志[,]?"
    r"(?:生成|起草|整理成|整理为|写成|写|拟)(?:一份)?周报(?:草稿|初稿)?[。!]?"
)
_COMPARE = re.compile(
    r"(?:请)?(?:帮我)?(?:核对|复核|查看|查询|总结|汇总|根据|按|读取)?(?P<scope>.*?)"
    rf"(?P<week>上周|{logs.FIXED_WEEK})的?(?:全部|所有)?(?:工作)?日志"
    r'(?:(?:中)?的?(?P<kind>事项|关键词|工单号|工单)[「“"](?P<word>[\u4e00-\u9fffA-Za-z0-9_-]{2,40})[」”"])?'
    r"[,。;]?(?:并|再|然后)?"
    rf"补查(?P<next>本周|这周|{logs.FIXED_WEEK})的?(?:工作)?日志[,]?(?:核对|复核|核实|查看)?(?:后续|进展|后续进展)?[。!]?"
)
CITATION = re.compile(r"(?:请)?(?:查看|复核|核对)(?:周报|补查)?(?:的)?依据(?:第)?([1-9][0-9]{0,3})(?:条)?[。!]?")
_FAILED = "没有取得完整且可核对的日志，未生成周报或后续结论。请核对来源、范围和权限。"
REFERENCE = "请引用仍可查看的原周报或补查结果，发送“查看依据 1”，编号以原文为准。未扩大查询范围。"


def _require(ok):
    if not ok:
        raise SkillRejected("SKILL_LOG_SCOPE", _SCOPE)


def selection(catalog, decision, question, today, *, explicit):
    text = skill_turn._normalize(question)
    # A quotation in a text-writing request can itself mention a database,
    # an employee number or even contain the complete example query.
    if re.match(r"(?:请)?(?:帮我)?(?:写|撰写|整理|生成|汇总|做)(?:一份|个|为|成)?周报(?:初稿|草稿)?"
                r"(?:[,。]?(?:以下是|这是)?(?:材料|原文|素材|内容))?:", text):
        return
    if "日志" not in text or not (
        "补查" in text and ("自然周" in text or "上周" in text and re.search("本周|这周", text))
        or "周报" in text and (re.search(r"人员编号|员工编号|用户编号|用户ID|日志库|数据源", text)
                               or _DRAFT.fullmatch(text))
    ):
        return
    # Claims about queried evidence must never fall through to a text-only
    # writer or a broader default assistant on incomplete/conflicting input.
    _require(decision.get("id", "log-review") == "log-review" and decision.get("profile", "review") == "review")
    item = next((x for x in catalog["items"] if x["id"] == "log-review"), None)
    _require(item and "review" in item["profiles"] and item["version"] == decision.get("version", item["version"]))
    logs.require_readable(text)
    _require(not skill_turn._NO_FETCH.search(text) and not skill_turn.broken_selector(text))
    match = _DRAFT.fullmatch(text) or _COMPARE.fullmatch(text)
    _require(match)
    # Only the fully consumed selector can name a source. A quoted topic
    # like “出库接口” may contain 库, but cannot supply or switch a source.
    selector = match["scope"]
    named = skill_turn._source(catalog, selector)
    requested = decision.get("source_id")
    _require(named or explicit and requested)
    sid = logs._source(catalog, selector, item["profiles"]["review"]["sources"], requested)
    _require(sid)
    name = re.escape(skill_turn._normalize(catalog["source_names"][sid]))
    source = rf"(?:(?:来源|数据源)(?:为|是|ID)?[:=]?)?(?:{name}|{re.escape(sid)})(?:中|里)?[,]?" if named else ""
    fields = re.fullmatch(
        source + r"(?:人员编号|员工编号|用户编号|用户ID)[:=]?([1-9][0-9]{0,18})"
        r"(?:[,]?(?:项目编号|项目ID)[:=]?([1-9][0-9]{0,18}))?的?", match["scope"]
    )
    _require(fields and all(int(value) < 2**63 for value in fields.groups() if value)
             and skill_turn._OWNER.findall(text) == [fields[1]] and logs.project(text) == fields[2])
    fixed = match["week"].startswith("自然周")
    _require(not fixed or explicit and requested)
    start, end = logs.window(match["week"], today)
    scope = dict(source_id=sid, owner_id=fields[1], start_date=start, end_date_exclusive=end,
                 weekly="draft" if match.re == _DRAFT else "compare")
    if fields[2]:
        scope["project_id"] = fields[2]
    if scope["weekly"] == "compare":
        _require(fixed == match["next"].startswith("自然周"))
        start2, end2 = logs.window(match["next"], today)
        _require(start2 == end)
        scope.update(boundary=end, end_date_exclusive=end2)
        if fixed:
            scope["fixed_weeks"] = True
        if word := match["word"]:
            ticket = match["kind"].startswith("工单")
            _require(not ticket or re.fullmatch(r"[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*", word))
            _require(any(left + word + right in question for left, right in ("「」", "“”", '""')))
            scope.update(keyword=word, ticket=ticket)
    return item, "review", scope, None


def valid_windows(proof, summary):
    """Verify that the aggregate actually covered both distinct windows."""
    windows = proof["weekly"]["windows"]
    if len(windows) != 2 or not isinstance(summary, dict) or len(summary.get("windows", [])) != 2:
        return False
    boundary = date.fromisoformat(proof["start_date"]) + timedelta(days=7)
    if not (windows[0]["start_date"] == proof["start_date"]
            and windows[0]["end_date_exclusive"] == windows[1]["start_date"] == boundary.isoformat()
            and windows[1]["end_date_exclusive"] == proof["end_date_exclusive"]
            and sum(w["count"] for w in windows) == proof["matching"]):
        return False
    return all(
        isinstance(actual, dict)
        and all(actual.get(k) == expected[k] for k in ("start_date", "end_date_exclusive", "started", "finished"))
        and actual.get("matching") == actual.get("returned") == expected["count"]
        and actual.get("coverage") == ("complete" if expected["count"] else "empty")
        for actual, expected in zip(summary["windows"], windows)
    )


def cited_scope(scope, catalog, proof, root, parents, number, question):
    meta = proof["weekly"]
    if meta["mode"] not in ("draft", "compare") or not 1 <= number <= len(meta["visible"]):
        raise SkillRejected("SKILL_LOG_SOURCE", REFERENCE)
    index = meta["visible"][number - 1]
    _require(1 <= index <= len(parents))
    parent = parents[index - 1]
    _require(scope["start_date"] <= parent["date"] < scope["end_date_exclusive"])
    # Re-parse the authenticated prompt to retain any original keyword or
    # ticket filter. Do not copy customer search text to the read ledger.
    admitted_day = datetime.fromtimestamp(root["created"], ZoneInfo("Asia/Shanghai")).date()
    original = selection(catalog, {"source_id": scope["source_id"]}, question, admitted_day, explicit=True)
    _require(original and all(original[2].get(k) == v for k, v in scope.items()))
    scope.update({k: original[2][k] for k in ("keyword", "ticket") if k in original[2]})
    start = date.fromisoformat(parent["date"])
    scope.update(parent=parent, weekly="citation", number=number, start_date=start.isoformat(),
                 end_date_exclusive=(start + timedelta(days=1)).isoformat())
    return scope


def _combined(windows, complete):
    """One physical read budget and one terminal load event, including failures."""
    result = {**windows[-1], "started": windows[0]["started"], "start_date": windows[0]["start_date"]}
    for field in ("pages", "fragments", "requested", "calls", "received", "parents", "returned"):
        result[field] = sum(w[field] for w in windows)
    result["matching"] = sum(w["matching"] for w in windows) if complete else None
    if complete:
        result["coverage"] = "complete" if result["matching"] else "empty"
    elif result["stop"] == "end":
        result.update(coverage="invalid", stop="inconsistent_or_unavailable")
    result["windows"] = [{key: w[key] for key in (
        "start_date", "end_date_exclusive", "matching", "returned", "coverage", "started", "finished"
    )} for w in windows]
    return result


def _read(service, subject, binding, scope, authorize):
    if scope["weekly"] != "compare":
        raw, parents = logs.read_logs(service, subject, binding, scope, authorize)
        return [json.loads(raw)], parents
    windows, reports, parents = [], [], {}
    complete = False
    try:
        for bounds in ({"end_date_exclusive": scope["boundary"]}, {"start_date": scope["boundary"]}):
            raw, found = logs.read_logs(service, subject, binding, {**scope, **bounds}, authorize, windows=windows)
            if parents.keys() & found.keys():
                raise SkillRejected("SKILL_EVIDENCE_INVALID", _FAILED)
            parents.update(found)
            reports.append(json.loads(raw))
        complete = True
        return reports, parents
    except SkillRejected as exc:
        parts = []
        for i, (name, start, end) in enumerate((
            ("上周", scope["start_date"], scope["boundary"]),
            ("本周补查", scope["boundary"], scope["end_date_exclusive"]),
        )):
            status = "尚未读取"
            if i < len(windows):
                status = "读取结束，未采用" if windows[i]["stop"] == "end" else "读取未通过核验"
            parts.append(f"{name} · {start} 至 {date.fromisoformat(end) - timedelta(days=1)} · {status}")
        raise SkillRejected("SKILL_EVIDENCE_INVALID", "\n".join([_FAILED, *parts])) from exc
    finally:
        if windows:
            record_round(service.skills, subject, binding["binding_id"], _combined(windows, complete))


def _timing(report):
    span = report["read_window_utc"]
    start, end = (datetime.fromisoformat(span[k]).astimezone(ZoneInfo("Asia/Shanghai"))
                  for k in ("started", "finished"))
    until = end.strftime("%H:%M:%S" if start.date() == end.date() else "%Y-%m-%d %H:%M:%S")
    return f"读取时间（北京） · {start:%Y-%m-%d %H:%M:%S} 至 {until}"


def _render(scope, reports, label):
    mode = scope["weekly"]
    if mode == "citation":
        report, = reports
        row, = report["logs"]
        excerpts = _lines(scope, row["content"]) if scope.get("keyword") else [row["content"]]
        content = "\n".join(excerpts)
        if not content:
            raise SkillRejected("SKILL_EVIDENCE_INVALID", _FAILED)
        title = "日志核对提示" if excerpts == [CAUTION] else "日志原文摘录"
        return (f"依据 {scope['number']} · {label} · 人员编号 {scope['owner_id']} · {row['date']} {title}\n"
                f"{_timing(report)}\n{content}"), [1]
    first, second = ("首周", "次周") if scope.get("fixed_weeks") else ("上周", "本周")
    heading = "周报草稿" if mode == "draft" else f"{first}事项与{second}后续核对"
    lines = [f"{heading} · {label} · 人员编号 {scope['owner_id']}"
             + (f" · 项目编号 {scope['project_id']}" if "project_id" in scope else "")]
    if "keyword" in scope:
        lines.append(f"仅摘录与“{scope['keyword']}”有关的原文和可明确归属的更正。")
    count = 0
    visible = []
    topics = {}
    for index, report in enumerate(reports):
        period = (first, second + "补查")[index] if mode == "compare" else "日志范围"
        last = date.fromisoformat(report["end_date_exclusive"]) - timedelta(days=1)
        lines.append(f"\n{period} · {report['start_date']} 至 {last} · 已读完 {report['count']} 条日报")
        lines.append(_timing(report))
        if not report["count"]:
            lines.append("未查到匹配的日报，不能判断该事项是否完成。" if "keyword" in scope
                         else "未查到日报，不能判断工作是否发生或已完成。")
            continue
        sections = {}
        initial = len(visible)
        for row in report["logs"]:
            count += 1
            excerpts = _lines(scope, row["content"])
            uncertain = CAUTION in excerpts
            if excerpts:
                visible.append(count)
            for line in excerpts:
                number = len(visible)
                category = "待核实与未完成项" if uncertain else _category(line)
                sections.setdefault(category, []).append(f"• {line} 〔依据 {number} · {row['date']}〕")
                if uncertain:
                    continue
                if mode == "compare":
                    if word := scope.get("keyword"):
                        topics.setdefault(word, (set(), set()))[index].add(number)
                        continue
                    # A shared literal is a navigation aid, never evidence of
                    # causation, successful closure or a unique business object.
                    for term in re.findall(r"【([^【】\n]{2,30})】|(?<![A-Za-z0-9_-])([A-Z]{2,12}-[0-9]{1,10})(?![A-Za-z0-9_-])|"
                                           r"^([\u4e00-\u9fffA-Za-z0-9]{2,12}?(?:接口|系统|项目|模块))", line):
                        topics.setdefault(next(t for t in term if t), (set(), set()))[index].add(number)
        if "keyword" in scope:
            lines.append(f"原文精确匹配 {len(visible) - initial} 条。")
            if not sections:
                continue
        for title in ("日志所述进展", "计划与安排", "问题与风险记录", "待核实与未完成项"):
            if title in sections:
                lines.extend([title, *sections[title]])
            elif title in ("计划与安排", "问题与风险记录"):
                lines.append(f"{title} · 未识别到明确表述，请核对原文。")
    if mode == "compare":
        lines.append("\n跨周核对")
        links = []
        for term, (before, after) in topics.items():
            if before and after:
                def refs(numbers):
                    return "、".join(map(str, sorted(numbers)))

                links.append(f"• “{term}” · {first}依据 {refs(before)}，{second}依据 {refs(after)}。")
        lines.extend(links or ["未找到可直接对照的相同标记，无法判断是否有后续。"])
        lines.append("两次读取分别核对。相同标记只供对照，不能据此判定同一事项已办结。")
    if visible:
        lines.append("\n按日报原文摘录，未核实实际完成状态。引用此消息发送“查看依据 1”可复核对应日志。")
    return "\n".join(lines), visible


def answer(service, subject, binding, scope, authorize, label):
    if not enabled("logs-read"):
        raise SkillRejected("SKILL_EVIDENCE_INVALID", _FAILED)
    reports, parents = _read(service, subject, binding, scope, authorize)
    for report in reports:
        for row in report["logs"]:
            if not public_mirror_text(row["content"]) or "〔依据" in row["content"]:
                raise SkillRejected("SKILL_EVIDENCE_INVALID", _FAILED)
    text, visible = _render(scope, reports, label)
    text = public_mirror_text(text, maximum=12000)
    if not text or not authorize():
        raise SkillRejected("SKILL_EVIDENCE_INVALID", "日志内容过长或无法安全展示，未返回部分结论。请缩小范围后再试。")
    weekly = {"mode": scope["weekly"], "visible": visible, "answer_sha256": sha256(text.encode()).hexdigest(),
              "windows": [dict(report["read_window_utc"], start_date=report["start_date"],
                               end_date_exclusive=report["end_date_exclusive"], count=report["count"])
                          for report in reports]}
    return text, weekly, parents
