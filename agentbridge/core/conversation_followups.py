"""Resolve explicit, bounded references to Central's own business turns.

Neither prose supplied by a model nor a shared task code grants authority.
Natural continuations can navigate to the original card, never approve it.
"""

import re
import unicodedata
from dataclasses import dataclass
from hashlib import sha256

from .task_state_rules import ACTIVE_TASK_STATUSES


@dataclass(frozen=True)
class Followup:
    action: str
    code: str | None = None
    family: str | None = None
    hours: float | None = None
    detail: bool = False
    explicit_resume: bool = False


class Clarify(ValueError):
    """Safe text without model input, card parameters or business data."""


_HEAD = r"(?:请|麻烦)?(?:帮我)?"
_REF = r"(?:(?:刚才|之前|刚刚|上一个|上一条|上次|当前|这个|这条|那条|这张|那张|刚才那条)的?|原)?"
_OBJECT = r"(?P<object>(?:OA)?(?:待办(?:办理)?|办理(?:任务)?)|(?:工作)?日志(?:填报|草稿|任务)?|填报|任务|核对卡|填写卡|卡片)"
_CODE = r"(?:[ ]*(?:编号[ ]*)?(?P<code>[a-fA-F0-9]{8}))?"
_COMMAND = re.compile(
    _HEAD
    + r"(?P<action>查看|看看|继续|续办|修改|编辑|恢复|重新打开|取消)"
    + _REF
    + _OBJECT
    + r"(?:的)?(?P<detail>详情)?"
    + _CODE,
    re.IGNORECASE,
)
_EDIT = re.compile(
    _HEAD + r"(?:把|将)?(?:" + _REF + r"(?:工作)?日志(?:的)?" + _CODE + r")?"
    r"(?:工时|时长)?(?:换成|改为|改成|调成|调整为|修改为|修改成|设置为)"
    r"(?P<hours>[零一二两三四五六七八九十]+|[0-9]{1,2}(?:\.[05])?|半)个?小时(?P<half>半)?"
)
_INVALID = "请只指定一个原任务和一项操作。聊天不会代填、授权或提交。"
_HOURS = "请明确要修改的日志，工时为 0.5 至 16 小时，按半小时递增。"


def _duration(raw, half):
    digits = ["零", "一", "二", "三", "四", "五", "六", "七", "八", "九", "十"]
    numbers = {v: i for i, v in enumerate(digits)}
    numbers.update({"十" + digits[i]: 10 + i for i in range(1, 7)})
    numbers.update({"两": 2, "半": 0.5})
    value = float(raw) if raw.isascii() else numbers.get(raw, -1)
    if half and (raw == "半" or "." in raw):
        raise Clarify(_HOURS)
    value += 0.5 if half else 0
    if not 0.5 <= value <= 16:
        raise Clarify(_HOURS)
    return value


def parse(message):
    from .conversation_oa_selection import selection

    selected = selection(message)
    if selected and selected.numbers:
        return None
    text = unicodedata.normalize("NFKC", message).strip().removesuffix("。").removesuffix(".").strip()
    if re.fullmatch(_HEAD + r"(?:查看|看看|看一下)详情", text):
        return Followup("查看", detail=True)
    if (
        re.search(r"[0-9]\s+[0-9]", text)
        and re.search("小时|工时", text)
        and re.search("改|换成|调成|调整为", text)
    ):
        raise Clarify(_HOURS)
    if re.fullmatch(_HEAD + r"(?:查看|看看)(?:OA)?(?:待办|工作日志|日志)", text, re.IGNORECASE):
        return None
    text = re.sub(" +", "", text)
    if match := _EDIT.fullmatch(text):
        return Followup("修改", match["code"], "log", _duration(match["hours"], match["half"]))
    if match := _COMMAND.fullmatch(text):
        obj = match["object"]
        family = "log" if "日志" in obj or obj == "填报" else "oa" if "办理" in obj or "待办" in obj else None
        action = {"看看": "查看", "重新打开": "恢复", "编辑": "修改"}.get(match["action"], match["action"])
        if match["detail"] and action != "查看":
            raise Clarify(_INVALID)
        return Followup(
            action, match["code"], family, explicit_resume=text.startswith(("继续原任务", "续办原任务"))
        )
    if re.fullmatch(_HEAD + r"(继续|续办|继续办理|接着办理|继续处理|继续刚才的|继续上一个)", text):
        return Followup("继续")
    if re.match(
        _HEAD
        + r"(?:把|将)?(?:"
        + _REF
        + r"(?:工作)?日志(?:的)?)?(?:工时|时长)?(?:换成|改为|改成|调成|调整为|修改为|修改成|设置为)",
        text,
    ) and re.search("小时|工时|时长", text):
        raise Clarify(_HOURS)
    if re.match(
        _HEAD
        + r"(?:继续|续办|查看|恢复|取消|修改|编辑|重新打开)"
        + r"(?:原任务|核对卡|填写卡|刚才|上一个|之前的|这条任务|刚刚|上次的)",
        text,
    ):
        raise Clarify(_INVALID)
    return None


