"""Render revalidated OA evidence locally. Only summary() is suitable for chat."""

import re
from datetime import datetime

from agentbridge.adapters.seeyon_missed_punch import MISSED_PUNCH_REASONS
from agentbridge.adapters.seeyon_review_materials import MATERIALS_VERSION
from agentbridge.core.business_draft_profiles import BY_PREPARE, BusinessDraftProfile

# Closed vocabulary. No titles, body text, attachment names, previous opinions
# or free-form reasons can become instructions or enter the drafted opinion.
_FOCUS = {
    "missed_punch": ("补签时段", "原始考勤记录和补签原因", "办理补签"),
    "leave": ("请假时段", "假期额度和工作交接安排", "办理请假手续"),
    "business_trip": ("出差时段", "工作安排和行程计划", "办理出差手续"),
    "overtime": ("申报的加班时段", "实际出勤记录和加班事由", "核定加班时长"),
    "labor_contract_renewal": ("拟续签期限", "续签条件及双方意愿", "办理续签手续"),
    "resignation": ("申请离职日期", "工作移交和待结事项", "办理离职手续"),
    "work_handover": ("交接日期", "工作清单和财务交接记录", "办理交接手续"),
    "flight_application": ("乘机申请日期", "各航段和出差安排", "办理乘机手续"),
    "annual_leave_quota": ("剩余年假", "年假台账和本人选择", "按规定处理剩余年假"),
    "travel_expense": ("差旅费应付金额合计", "出差申请和报销凭证", "按规定报销"),
    "business_settlement": ("结算单应付金额合计", "费用明细和付款记录", "按规定结算"),
    "intellectual_property_declaration": ("申报的知识产权类型", "权属信息及申报材料", "办理申报手续"),
    "product_initiation": ("产品立项申请日期", "产品信息、立项类型和立项材料", "办理产品立项手续"),
    "research_project": ("研发立项填写日期", "项目任务、工时和进度计划", "办理研发项目立项手续"),
    "config_library": ("配置库申请时间", "产品信息、配置库属性和开发小组分工", "办理配置库申请手续"),
    "efficiency_data": ("效能数据单据日期", "统计周期和指标口径", "按流程报送"),
    "standard_collaboration": ("协同事项日期", "正文所列要求和办理范围", "按流程办理"),
}

_DAY = r"[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}"
_TIME = _DAY + r" [0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?"
_DURATION = r"[0-9]{1,5}(?:\.[0-9]{1,2})?"
_ERROR = "原单缺少可核实的审批要点，请打开原任务核对。"


def _require(condition):
    if not condition:
        raise ValueError(_ERROR)


def _field(fields, label):
    values = [f["value"] for f in fields if f["label"] == label]
    _require(len(values) == 1 and isinstance(values[0], str) and 0 < len(values[0]) <= 256)
    return " ".join(values[0].split())


def _date(text, *, timestamp=False):
    _require(re.fullmatch(_TIME, text) or (not timestamp and re.fullmatch(_DAY, text)))
    fmt = "%Y-%m-%d" + ("", " %H:%M", " %H:%M:%S")[text.count(":")]
    try:
        return datetime.strptime(text, fmt)
    except ValueError:
        raise ValueError(_ERROR) from None


def _period(start, end, *, timestamp=True):
    a, b = _date(start, timestamp=timestamp), _date(end, timestamp=timestamp)
    _require(a < b and start.count(":") == end.count(":"))
    if a.date() == b.date():
        end = end.split(" ")[1]
    return f"{start} 至 {end}"


def _punch_fields(fields, sections):
    # The overview keeps the first nonempty value for each label and can
    # omit a separate end cell. Check the underlying rows before using it.
    source = [part.get("fields") for part in sections if part.get("id") == "original-fields"]
    _require(len(source) == 1 and isinstance(source[0], list))
    original = []
    for cell in source[0]:
        _require(
            isinstance(cell, dict)
            and isinstance(cell.get("label"), str)
            and isinstance(cell.get("value"), str)
        )
        if cell["value"].strip():
            original.append({"label": cell["label"].strip(), "value": cell["value"]})
    _require(_field(original, "开始时间") == _field(fields, "开始时间"))
    for label in ("结束时间", "补签原因"):
        if any(f["label"] == label for f in fields):
            _require(_field(original, label) == _field(fields, label))
        elif label == "补签原因" and any(f["label"] == label for f in original):
            raise ValueError(_ERROR)
    return original


def _time_range(kind, fields, sections):
    if kind == "leave":
        return _period(_field(fields, "开始时间"), _field(fields, "结束时间"))
    if kind == "business_trip":
        return _period(_field(fields, "出差开始时间"), _field(fields, "出差结束时间"))
    # The OA table extractor flattens several cells under the first label.
    # Match the entire reviewed row, never search prose for plausible dates.
    if kind == "labor_contract_renewal":
        match = re.fullmatch(
            rf"(?:{_DAY} )?合同续签开始日期 ({_DAY}) 合同续签结束日期 ({_DAY})",
            _field(fields, "合同期限"),
        )
    elif kind == "overtime":
        match = re.fullmatch(
            rf"(?:申请加班开始时间 )?({_TIME}) 申请加班结束时间 ({_TIME})",
            _field(fields, "申请开始时间"),
        )
    else:
        fields = _punch_fields(fields, sections)
        raw = _field(fields, "开始时间")
        # Mobile/desktop cells can render the same label twice. The final
        # location cell is not evidence for the time or a source of prose.
        match = re.fullmatch(
            rf"(?:开始时间[：:]? ?)?({_TIME}) (?:结束时间 )?结束时间[：:]? ?({_TIME})"
            rf"(?: (?:时长 )?(?:补签)?时长(?:（小时）|\(小时\))?[：:]? ?{_DURATION}(?: ?小时)?"
            r"(?: 外出地点(?: 外出地点)?(?: [\u4e00-\u9fffA-Za-z0-9·（）()、 -]{1,80})?)?)?",
            raw,
        )
        if match and any(f["label"] == "结束时间" for f in fields):
            _require(_field(fields, "结束时间") == match[2])
        if not match:
            return _period(raw, _field(fields, "结束时间"))
    _require(match)
    return _period(*match.groups(), timestamp=kind != "labor_contract_renewal")


