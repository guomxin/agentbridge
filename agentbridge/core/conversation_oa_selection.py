"""Closed syntax for choosing a numbered OA item, never for submission."""

import re
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class Selection:
    kind: str
    numbers: tuple[int, ...]
    code: str = ""
    recent: bool = False
    candidate: str = ""


_DIGITS = "一二三四五六七八九"
_NUM = rf"(?:100|[1-9][0-9]?|一百|[{_DIGITS[1:]}]?十[{_DIGITS}]?|[{_DIGITS}])"
_SOURCE = (
    r"(?:我的)?(?:OA)?(?:待办)?"
    r"(?:(?P<recent>刚才|刚刚|最近|最新)(?:一份|那份)?的?(?:OA)?(?:待办)?(?:清单|列表)?"
    r"|清单(?P<code>[0-9a-f]{8}))(?:中|里)?的?"
)
_NUMBERED = re.compile(
    rf"(?:请)?(?:帮我)?(?P<verb>办理|处理|查看|看看|看下|看一下|查询)"
    rf"(?:{_SOURCE}|(?:我的)?(?:OA)?(?:待办)?)"
    rf"第(?P<items>{_NUM}(?:[项条]?[、,和]第?{_NUM})*)[项条](?:OA)?(?:待办)?(?P<detail>的?(?:详情|具体内容))?",
    re.IGNORECASE,
)
_THIS = re.compile(r"(?:请)?(?:帮我)?(?:办理|处理)(?:刚才的?)?(?:这|该)[条项](?:待办)?")
_DETAIL = re.compile(r"(?:请|麻烦)?(?:帮我)?(?:查看|看看|看下|看一下|查询)(?:(?:这|该)[条项]的?)?详情")


def ordinal(text):
    if not re.fullmatch(_NUM, text):
        raise ValueError("Unsupported ordinal")
    if text.isascii():
        return int(text)
    if text == "一百":
        return 100
    if "十" not in text:
        return _DIGITS.index(text) + 1
    tens, ones = text.split("十")
    return (1 + _DIGITS.index(tens) if tens else 1) * 10 + (1 + _DIGITS.index(ones) if ones else 0)


def proposed_ordinals(message):
    """Only literal, complete groups may anchor a host's numeric proposal."""
    text = unicodedata.normalize("NFKC", message)
    if re.search(r"[0-9]\s+[0-9]", text):
        raise ValueError("Ambiguous ordinal")
    text = re.sub(r"\s+", "", text)
    group = re.compile(rf"第({_NUM}(?:[项条]?[、,和及]第?{_NUM})*)[项条个]")
    numbers = [ordinal(n) for items in group.findall(text) for n in re.findall(_NUM, items)]
    if re.search(r"第[0-9一二三四五六七八九十百]|[0-9]+[项条号]|[项条](?:到|至|[-~])", group.sub(" ", text)):
        raise ValueError("Incomplete ordinal")
    return numbers


def selection(message):
    if not isinstance(message, str) or len(message) > 1024:
        return None
    text = unicodedata.normalize("NFKC", message).strip()
    if re.search(r"[0-9][ \t]+[0-9]", text):
        return None
    text = re.sub(r"[。.!]\Z", "", text.replace(" ", "").replace("\t", ""))
    # A negative submit constraint can only narrow a closed prepare command.
    if re.match(r"(?:请)?(?:帮我)?(?:办理|处理)", text):
        text = re.sub(r"[,，]?(?:先|暂时)?(?:不要|不必|不用|别|不)提交$", "", text)
    if _THIS.fullmatch(text):
        return Selection("single", ())
    if _DETAIL.fullmatch(text):
        return Selection("detail", ())
    candidate = re.fullmatch(r"办理候选([0-9a-f]{16})?(第.+)", text)
    if candidate:
        text = ("办理清单" + candidate[1][:8] if candidate[1] else "办理") + candidate[2]
    match = _NUMBERED.fullmatch(text)
    if not match:
        return None
    numbers = tuple(ordinal(n) for n in re.findall(_NUM, match["items"]))
    if match["verb"] in ("办理", "处理"):
        if match["detail"]:
            return None
        kind = "single" if len(numbers) == 1 else "batch"
    elif match["detail"] and len(numbers) == 1:
        kind = "detail"
    else:
        return None
    return Selection(
        kind,
        numbers,
        (match["code"] or "").lower(),
        bool(match["recent"]),
        (candidate[1] or "reply") if candidate and kind != "detail" else "",
    )


