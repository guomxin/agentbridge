"""Resolve explicit, bounded references to Central's own business turns.

Neither prose supplied by a model nor a shared task code grants authority.
Natural continuations can navigate to the original card, never approve it.
"""

import re
import unicodedata
from dataclasses import dataclass, replace
from hashlib import sha256

from .conversation_quality import SelectionError
from .task_state_rules import ACTIVE_TASK_STATUSES


@dataclass(frozen=True)
class Followup:
    action: str
    code: str | None = None
    family: str | None = None
    hours: float | None = None
    detail: bool = False
    explicit_resume: bool = False
    style: str | None = None
    contextual: bool = False
    explicit_style: bool = False
    layout: str | None = None
    reminder: str | None = None
    personal: bool = False
    keep_time: bool = False
    named_hours: bool = False


class Clarify(SelectionError):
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

# Only a direct Central receipt with this prefix can anchor a bare style edit.
OPINION_SAVED = "审批意见草稿已带入原核对卡"
_OA_REF = (
    r"(?:(?:刚才|刚刚|当前|刚才那条|这条|这项|这份|这段|这个|该条|该项|那条)的?)?"
    r"(?:(?:OA)?(?:原任务|任务|待办|事项|申请|流程|单据|(?:正在)?办理的事项)的?)?"
)
_MATERIAL = re.compile(
    _HEAD
    + r"(?:查看|看看|看下|看一下|查一下|展示)"
    + _OA_REF
    + r"(?P<what>具体内容|详细内容|审批材料|办理材料|申请材料|原始材料|材料详情|具体材料|材料)",
    re.IGNORECASE,
)
_CURRENT = re.compile(
    r"(?:我|我们)?(?:现在|当前)?(?:正在|在)办理(?:的)?(?:是)?(?:什么|哪一?[项条个])(?:事项|申请|待办|审批|任务)?[?吗]?"
    r"|(?:这条|这项|当前|正在办理的)(?:审批|待办|事项|申请|任务)(?:是|的内容是)(?:什么|哪一项)[?]?"
)
_OPINION = r"(?:OA)?(?:审批|办理|处理|审核)意见(?:草稿)?"
_STYLE = r"(?P<style>简短|精简|简洁|正式|标准|书面|短)"
_CARD_ONLY = r"(?:,?并?带入(?:原任务的?)?核对卡)?(?:,?(?:先不|不要|不)提交)?"
_DRAFT = re.compile(
    _HEAD
    + r"(?:(?:根据|结合|依据|基于)"
    + _OA_REF
    + r"(?:真实|实际)?(?:审批|申请|办理)?材料,?(?:帮我)?)?"
    + r"(?:拟写|起草|拟|写)(?:一?[个份条段版]|一下)?"
    + _OA_REF
    + "(?:"
    + _STYLE
    + "(?:一点|点|些)?的?)?"
    + _OPINION
    + _CARD_ONLY,
    re.IGNORECASE,
)
_REWRITE = re.compile(
    _HEAD
    + r"(?:(?:把|将)?"
    + _OA_REF
    + "(?P<topic>"
    + _OPINION
    + r"))?"
    + r"再?(?P<verb>改写得|改写成|改写|改得|改成|改为|改|调整为|写得|换成)?更?"
    + _STYLE
    + r"(?P<suffix>一点|一些|一下|点|些|版|版本)?"
    + _CARD_ONLY,
    re.IGNORECASE,
)
_TASK_CODE = re.compile(r"(?:(?:原)?任务(?:编号)?|编号)? *([A-Fa-f0-9]{8})$")
_NAMED_TASK = re.compile(r"(?:原)?任务(?:编号)? *([A-Fa-f0-9]{8}) *(?=的)")
_SELECT = "请先在本会话选择一项 OA 待办并准备核对卡，或引用已有的办理消息。"
_WRITE_FIRST = "请先为当前事项拟写审批意见，或先选中已有的审批草稿。"