def _anchor(kind, review):
    fields = review["fields"]
    if kind in ("missed_punch", "leave", "business_trip", "overtime", "labor_contract_renewal"):
        return _time_range(kind, fields, review["sections"])
    if kind in ("business_settlement", "travel_expense"):
        value = _field(fields, "应付金额合计")
        _require(re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?元?", value))
        return value
    if kind == "annual_leave_quota":
        value = _field(fields, "剩余年假（天）")
        _require(re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?", value))
        return value + " 天"
    if kind == "intellectual_property_declaration":
        value = _field(fields, "知识产权类型")
        _require(value in ("软件著作权", "发明专利", "实用新型专利", "外观设计专利", "商标"))
        return value
    label = {
        "resignation": "申请离职时间",
        "work_handover": "交接日期",
        "flight_application": "申请日期",
        "product_initiation": "申请日期",
        "research_project": "填写日期",
        "config_library": "申请时间",
        "efficiency_data": "日期",
        "standard_collaboration": "日期",
    }[kind]
    return _date(_field(fields, label)).date().isoformat()


def _validate(profile, review):
    _require(
        isinstance(profile, BusinessDraftProfile)
        and isinstance(profile.prepare, str)
        and BY_PREPARE.get(profile.prepare) == profile
        and profile.view_kind == profile.action_kind == "approval"
        and profile.fields == ("opinion",)
        and profile.review_kind in _FOCUS
    )
    _require(
        isinstance(review, dict)
        and review.get("kind") == profile.review_kind
        and review.get("materialsVersion") == MATERIALS_VERSION
        and review.get("completeness") == {"status": "complete", "scope": "rendered_detail", "reasons": []}
        and review.get("truncated") is False
        and isinstance(review.get("sections"), list)
        and review["sections"]
        and all(isinstance(section, dict) for section in review["sections"])
        and isinstance(review.get("attachments"), list)
        and all(isinstance(a, dict) and isinstance(a.get("name"), str) for a in review["attachments"])
        and isinstance(review.get("fields"), list)
        and all(isinstance(f, dict) and "label" in f and "value" in f for f in review["fields"])
    )
    return profile.review_kind


def reason(review):
    if any(f["label"] == "补签原因" for f in review["fields"]):
        value = _field(review["fields"], "补签原因").removeprefix("补签原因 ").strip()
        if value in MISSED_PUNCH_REASONS and value != "其他":
            return value


def compose(profile, review, style, *, layout="paragraph", reminder="normal", keep_time=False):
    """Trusted opinion field only. Use the same checked values as the evidence view."""
    from . import conversation_opinion_facts as facts

    _require(style in facts.STYLES and layout in ("paragraph", "points") and reminder in ("time", "normal"))
    basis = facts.evidence(
        profile, review, {"style": style, "layout": layout, "reminder": reminder, "keepTime": keep_time}
    )
    kind = profile.review_kind
    label, checks, action = _FOCUS[kind]
    main = basis["facts"][0]
    value = main["value"]
    if main["unit"] == "元" and not value.endswith("元"):
        value += " 元"
    if main["unit"] == "原单未注明":
        value += "（请确认币种与单位）"
    fact = f"{label}为 {value}"
    if len(basis["facts"]) > 1:
        fact += "，申请原因为" + basis["facts"][1]["value"]
    if reminder == "time":
        checks = "起止时间、" + checks
    if style == "short":
        check = "的起止时间" if reminder == "time" else ""
        if layout == "paragraph":
            return f"请核对{label}（{value}）{check}后{action}。"
        second = f"请核对{'起止时间' if reminder == 'time' else '原单'}后{action}。"
    elif style == "formal":
        fact = "本次" + fact
        second = f"请对{checks}逐项复核，确认符合相关要求后再{action}。"
    else:
        second = f"请核对{checks}，无误后{action}。"
    if layout == "points":
        return f"一、{fact}。\n二、{second}"
    return f"{fact}。{second}"


def summary(profile, review):
    """Non-sensitive task context only, independent of the trusted field values."""
    kind = _validate(profile, review)
    label, checks, _ = _FOCUS[kind]
    name = profile.entry_label.removeprefix("核对")
    opinions = [
        section.get("rows") for section in review["sections"] if section.get("id") == "existing-opinions"
    ]
    _require(not opinions or (len(opinions) == 1 and isinstance(opinions[0], list)))
    counts = []
    if review["attachments"]:
        counts.append(f"{len(review['attachments'])} 份附件")
    if opinions and opinions[0]:
        counts.append(f"{len(opinions[0])} 条已有意见")
    listed = "原单列有 " + " 和 ".join(counts) + "。" if counts else ""
    return f"当前办理的是{name}。请核对{label}，并留意{checks}。{listed}具体材料请在原任务核对卡中查看。"
