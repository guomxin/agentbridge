"""Verify a local date, start and end independently of the meeting request's word order."""
from datetime import datetime, time, timedelta
import re
import unicodedata

from . import conversation_tool_prepare as forms
from .conversation_oa_selection import ordinal

_DAY = re.compile(r"(?<![0-9])(?:[0-9]{4}[-年][0-9]{1,2}[-月][0-9]{1,2}日?(?![0-9])|今天|今日|明天|明日|后天|昨天|前天|[今明昨](?=[早晚]))")
_NUMBER = r"(?:[0-9]{1,2}|[零一二两三四五六七八九十]{1,3})"
_CLOCK = re.compile(rf"(?<![0-9])(凌晨|早上?|上午|中午|下午|晚上?)?({_NUMBER})(?:[:：]([0-9]{{2}})|[点时](?:(半)|({_NUMBER})分)?)")
_LENGTH = re.compile(rf"(?<![.0-9])(?:(半)个?小时|({_NUMBER}(?:\.5)?)个?(半)?(小时|分钟)(半)?)")
_ALIAS = {"今": "今天", "今日": "今天", "明": "明天", "明日": "明天", "昨": "昨天"}


def _num(raw):
    if raw.isascii():
        return int(raw)
    return 0 if raw == "零" else ordinal(raw.replace("两", "二").removeprefix("零"))


def _date(raw, created):
    if raw[0].isdigit():
        return datetime.strptime(raw, "%Y年%m月%d日" if "年" in raw else "%Y-%m-%d").date()
    return forms._day(_ALIAS.get(raw, raw), created)


def _clock(match, previous=None):
    period, hour, minute, half, cn_minute = match.groups()
    h = _num(hour)
    m = 30 if half else _num(minute or cn_minute or "0")
    if not period and not minute and h <= 12:
        period = previous
        if not period:
            raise ValueError
    if (period and h > 12) or (period in ("凌晨", "早", "早上", "上午") and h == 12):
        raise ValueError
    if (period in ("下午", "晚", "晚上") and h < 12) or (period == "中午" and h < 6):
        h += 12
    return time(h, m)


def _duration(match):
    half, amount, mid, unit, after = match.groups()
    if half:
        return timedelta(minutes=30)
    value = float(amount) if amount.isascii() else _num(amount)
    if unit == "分钟":
        if mid or after:
            raise ValueError
        return timedelta(minutes=value)
    return timedelta(hours=value + (0.5 if mid or after else 0))


def bounds(prompt, created):
    """Derive only an unambiguous interval. Missing facts remain model suggestions."""
    prompt = re.sub(r"([0-9]{4}-[0-9]{2}-[0-9]{2})\s+(?=[0-9]{1,2}:)", r"\1T", prompt)
    if re.search(r"[0-9一二三四五六七八九十]\s+[0-9一二三四五六七八九十]|"
                 r"[:：][0-9]{2}[:：0-9]|(?:或(?:者)?|还是|改为|改成|而是)", prompt):
        raise ValueError
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", prompt))
    dates = list(_DAY.finditer(text))
    days = [_date(m[0], created) for m in dates]
    clocks = list(_CLOCK.finditer(text))
    lengths = list(_LENGTH.finditer(text))
    if not days or len(days) > 2 or not clocks or len(clocks) > 2 or len(lengths) > 1:
        raise ValueError
    start = datetime.combine(days[0], _clock(clocks[0]))
    if len(clocks) == 2:
        if len(dates) == 2 and not dates[0].start() < clocks[0].start() < dates[1].start() < clocks[1].start():
            raise ValueError
        end = datetime.combine(days[-1], _clock(clocks[1], clocks[0][1] if len(days) == 1 else None))
        if lengths and end - start != _duration(lengths[0]):
            raise ValueError
    elif lengths and len(days) == 1:
        end = start + _duration(lengths[0])
    else:
        raise ValueError
    if not timedelta() < end - start <= timedelta(days=7) or end.second:
        raise ValueError
    return start.isoformat(" ", "minutes"), end.isoformat(" ", "minutes")