def _approval(text):
    """Keep the command language closed. No free-form opinion enters a card."""
    if len(text) > 160:
        return None
    # Extract the code before normalizing spaces to reject two joined fragments.
    code = None
    if choice := _TASK_CODE.search(text):
        code = choice[1].upper()
        text = text[: choice.start()].rstrip().removesuffix(",")
    elif choice := _NAMED_TASK.search(text):
        code = choice[1].upper()
        text = text[: choice.start()] + "原任务" + text[choice.end() :]
    text = text.replace(" ", "")
    if re.fullmatch(_HEAD + r"(?:拟|拟写|起草)(?:一?[个份条段版])?意见", text):
        return Followup("拟写", code, "oa", style="standard")
    if _CURRENT.fullmatch(text):
        return Followup("材料", code, "oa", contextual=not code)
    if match := _MATERIAL.fullmatch(text):
        weak = match["what"] in ("具体内容", "详细内容", "材料")
        return Followup("材料", code, "oa", contextual=weak and not code)
    # These modifiers have no free-form slots or execution semantics.
    request = text
    text = re.sub(r"^(?:本轮|这次|本次)(?:不用|不要用|不使用)(?:长期)?(?:记忆|偏好),?", "", text)
    personal = bool(re.match(r"^(?:请|请帮我|帮我)?按(?:照)?(?:我|本人)(?:的)?(?:习惯|偏好|常用格式)", text))
    if personal:
        text = re.sub(r"^(?:请|请帮我|帮我)?按(?:照)?(?:我|本人)(?:的)?(?:习惯|偏好|常用格式),?", "", text)
    keep_time = False
    layout = reminder = None
    for _ in range(4):
        prefix = re.match(
            r"^(保留时间|保留起止时间|保留原时间|保留时段|提醒核对时间|分点|分条|按段落),?", text
        )
        suffix = re.search(
            r",?(?:并|再)?(提醒核对时间|提醒我核对时间|加上时间核对提醒|核对提醒|分点|分条|分点写|改成分点|改成段落|按段落)$",
            text,
        )
        token = prefix or suffix
        if not token:
            break
        name = token[1]
        text = text[token.end() :] if prefix else text[: token.start()]
        if name.startswith("保留"):
            keep_time = True
        elif "提醒" in name:
            reminder = "time" if "时间" in name else "normal"
        else:
            current = "paragraph" if "段落" in name else "points"
            if layout and layout != current:
                raise Clarify("请只选择一种格式，分点或段落。")
            layout = current
    if personal and re.fullmatch(r"(?:拟写|写|拟|起草)一[版份条]", text):
        text = "拟写审批意见"
    if not text and (layout or reminder):
        return Followup(
            "改写",
            code,
            "oa",
            contextual=not code,
            layout=layout,
            reminder=reminder,
            personal=personal,
            keep_time=keep_time,
        )
    draft = _DRAFT.fullmatch(text)
    if match := draft or _REWRITE.fullmatch(text):
        if not draft and not (match["verb"] or match["suffix"] or match["topic"]):
            return None
        style = match["style"]
        if style:
            style = "formal" if style in ("正式", "书面") else "standard" if style == "标准" else "short"
        return Followup(
            "拟写" if draft else "改写",
            code,
            "oa",
            style=style or "standard",
            explicit_style=bool(style),
            personal=personal,
            layout=layout,
            reminder=reminder,
            keep_time=keep_time,
            contextual=not draft and not code and not match["topic"],
        )
    # A request to draft and submit in the same turn cannot be downgraded
    # silently to a partial edit, or turned into a request for a model to act.
    if (
        (personal and re.search("拟|写|改|批准|授权|提交", request))
        or _DRAFT.match(text)
        or re.match(_HEAD + "(?:把|将|修改|改写|编辑)" + _OA_REF + _OPINION, text)
        or (_MATERIAL.match(text) and re.search("授权|提交|同意|通过|批准", text))
    ):
        raise Clarify("请单独发送「帮我拟一个审批意见」或「改得简短一点」。不会授权或提交。")
    return None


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
    if opinion := _approval(text):
        return opinion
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
        return Followup(
            "修改", match["code"], "log", _duration(match["hours"], match["half"]),
            named_hours=bool(re.match(_HEAD + r"(?:把|将)?(?:工作)?日志", text)),
        )
    if match := _COMMAND.fullmatch(text):
        obj = match["object"]
        family = "log" if "日志" in obj or obj == "填报" else "oa" if "办理" in obj or "待办" in obj else None
        action = {"看看": "查看", "重新打开": "恢复", "编辑": "修改"}.get(match["action"], match["action"])
        if match["detail"] and action != "查看":
            raise Clarify(_INVALID)
        return Followup(
            action, match["code"], family, explicit_resume=text.startswith(("继续原任务", "续办原任务"))
        )
    if re.fullmatch(_HEAD + r"(继续|续办|继续办理|接着办理|继续处理|继续刚才的|继续上一个|继续(?:办理)?刚才的?那[个项条])", text):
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
    from .conversation_context import previous_ticket

    ctx = row.get("context")
    ticket = previous_ticket(row)
    if ticket == 0:
        return None
    before_ticket = row["ticket"]
    target = ticket
    while True:
        previous = db.execute(
            """SELECT t.ticket,b.kind,b.code,b.task_id,t.prompt,t.input_hash,t.answer,t.state,d.reply_hash,c.version,
                (c.resolved_task=l.task_id) AS linked_task,
                (json_type(c.options,'$.digestSelection') IS NOT NULL) AS is_digest
            FROM conversation_turns t LEFT JOIN conversation_turn_contexts c ON c.turn=t.id
            LEFT JOIN conversation_decisions d ON d.turn=t.id
            LEFT JOIN conversation_task_turns l ON l.turn=t.id
            LEFT JOIN conversation_business_tasks b ON b.task_id=l.task_id AND b.subject=t.subject
                AND b.conversation=t.conversation AND b.epoch=t.epoch
            WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.ticket<? AND (? IS NULL OR t.ticket=?)
            ORDER BY t.ticket DESC LIMIT 1""",
            (row["subject"], row["conversation"], row["epoch"], before_ticket, target, target),
        ).fetchone()
        if not previous or not previous["task_id"]:
            return None
        if (
            previous["state"] != "answered"
            or not previous["answer"]
            or sha256(previous["answer"].encode()).hexdigest() != previous["reply_hash"]
            or sha256(previous["prompt"].strip().encode()).hexdigest() != previous["input_hash"]
        ):
            raise Clarify("上一次回复尚未核实，请打开原任务核对。", outcome="reselect", reason="task_receipt")
        if previous["is_digest"] and previous["kind"] == "query" and ctx and not ctx.get("selected"):
            before_ticket = previous["ticket"]
            target = None
            earlier = db.execute(
                """SELECT ticket FROM conversation_turns
                   WHERE subject=? AND conversation=? AND epoch=? AND ticket<?
                   ORDER BY ticket DESC LIMIT 1""",
                (row["subject"], row["conversation"], row["epoch"], before_ticket),
            ).fetchone()
            if not earlier or earlier["ticket"] not in ctx["seen"]:
                return None
            target = earlier["ticket"]
            continue
        return previous


