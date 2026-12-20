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
    return Selection(kind, numbers, (match["code"] or "").lower(), bool(match["recent"]))
