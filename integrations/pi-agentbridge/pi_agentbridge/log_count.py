"""Single-day personal work-log counts, independent of model history."""
from datetime import date, datetime, timedelta
import json
import re
import unicodedata
from zoneinfo import ZoneInfo

TOOL = "taihua_work_log_my_list"
_OFFSETS = {"今天": 0, "今日": 0, "昨天": -1, "昨日": -1, "前天": -2}
_DAY = "|".join(_OFFSETS) + r"|[0-9]{4}-[0-9]{2}-[0-9]{2}"
_SUBJECT = r"(?:泰华|本人|我|的|在){0,5}"
# Only a standalone, unfiltered request for a number. In particular, never
# collapse a database, team, skill, multi-day or write request to this read.
_COUNT = re.compile(
    r"(?:请)?(?:帮我)?(?:只读)?(?:查询|查一下|查看|查|统计一下|统计)?"
    rf"(?P<scope>{_SUBJECT}(?:北京时间)?(?P<day>{_DAY}){_SUBJECT})"
    r"(?:(?:有|写了|提交了)?(?:几|多少)条(?:工作)?日志"
    r"|(?:工作)?日志(?:(?:一?共)?有?(?:几|多少)条|(?:条数|数量)(?:是多少)?"
    r"|,?(?:请实际查询,)?(?:请)?(?:只|仅)?(?:回复|返回|告诉我|显示)"
    r"(?:查询日期[、,和])?(?:条数|数量)(?:[、,和]是否查全)?))"
    r"(?:[,。](?:不显示正文|不要正文|不写入|不做任何写入|只读)){0,4}"
    r"(?:。(?:[a-zA-Z0-9_-]+)?(?:网页|桌面)?(?:通知|功能|上线)?(?:验收|测试))?[。!?]?"
)


def beijing_day():
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def calendar_context(today):
    days = "，".join(f"{label}是{today + timedelta(days=_OFFSETS[label])}" for label in ("今天", "昨天", "前天"))
    return (f"本轮按北京时间（Asia/Shanghai）计算，{days}。明确指定的日期以本轮要求为准。"
            "历史对话中的日期和查询结果不能代替本轮查询。回答日志问题前核对本次实际查询日期、范围和完整性，"
            "未确认时说明原因，不得声称已查全。")


def count_day(message, today):
    if not isinstance(message, str) or len(message) > 180:
        return None
    text = unicodedata.normalize("NFKC", message).strip().replace(" ", "")
    match = _COUNT.fullmatch(text)
    if not match:
        return None
    scope = match["scope"]
    if not ("本人" in scope or "我" in scope) or not ("泰华" in scope or "工作日志" in text):
        return None
    token = match["day"]
    if token in _OFFSETS:
        return today + timedelta(days=_OFFSETS[token])
    try:
        return date.fromisoformat(token)
    except ValueError:
        return None


def verified_count(public, day, task_id, subject):
    """Accept only one complete page proven by this turn's authenticated task."""
    try:
        data = json.loads(public)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not task_id or not subject:
        return None
    op, obs, page = data.get("operationId"), data.get("taskObservation"), data.get("result")
    expected = {"taskId": task_id, "userSubject": subject, "capability": "taihua.work_log.my.list"}
    if (data.get("status") != "succeeded" or data.get("reused") or not isinstance(op, str) or not op.strip()
            or any(k in data and data[k] != v for k, v in expected.items())
            or not isinstance(obs, dict) or obs.get("schemaVersion") != "agentbridge.task-observation.v1"
            or obs.get("taskId") != task_id or obs.get("taskStatus") != "succeeded"
            or obs.get("operationIds") != [op] or obs.get("interactionIds") != []
            or not isinstance(page, dict) or page.get("startDate") != day or page.get("endDate") != day):
        return None
    rows, coverage = page.get("items"), page.get("coverage")
    if (not isinstance(rows, list) or len(rows) > 500 or not isinstance(coverage, dict)
            or coverage.get("basis") != "returned_records" or coverage.get("complete") is not True
            or page.get("hasMore") is not False or page.get("truncated") is not False
            or page.get("nextOffset") is not None or type(page.get("offset")) is not int or page["offset"] != 0
            or any(type(page.get(k)) is not int or page[k] != len(rows) for k in ("total", "count", "returnedCount"))
            or any(obj.get(k) for obj in (data, obs, page, coverage)
                   for k in ("error", "errorCode", "warnings", "warning", "interaction", "nextAction"))):
        return None
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("logDate") != day:
            return None
        key = row.get("id")
        if not isinstance(key, str) or not key.strip() or key.strip() in seen:
            return None
        seen.add(key.strip())
    return len(rows)


async def answer_count(central, day, emit):
    stamp = day.isoformat()
    if not central.task_context or TOOL not in central.contextual_reads or TOOL not in central.visible_tools():
        return f"{stamp} 的本人工作日志查询在当前会话不可用，未确认条数。"
    emit("tool_started", TOOL)
    public = await central.call(TOOL, {"start_date": stamp, "end_date": stamp, "limit": 500, "offset": 0})
    await central.require_binding()
    emit("tool_finished", TOOL)
    meta = central.task_context.meta or {}
    task_id = meta.get("io.agentbridge/task", {}).get("taskId")
    count = verified_count(public, stamp, task_id, central.subject)
    if count is None:
        return f"未能核实 {stamp} 的本人工作日志条数和完整性，请查看原任务的查询状态。"
    return f"{stamp}，{count} 条，已查全。"