def focus(db, row, ref):
    """Only an adjacent, verified detail or explicit selection can narrow ambiguity."""
    if ref.code:
        return ref
    previous = last_reference(db, row)
    if ref.action in ("材料", "拟写", "改写"):
        if not previous or previous["kind"] not in ("single", "batch"):
            if (row.get("context") or {}).get("selection") == "incomplete":
                raise Clarify(_SELECT, menu="oa")
            if ref.contextual and (not previous or previous["kind"] != "query"):
                return None
            raise Clarify(_SELECT, menu="oa")
        code = previous["code"]
        # New replies carry a verified task link, not a code in the public body.
        # Preserve the extra consistency check for legacy signed replies.
        if "\n任务编号 " in previous["answer"]:
            if not re.search(r"\n任务编号 " + re.escape(code) + r"(?:。|\n|$)", previous["answer"]):
                raise Clarify(_SELECT)
        elif not previous["version"] or not previous["linked_task"]:
            raise Clarify(_SELECT)
        if ref.action == "改写" and ref.contextual:
            prior = parse(previous["prompt"])
            if not (
                prior
                and prior.action in ("拟写", "改写")
                and (not prior.code or prior.code == code)
                and previous["answer"].startswith(OPINION_SAVED)
            ):
                raise Clarify(_WRITE_FIRST)
        return replace(ref, code=code)
    if ref.detail:
        if not previous:
            raise Clarify("请先选定本会话中的一项任务，或发送「查看第二条详情」并指定清单。", menu="task")
        if previous["kind"] == "query":
            return None
        return Followup("查看", previous["code"], detail=True)
    if ref.hours and not ref.code and previous and previous["kind"] == "fill":
        prior = parse(previous["prompt"])
        if prior and prior.action == "修改" and prior.code and prior.code.upper() == previous["code"]:
            return Followup("修改", previous["code"], "log", ref.hours)
    return ref