def last_reference(db, row):
    previous = db.execute(
        """SELECT b.kind,b.code,b.task_id,t.prompt,t.input_hash,t.answer,t.state,d.reply_hash
        FROM conversation_turns t LEFT JOIN conversation_decisions d ON d.turn=t.id
        LEFT JOIN conversation_task_turns l ON l.turn=t.id
        LEFT JOIN conversation_business_tasks b ON b.task_id=l.task_id AND b.subject=t.subject
            AND b.conversation=t.conversation AND b.epoch=t.epoch
        WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.ticket<?
        ORDER BY t.ticket DESC LIMIT 1""",
        (row["subject"], row["conversation"], row["epoch"], row["ticket"]),
    ).fetchone()
    if not previous or not previous["task_id"]:
        return None
    if (
        previous["state"] != "answered"
        or not previous["answer"]
        or sha256(previous["answer"].encode()).hexdigest() != previous["reply_hash"]
        or sha256(previous["prompt"].strip().encode()).hexdigest() != previous["input_hash"]
    ):
        raise Clarify("上一次回复尚未核实，请打开原任务核对。")
    return previous


def focus(db, row, ref):
    """Only an adjacent, verified detail or explicit selection can narrow ambiguity."""
    previous = last_reference(db, row)
    if ref.detail:
        if not previous:
            raise Clarify("请先选定本会话中的一项任务，或发送「查看第二条详情」并指定清单。")
        if previous["kind"] == "query":
            return None
        return Followup("查看", previous["code"], detail=True)
    if ref.hours and not ref.code and previous and previous["kind"] == "fill":
        prior = parse(previous["prompt"])
        if prior and prior.action == "修改" and prior.code and prior.code.upper() == previous["code"]:
            return Followup("修改", previous["code"], "log", ref.hours)
    return ref


def choose(db, service, row, action, *, family=None, code=None, day=None):
    from . import conversation_lifecycle as cards
    from .conversation_tasks import _JOIN, _check

    query = _JOIN + " WHERE b.subject=? AND b.conversation=? AND b.epoch=?"
    params = [row["subject"], row["conversation"], row["epoch"]]
    if day:
        query += " AND b.kind='fill' AND b.log_date=?"
        params.append(day)
    elif code:
        query += " AND b.code=?"
        params.append(code.upper())
    else:
        query += " AND b.kind IN ('single','batch','fill','preview')"
    if family:
        query += (
            " AND b.kind IN ('fill','preview')" if family == "log" else " AND b.kind IN ('single','batch')"
        )
    if not (code or day):
        # Only references that actually made it into this shared transcript.
        query += """ AND EXISTS (SELECT 1 FROM conversation_task_turns x
              JOIN conversation_turns p ON p.id=x.turn JOIN conversation_decisions d ON d.turn=p.id
              WHERE x.task_id=b.task_id AND p.subject=b.subject AND p.conversation=b.conversation
              AND p.epoch=b.epoch AND p.state='answered' AND d.reply_hash IS NOT NULL)"""
    rows = db.execute(query + " ORDER BY t.rowid DESC", params)
    matches = []
    for task in rows:
        if not (code or day):
            state = cards.describe(db, task)
            if action == "查看" and state.get("canRestore"):
                eligible = True
            elif action == "恢复":
                eligible = state.get("canRestore")
            elif action == "取消":
                eligible = state.get("canCancel")
            elif action == "修改":
                eligible = state.get("canModify")
            else:
                eligible = state.get("status", task["status"]) in ACTIVE_TASK_STATUSES | {"outcome_unknown"}
            if not eligible:
                continue
        _check(db, service, task)
        matches.append(task)
        if len(matches) == 6:
            break
    if len(matches) == 1:
        if not (code or day) and action in ("修改", "恢复", "取消"):
            previous = last_reference(db, row)
            if (
                previous
                and previous["task_id"] != matches[0]["task_id"]
                and (
                    not family
                    or previous["kind"] in (("fill", "preview") if family == "log" else ("single", "batch"))
                )
            ):
                raise Clarify("上一项任务不符合操作条件，未改动其他任务。请核对原任务编号后重试。")
        return matches[0]
    if not matches:
        raise Clarify(
            "未找到唯一可用的原任务。请核对本会话中的任务编号。过期卡可发送「恢复原任务」和八位编号。"
        )
    examples = "、".join(
        ("日志 " if r["kind"] in ("fill", "preview") else "OA ") + r["code"] for r in matches[:5]
    )
    more = "等" if len(matches) > 5 else ""
    raise Clarify(f"有多个候选任务，尚未操作。请先核对{examples}{more}，发送「{action}原任务」并附八位编号。")
