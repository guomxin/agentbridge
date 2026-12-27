"""High-confidence, current-message hints for authenticated skill loads.

A hint is not a binding. Hosts must redeem skill_get, including the version,
before using its instructions. Never infer a principal from the chat history.
"""
from datetime import date, timedelta
import re
import unicodedata

from agentbridge.core.skill_ranking import _mentions
from agentbridge.core.oa_query_temporal import calendar_week

_DAY = re.compile(r"(?<![0-9])(?:[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日|[0-9]{4}-[0-9]{2}-[0-9]{2})(?![0-9])")
_OWNER = re.compile(r"(?:人员编号|员工编号|用户编号|用户ID)[:=]?([0-9]{1,19})(?![0-9A-Za-z_.-])", re.I)
_NEGATIVE = re.compile(r"(?:无需|不用|不必|不要|禁止|不准|不|别|勿|未要求)(?:再|去|做|找|写|用|作|进行|进行任何|提供)?"
                       r"(?:类似|相似|追踪|跟踪|汇总|总结|归纳|复盘|比较|分析|整理|周报)")
LOG_READS = ("database.logs.query", "database.logs.content_analyze")
_LOGS = {"log-review": "review", "issue-tracking": "track", "similar-cases": "search"}
# Keep 分别 (separately) intact. A following negative, e.g. 不要分别查询,
# still controls the operation. Preserve the prohibition after 这部分.
_NO_FETCH = re.compile(r"(?:不要|不必|不准|禁止|无需|不用|(?<!分)别|(?<=部分)别|勿|不)(?:再|去|另行|重新|实际|从库中)?"
                       r"(?:分别)?(?:查|读|检索|访问|调用|加载|使用|联网|执行|取数)"
                       r"|仅(?:解释|举例|讨论)|假如|假设|示例|(?:原样|照抄|翻译|转述|复述|复制)(?:这|下|以|引|如)")
_RANGE = re.compile(r"昨天|前天|今天|本周|这周|上周|最近|过去|至今|起至|截[至止]|以来|所有人|多人|其他人|全体|全员|部门|同事"
                    r"|(?:日|[0-9])(?:起|至|到|到现在|之前|之后|以前|以后)|(?:至|到|和|及|、)[0-9]+(?:月|日)")
LOG_FORMAT = r"(?:用|分成|写成|列成|整理成|总结成|概括成|归纳为|分为|列为|总结为)[1-9一二三四五六七八九十](?:个)?(?:点|条|句话|句|段)"
_CLOCK = re.compile(r"[0-9零一二两三四五六七八九十]{1,3}(?:点|时|:[0-9]{2})")


def _normalize(text):
    # Preserve token boundaries before parsing owners, projects and dates.
    # NFKC folds fullwidth digits, but spaces must never join separate IDs.
    normalized = unicodedata.normalize("NFKC", text)
    return re.sub(r"(?P<between>(?<=[0-9])\s+(?=[0-9]))|\s+",
                  lambda m: " " if m["between"] else "", normalized)


def broken_selector(text):
    # A complete calendar date can legitimately follow an owner ID.
    unconsumed = _DAY.sub(" ", text)
    return bool(re.search(r"[0-9] +[0-9]", unconsumed) or _CLOCK.search(re.sub(LOG_FORMAT, " ", unconsumed)))


def _purpose(text, *, native_logs=False):
    positive = _NEGATIVE.sub("", text)
    if re.search(r"相似|类似|可借鉴|能借鉴|对比案例", positive):
        return "similar-cases"
    if re.search(r"追踪|跟踪|后来怎么样|进展到哪|到哪一步|进展如何", positive):
        return "issue-tracking"
    if re.search(r"总结|归纳|汇总|忙了哪些|做了什么", positive) or (native_logs and "复盘" in positive):
        return "log-review"
    return None


def _source(catalog, text):
    # A default configured by an admin cannot silently replace a named source.
    names = catalog.get("source_names") or {}
    matched = [sid for sid, name in names.items() if _mentions(text, sid)
               or (isinstance(name, str) and len(name.strip()) >= 2 and _normalize(name) in text)]
    if len(matched) != 1:
        return None
    sid = matched[0]
    rest = text.replace(_normalize(names[sid]), "").replace(sid, "")
    if re.search(r"另一个|其他库|其它库|日志库|数据库|换库|跨库", rest):
        return None
    return sid


def _week_scope(text, source_id, source_name, today):
    # Keep automatic multi-day reads closed to one explicitly named source,
    # one owner, and an unqualified week. Never widen a weekday or filter.
    if not (today and source_id and source_name):
        return
    match = re.fullmatch(
        r"(?:请)?(?:帮我)?(?:总结|汇总|归纳|查看|查询|列出)" + re.escape(_normalize(source_name)) +
        r"(?:中|里)?[,]?(?:人员编号|员工编号|用户编号|用户ID)[:=]?([1-9][0-9]{0,18})"
        r"(?:的)?(本周|这周|上周)(?:的)?(?:全部|所有)?(?:工作)?日志[。!?]?", text)
    if not match or int(match[1]) >= 2**63:
        return
    start, last = calendar_week(today, previous=match[2] == "上周")
    return dict(source_id=source_id, owner_id=match[1], start_date=start.isoformat(),
                end_date_exclusive=(last + timedelta(days=1)).isoformat())