def _unique_log(db, row, task):
    """A named hours edit may cross ordinary chat, never a choice or a competing card."""
    ctx = row["context"]
    if task["kind"] != "fill" or ctx["selection"] or ctx["options"].get("priorPick"):
        return False
    scope = row["subject"], row["conversation"], row["epoch"], task["task_id"]
    return not db.execute(
        """SELECT 1 FROM conversation_business_tasks
             WHERE subject=? AND conversation=? AND epoch=? AND task_id<>? AND kind IN ('fill','preview')
           UNION ALL SELECT 1 FROM conversation_task_focus
             WHERE subject=? AND conversation=? AND epoch=? AND state!='resolved' AND (task_id IS NOT ? OR state NOT IN ('bound','intent'))
           LIMIT 1""", scope * 2,
    ).fetchone()


def choose(db, service, row, action, *, family=None, code=None, day=None, named_hours=False):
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
        query += " AND b.kind IN ('single','batch','fill','preview','controlled')"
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
    from . import conversation_context

    ctx = row.get("context")
    if ctx:
        target = conversation_context.task_for_selection(db, row, accept_handoff=not (code or day),
                                                        reopening=action in ("继续", "续办"))
        if target:
            query += " AND b.task_id=?"
            params.append(target)
        if (
            not target
            and not (code or day)
            and ctx["selection"] in ("incomplete", "detached", "unavailable_view")
        ):
            raise Clarify("请在共享会话中选择或引用对应事项。", menu=family or "task")
        query += """ AND EXISTS (SELECT 1 FROM conversation_task_turns x JOIN conversation_turns p ON p.id=x.turn
                      WHERE x.task_id=b.task_id AND p.ticket IN (SELECT value FROM json_each(?))
                      AND p.state='answered' AND p.conversation=b.conversation AND p.epoch=b.epoch)"""
        import json

        params.append(json.dumps(list(ctx["seen"])))
    # Resolve identity independently of the requested action. A second
    # restorable card is still a distinct candidate for "continue" or "cancel".
    rows = db.execute(query + " ORDER BY t.rowid DESC", params)
    matches = []
    for task in rows:
        if not (code or day) and task["status"] not in ACTIVE_TASK_STATUSES | {"outcome_unknown"}:
            if not cards.describe(db, task).get("canRestore"):
                continue
        _check(db, service, task)
        matches.append(task)
        if len(matches) == 6:
            break
    if len(matches) == 1:
        task = matches[0]
        if not (code or day):
            previous = last_reference(db, row)
            if (previous and previous["task_id"] != task["task_id"]
                    or ctx and not previous and action != "查看"
                    and not (named_hours and _unique_log(db, row, task))):
                raise Clarify(
                    "未核实原事项，未改动其他任务。请重新选择原任务。",
                    menu=family or "task", outcome="reselect", reason="task_changed",
                )
            state = cards.describe(db, task)
            allowed = {"修改": "canModify", "恢复": "canRestore", "取消": "canCancel"}.get(action)
            if (allowed and not state.get(allowed)
                    or not allowed and action != "查看" and state["status"] == "expired"):
                raise Clarify("所选核对卡已过期或不符合操作条件。请重新选择或引用原事项。", outcome="reselect", reason="card_changed")
        conversation_context.selected_task(db, row, task, action)
        return task
    if not matches:
        raise Clarify(
            "未找到唯一可用的原任务。请在本会话中选择或引用对应事项。",
            outcome="reselect", reason="task_unavailable",
        )
    raise Clarify("有多个候选任务，尚未操作。请点选或引用要办理的那一项。",
                  menu=family or "task")