# A scope is only a request to inspect possible rows. Never make it a
# Selection: the latter is also used to reconstruct an executable command.
WORKFLOW_NAMES = {
    "meeting_reply": "会议回执",
    "missed_punch": "补签申请",
    "efficiency_data": "效能数据",
    "travel_expense": "差旅费报销",
    "business_trip": "出差申请",
    "business_settlement": "业务结算单",
    "labor_contract_renewal": "劳动合同续签",
    "intellectual_property_declaration": "知识产权申报",
    "intellectual_property_reward": "知识产权奖励",
    "product_initiation": "产品立项审批",
    "research_project": "研发项目立项书",
    "config_library": "配置库申请单",
    "overtime": "加班申请",
    "leave": "请假申请",
    "annual_leave_quota": "年假剩余额度处理",
    "resignation": "离职申请",
    "work_handover": "工作交接",
    "flight_application": "乘坐飞机申请",
    "attendance_confirmation": "月度考勤",
    "weekly_report": "周报",
    "quarterly_performance": "季度绩效",
    "standard_collaboration": "普通协同事项",
}
_TYPES = {name: key for key, name in WORKFLOW_NAMES.items()}
_TYPES.update({
    "会议回复": "meeting_reply", "会议邀请": "meeting_reply",
    "补签": "missed_punch", "请假": "leave", "加班": "overtime", "出差": "business_trip",
    "差旅报销": "travel_expense", "报销": "travel_expense",
    "业务结算": "business_settlement", "结算单": "business_settlement",
    "产品立项": "product_initiation", "产品审批": "product_initiation",
    "合同续签": "labor_contract_renewal", "离职": "resignation", "乘机申请": "flight_application",
    "考勤确认": "attendance_confirmation", "月度考勤确认": "attendance_confirmation",
    "季度绩效考核": "quarterly_performance", "普通协同": "standard_collaboration",
})
_SCOPE = re.compile(
    r"(?:请|麻烦)?(?:帮我)?(?:(?P<start>处理|办理|只看|查看|筛选)|把|将)?"
    r"(?:上面|刚才|最近|最新|刚刚|这份|我的)?的?(?:OA)?(?:待办)?(?:清单|列表)?(?:中|里)?的?"
    r"(?P<all>全部|所有|全部的|所有的)?(?P<type>" + "|".join(sorted(_TYPES, key=len, reverse=True)) + r")?"
    r"(?:申请单?|审批单?|单)?(?:待办)?(?:都|全部)?(?P<end>处理|办理)?(?:一下)?",
    re.I,
)
_EXCEPT = re.compile(
    rf"(?:请)?除了?第(?P<n>{_NUM})[项条](?:待办)?,?(?:其他|其余|剩下的)(?:都|全部)?(?:办|办理|处理)"
)


@dataclass(frozen=True)
class Scope:
    workflow: str | None = None
    exclude: int | None = None
    read_only: bool = False
    explicit: Selection | None = None


def scope_request(message):
    if not isinstance(message, str) or len(message) > 1024:
        return None
    text = unicodedata.normalize("NFKC", message).strip()
    if re.search(r"[0-9][ \t]+[0-9]", text):
        return None
    text = re.sub(r"[。.!]$", "", text.replace(" ", "").replace("\t", ""))
    if text.startswith(("同步清单","同步候选")):
        rows=selection("办理"+text[2:])
        if rows and rows.code and rows.numbers:
            return Scope(explicit=rows)
        return
    if match := _EXCEPT.fullmatch(text):
        return Scope(exclude=ordinal(match["n"]))
    match = _SCOPE.fullmatch(text)
    if (
        match
        and bool(match["start"]) != bool(match["end"])
        and (match["type"] or match["all"] and re.search("待办|清单|上面|刚才", text))
    ):
        return Scope(_TYPES.get(match["type"]), read_only=match["start"] in ("只看", "查看", "筛选"))
    return None