def _scope(text, source_id):
    if not source_id or _RANGE.search(text) or broken_selector(text):
        return
    if re.search(r"说明|举例|解释|改写|替换|转发|转述|请勿|不是真的|授权|权限|不使用|翻译|如何|怎么查", text):
        return
    owners, days = _OWNER.findall(text), _DAY.findall(text)
    if len(owners) != 1 or len(days) != 1 or owners[0].startswith("0") or not 0 < int(owners[0]) < 2**63:
        return
    if re.search(r"(?:人员编号|员工编号|用户编号|用户ID)[:=]?[0-9]+(?:、|,|和|或|及|/|到|至)[0-9]", text):
        return
    try:
        start = date(*map(int, re.findall("[0-9]+", days[0])))
        end = start + timedelta(days=1)
    except (ValueError, OverflowError):
        return
    return dict(source_id=source_id, owner_id=owners[0], start_date=start.isoformat(), end_date_exclusive=end.isoformat())


def _matches_catalog(item, profile, *, source=None):
    state = item.get("profiles", {}).get(profile) or {}
    return (item.get("assigned") is True and item.get("status") != "disabled"
            and (state.get("available") is True
                 or (source is not None and state.get("needs_source") is True
                     and not state.get("missing") and source in state.get("sources", ()))))


def _readable(item, profile, source_id):
    state = item["profiles"][profile]
    fixed = (item.get("settings") or {}).get("source_id")
    # Legacy host hints encode a logs.query request. Only the shared reader
    # selects a capability from the live, source-specific read paths.
    paths = LOG_READS if state.get("conversation_mode") == "logs" else LOG_READS[:1]
    return (not fixed or fixed == source_id) and any(
        cap in state.get("read_paths", {}).get(source_id, ()) for cap in paths)


def _pin(item, profile):
    return {"skill_id": item["id"], "expected_version": item["version"], "profile": profile}


def _weekly(text, methods, items):
    before = text.split(":", 1)[0]
    if (not re.search(r"(?:写|撰写|整理|生成|汇总|做)(?:一份|个|为|成)?周报", before)
            or re.search(r"不(?:用|要|必)?(?:写|做|整理|生成)|不使用|禁止|模板|示例|日志库|审批|填报|发送|怎么写", before)):
        return {}
    choices = [row for row in items if _matches_catalog(row, "use")
               and methods.get((row["id"], "use"), {}).get("text_only")
               and "周报" in row["name"]]
    if len(choices) != 1:
        return {}
    row = choices[0]
    result = {"preload": _pin(row, "use")}
    if re.search(r"逐句(?:核对|对照|校对)|核对原文", before) and not re.search(r"(?:不|别|无需|不用)(?:逐句|核对)", before):
        paths = methods[row["id"], "use"]["optional"]
        checks = [p for p in paths if re.search(r"(?:^|[-_/])(check|verify|audit)(?:[-_.]|$)", p, re.I)]
        if len(checks) == 1:
            result["optional_resource"] = checks[0]
    return result


def turn_hints(catalog, message, decision, methods, *, raw=False, today=None):
    """Derive bounded parameters only from this turn and the full, assigned catalog."""
    if decision.get("status") not in {"ordinary", "selected"} or catalog.get("has_more"):
        return {}
    text = _normalize(message)
    if not text or _NO_FETCH.search(text):
        return {}
    items = catalog["items"]
    pick = decision["status"] == "selected"
    if pick:
        items = [i for i in items if i["id"] == decision["id"] and i["version"] == decision["version"]]
        if len(items) != 1:
            return {}
    weekly = _weekly(text, methods, items)
    if not raw and weekly and (not pick or decision.get("profile") in (None, "use")) and not decision.get("source_id"):
        return weekly
    if "日志" not in text or re.search(r"工作日志(?:填报|填写|草稿)|OA(?:已办|待办)|填成|创建|删除|修改|提交", text, re.I):
        return {}
    sid = _source(catalog, text)
    target = None if raw else _purpose(text)
    if not raw and (not target or re.search(r"不(?:要|必)?(?:用|使用)(?:任何)?(?:业务)?(?:助手|技能)|解释一下|(?:如何|怎么)(?:用|查)|假定|举例", text)):
        return {}
    if not raw and not pick and any(_mentions(text, other.get("name")) or _mentions(text, other.get("id"))
                                    for other in items if other["id"] != target):
        return {}
    if not pick and not sid:
        return {}
    if pick and (decision["id"] != target or decision.get("source_id") not in (None, sid)):
        return {}
    scope = _week_scope(text, sid, (catalog.get("source_names") or {}).get(sid), today) or _scope(text, sid)
    candidates = []
    for item in items:
        profile = _LOGS.get(item["id"])
        if not profile or not _matches_catalog(item, profile, source=sid if scope else None):
            continue
        if item["profiles"][profile].get("needs_source") and not _readable(item, profile, sid):
            continue
        if not raw and (target != item["id"] or decision.get("profile") not in (None, profile)):
            continue
        fixed = (item.get("settings") or {}).get("source_id")
        if sid and (sid not in item["profiles"][profile].get("sources", ()) or fixed and fixed != sid):
            continue
        if not sid and (not fixed or "库" in text):
            continue
        candidates.append((item, profile))
    if not candidates or not raw and len(candidates) != 1:
        return {}
    hints = {} if raw else {"preload": _pin(*candidates[0])}
    if scope and any(_readable(i, p, sid) for i, p in candidates):
        hints["log_request"] = scope
    return hints


def method_properties(manifest, profile):
    requires = manifest["profiles"][profile]
    contract = requires.get("execution") or {}
    required = manifest.get("required_resources", {}).get(profile, manifest.get("resources", []))
    return {"text_only": (manifest.get("executionMode") == "read_exploration"
                          and not any(requires.get(k) for k in ("database", "all", "any"))
                          and contract.get("effects") == ["read"] and contract.get("capabilities") == []),
            "optional": [p for p in manifest.get("resources", []) if p not in required]}
