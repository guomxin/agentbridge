"""Closed grammar for an explicit daily report or a read-only selection in a private chat."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import re
import unicodedata
from zoneinfo import ZoneInfo

_DAY = r"(今天|今日|昨天|昨日|[0-9]{4}-[0-9]{2}-[0-9]{2})"
_SUMMARY = re.compile(r"(?:请)?(?:帮我)?(?:查看|生成|打开)?(?:我的)?" + _DAY + r"的?(?:工作汇总|工作总结|工作日志草稿)")
_ASK = re.compile(r"(?:请)?(?:帮我)?(?:总结|汇总)(?:我)?" + _DAY + r"的?工作(?:,看看还有哪些没写进(?:工作)?日志)?")
_PAGE = re.compile(r"工作汇总[ \t]+([a-f0-9]{12})[ \t]+第([1-9][0-9]{0,3})页")
_DRAFT = re.compile(r"(日志草稿|核对填写卡)[ \t]+([a-f0-9]{12})[ \t]+(A[1-9][0-9]{0,3}(?:[ \t,、]+A[1-9][0-9]{0,3}){0,19})")


def request(text: str):
    if not isinstance(text, str) or len(text) > 160:
        return None
    value = re.sub(r"[。.!?]$", "", unicodedata.normalize("NFKC", text).strip(" \t"))
    if m := _DRAFT.fullmatch(value):
        return {"snapshot": m[2], "refs": re.split(r"[ \t,、]+", m[3]), "prepare": m[1] == "核对填写卡"}
    if m := _PAGE.fullmatch(value):
        return {"snapshot": m[1], "page": int(m[2])}
    query = re.sub(r"[ \t]", "", value)
    if m := _SUMMARY.fullmatch(query) or _ASK.fullmatch(query):
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        if m[1] in ("今天", "今日", "昨天", "昨日"):
            day = today - timedelta(days=int(m[1].startswith("昨")))
        else:
            try:
                day = date.fromisoformat(m[1])
            except ValueError:
                return None
        return {"date": day.isoformat()}
    return None
