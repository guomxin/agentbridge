"""Single-step host semantic proposals with central zero-trust adjudication.

Hosts never execute business MCP tools during a shared turn. When a turn does
not hit a fast deterministic central command and the host advertises
``proposalProtocol: 1``, central exposes a permission-filtered schema of at
most six bounded actions (four read-only, two prepare-only card openings; never
authorize/commit/submit). The host may invoke ``action="propose"`` at most once
per turn; central validates authority, session state, read-only downgrades and
uniqueness, rotates ``snapshotId``, and returns either ``mode="direct"`` or
``mode="synthesize"`` (for one final tool-free model pass).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
import json
import re
import unicodedata
from zoneinfo import ZoneInfo

from . import actionable_results as actions
from . import conversation_compaction as compaction
from . import conversation_decisions as decisions
from . import conversation_pending as pending
from . import conversation_quality as quality
from . import conversation_skills as skills
from . import conversation_tasks as tasks
from . import conversation_worklog as worklog
from . import conversations as conv
from .business_skills import SkillRejected
from .chat_mirror import public_mirror_text
from .conversation_controls import enabled
from .conversation_oa_selection import WORKFLOW_NAMES
from .quick_queries import CAPABILITY as OA_PENDING_CAPABILITY
from .store_transactions import store_transaction
from .user_grants import CAPABILITY_PERMISSIONS

PROTOCOL_VERSION = 1
VIRTUAL_TOOL_NAME = "agentbridge_propose_action"

READ_ONLY_ACTIONS = frozenset((
    "oa_pending_lookup",
    "oa_pending_detail",
    "oa_work_log_preview",
    "taihua_log_query",
))
PREPARE_ACTIONS = frozenset((
    "oa_pending_prepare",
    "oa_work_log_prepare",
))
ALLOWED_ACTIONS = (
    "oa_pending_lookup",
    "oa_pending_detail",
    "oa_work_log_preview",
    "taihua_log_query",
    "oa_pending_prepare",
    "oa_work_log_prepare",
)

_MAX_PROPOSAL_BYTES = 4096
_MAX_KEYWORD_LEN = 80
_MAX_PREPARE_ITEMS = 20

# Explicit user read-only / no-card constraints ALWAYS hard-downgrade any
# model-proposed prepare action back to read-only lookup / preview.
_READ_ONLY_GUARD = re.compile(
    r"先(?:只|仅)(?:查|查询|看|核对|确认|检索)"
    r"|(?:只|仅)(?:查|查询|查看|核对|确认|看草稿|预览|给我看草稿)"
    r"|(?:暂不|先不|先别|不要|不用|无需|不|别|勿)(?:给我|帮我|替我)?(?:生成|创建|打开|发起|弹|出|建|开)(?:任何)?(?:审批|核对|填写|办理)?卡"
    r"|(?:暂不|先不|先别|不要|不用|无需|不|别|勿)(?:办理|审批|填报|填写|建卡|开卡)"
    r"|只在对话里(?:给我)?看草稿"
    r"|到此为止",
    re.IGNORECASE,
)
_RELATIVE_DAYS = {
    "today": 0,
    "今天": 0,
    "今日": 0,
    "yesterday": 1,
    "昨天": 1,
    "昨日": 1,
    "day_before_yesterday": 2,
    "前天": 2,
}
_ISO_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_CN_DATE = re.compile(r"^([0-9]{4})\s*年\s*([0-9]{1,2})\s*月\s*([0-9]{1,2})\s*日$")
_SHANGHAI = ZoneInfo("Asia/Shanghai")

_WORKFLOW_ALIASES = {
    **{k: k for k in WORKFLOW_NAMES},
    **{v: k for k, v in WORKFLOW_NAMES.items()},
    "请假": "leave",
    "请假单": "leave",
    "补签": "missed_punch",
    "补签单": "missed_punch",
    "报销": "travel_expense",
    "差旅": "travel_expense",
    "差旅报销": "travel_expense",
    "出差": "business_trip",
    "结算": "business_settlement",
    "结算单": "business_settlement",
    "加班": "overtime",
    "效能": "efficiency_data",
    "会议": "meeting_reply",
    "离职": "resignation",
    "续签": "labor_contract_renewal",
    "知识产权申报": "intellectual_property_declaration",
    "知识产权奖励": "intellectual_property_reward",
    "年假": "annual_leave_quota",
}

_ACTION_DESCRIPTIONS = {
    "oa_pending_lookup": "只读查询当前用户的 OA 待办清单，可按 title_keyword 或 workflow_type 筛选，不建卡不提交。",
    "oa_pending_detail": "只读查看当前会话 OA 待办清单中某一项的详情（按 item_number 或 title_keyword）。",
    "oa_work_log_preview": "只读汇总指定日期的 OA 已办/已发生成工作日志草稿，仅对话预览，不建卡不提交。",
    "taihua_log_query": "只读查询本人获授权的泰华日志（进展回顾、追踪、相似案例或评论）。",
    "oa_pending_prepare": "为当前会话 OA 待办清单中指定的一项或多项准备可信核对卡（仅准备核对卡，绝不授权或提交）。",
    "oa_work_log_prepare": "根据指定日期的 OA 已办/已发准备泰华工作日志填写卡（仅准备填写卡，绝不提交）。",
}


@dataclass(frozen=True)
class ProposalClaim:
    row: dict
    run: str
    message: str
    proposal: dict
    offered: tuple[str, ...]
    choice: dict | None = None
    preference: dict | None = None


def forbids_card(message: str) -> bool:
    if not isinstance(message, str):
        return False
    plain = unicodedata.normalize("NFKC", message)
    return bool(_READ_ONLY_GUARD.search(plain))


def _has_capability_grant(service, subject: str, capability: str) -> bool:
    perm = CAPABILITY_PERMISSIONS.get(capability)
    if not perm:
        return False
    grant = service.user_grants.get(subject)
    return bool(grant and perm in set(grant.get("permissions") or ()))


def _active_oa_list_summary(db, subject: str, conversation: str, epoch: int) -> dict | None:
    row = db.execute(
        """SELECT p.task, p.operation, p.code, p.source_hash, t.ticket
           FROM conversation_pending p
           JOIN conversation_turns t ON t.id = p.turn
           WHERE p.subject=? AND p.conversation=? AND p.epoch=?
             AND p.profile='query' AND p.operation IS NOT NULL AND t.state='answered'
           ORDER BY t.ticket DESC LIMIT 1""",
        (subject, conversation, epoch),
    ).fetchone()
    if not row:
        return None
    return {
        "task": row["task"],
        "operation": row["operation"],
        "code": row["code"],
        "source_hash": row["source_hash"],
        "ticket": row["ticket"],
    }


def available_proposals(service, db, row: dict, subject: str) -> dict | None:
    """Build the permission-filtered v1 proposal bundle for an ordinary turn."""
    if not service or not subject:
        return None
    try:
        catalog, _ = skills._catalog(service, subject)
    except Exception:
        return None
    by_id = {item["id"]: item for item in catalog.get("items") or ()}
    task_actions_on = enabled("task-actions")

    actions_spec: list[dict] = []
    if _has_capability_grant(service, subject, OA_PENDING_CAPABILITY):
        actions_spec.append({"action": "oa_pending_lookup", "effect": "read"})
        if _active_oa_list_summary(db, subject, row["conversation"], row["epoch"]):
            actions_spec.append({"action": "oa_pending_detail", "effect": "read"})
        oa_skill = by_id.get("oa-pending")
        if oa_skill and task_actions_on and any(
            p in oa_skill.get("profiles", {}) for p in ("single", "batch")
        ):
            actions_spec.append({"action": "oa_pending_prepare", "effect": "prepare"})

    wl_skill = by_id.get("oa-work-log")
    if wl_skill:
        wl_profiles = wl_skill.get("profiles", {})
        if "preview" in wl_profiles:
            actions_spec.append({"action": "oa_work_log_preview", "effect": "read"})
        if "fill" in wl_profiles and task_actions_on:
            actions_spec.append({"action": "oa_work_log_prepare", "effect": "prepare"})

    log_sources: list[dict] = []
    seen_sources: set[str] = set()
    for sid in ("log-review", "issue-tracking", "similar-cases"):
        item = by_id.get(sid)
        if not item:
            continue
        for pstate in item.get("profiles", {}).values():
            for src in pstate.get("sources") or ():
                if src not in seen_sources:
                    seen_sources.add(src)
                    log_sources.append({
                        "source_id": src,
                        "name": (catalog.get("source_names") or {}).get(src, src),
                    })
    if log_sources:
        actions_spec.append({
            "action": "taihua_log_query",
            "effect": "read",
            "sources": log_sources,
        })

    if not actions_spec:
        return None

    action_names = [entry["action"] for entry in actions_spec]
    tool_schema = {
        "name": VIRTUAL_TOOL_NAME,
        "description": (
            "当且仅当用户明确要求查询本人业务数据（OA待办、OA工作日志、泰华日志）或准备可信办理/填写卡时调用。"
            "普通闲聊、知识问答或不需要查业务时绝对不要调用，直接用自然语言回答。"
            "本工具仅提交只读或核对卡准备提案，由中央核验权限后执行，绝不会自动审批或提交。"
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["action", "arguments"],
            "properties": {
                "action": {
                    "type": "string",
                    "enum": action_names,
                    "description": "；".join(
                        f"{name}: {_ACTION_DESCRIPTIONS[name]}" for name in action_names
                    ),
                },
                "arguments": {
                    "type": "object",
                    "description": (
                        "结构化参数："
                        "oa_pending_lookup 支持 title_keyword, workflow_type；"
                        "oa_pending_detail 支持 item_number 或 title_keyword；"
                        "oa_pending_prepare 支持 item_numbers (数组) 或 title_keyword；"
                        "oa_work_log_preview 支持 date (YYYY-MM-DD/today/yesterday/day_before_yesterday), collections (done/sent数组)；"
                        "oa_work_log_prepare 额外支持 hours (0.5..16), project；"
                        "taihua_log_query 支持 date, purpose (review/track/search/comments), source_id, project_hint。"
                    ),
                },
            },
        },
    }
    action_hints = "；".join(_PROMPT_ARG_HINTS[name] for name in action_names)
    prompt_hint = (
        "若用户要求查询本人 OA 待办、OA 工作日志草稿、泰华日志，或打开核对/填写卡（绝不自动提交），"
        "请勿声称无法访问业务系统，而应仅输出单行结构化提案："
        '[[AGENTBRIDGE_PROPOSE:{"action":"<动作>","arguments":{...}}]]。'
        f"可用动作及参数：{action_hints}。"
        "用户提及具体标题、关键字或筛选条件时必须填入对应参数（如 title_keyword）。"
        "普通问答直接正常回复，勿输出该标记。"
    )
    return {
        "version": PROTOCOL_VERSION,
        "toolName": VIRTUAL_TOOL_NAME,
        "actions": actions_spec,
        "tool": tool_schema,
        "promptHint": prompt_hint,
    }


_PROMPT_ARG_HINTS = {
    "oa_pending_lookup": "oa_pending_lookup（参数：title_keyword 标题关键字、workflow_type 流程类别，均可选）",
    "oa_pending_detail": "oa_pending_detail（参数：item_number 序号 或 title_keyword 标题关键字）",
    "oa_pending_prepare": "oa_pending_prepare（参数：item_numbers 序号数组 或 title_keyword 标题关键字）",
    "oa_work_log_preview": "oa_work_log_preview（参数：date 如 today/yesterday/YYYY-MM-DD、collections 如 [\"done\",\"sent\"]）",
    "oa_work_log_prepare": "oa_work_log_prepare（参数：date、hours 0.5..16、project、collections）",
    "taihua_log_query": "taihua_log_query（参数：date、purpose 如 review/track/search/comments、source_id、project_hint）",
}


def _clean_text(value, *, max_len: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = unicodedata.normalize("NFKC", value).strip()
    if not text or len(text) > max_len or "\0" in text:
        return None
    return text


def _keyword_arg(args: dict) -> str | None:
    for key in ("title_keyword", "keyword", "query"):
        value = _clean_text(args.get(key), max_len=_MAX_KEYWORD_LEN)
        if value:
            return value
    return None


def _validate_proposal_payload(raw_proposal, offered: tuple[str, ...]) -> dict | None:
    if not isinstance(raw_proposal, dict):
        return None
    if set(raw_proposal) - {"action", "arguments"}:
        return None
    action = raw_proposal.get("action")
    arguments = raw_proposal.get("arguments")
    if not isinstance(action, str) or action not in ALLOWED_ACTIONS or action not in offered:
        return None
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return None
    try:
        encoded = json.dumps(arguments, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        return None
    if len(encoded) > _MAX_PROPOSAL_BYTES or b"\x00" in encoded:
        return None
    return {"action": action, "arguments": arguments}


def claim_proposal(db, row, run: str, data: dict) -> ProposalClaim | dict:
    """Atomically verify and reserve the single allowed proposal slot on a running turn."""
    from .conversation_turns import STOP

    if (
        row["state"] != "running"
        or not row["snapshot"]
        or row["run"] != run
        or row["id"] != data.get("turnId")
        or row["snapshot"] != data.get("snapshotId")
    ):
        return {"allowed": False}
    decision = db.execute(
        "SELECT system_hash,reply_hash FROM conversation_decisions WHERE turn=?",
        (row["id"],),
    ).fetchone()
    if decision and (decision["reply_hash"] or decision["system_hash"]):
        return {"allowed": False}
    ctx_row = db.execute(
        "SELECT options,selection,selected,sources FROM conversation_turn_contexts WHERE turn=?",
        (row["id"],),
    ).fetchone()
    if not ctx_row:
        return {"allowed": False}
    options = json.loads(ctx_row["options"] or "{}")
    if options.get("proposalProtocol") != PROTOCOL_VERSION:
        return {"allowed": False}
    offered = tuple(a for a in (options.get("proposalsOffered") or ()) if isinstance(a, str))
    if not offered:
        return {"allowed": False}
    if int(options.get("proposalCount") or 0) >= 1:
        return {"allowed": False}
    proposal = _validate_proposal_payload(data.get("proposal"), offered)
    if proposal is None:
        db.execute(
            """UPDATE conversation_turn_contexts
               SET options=json_set(options,'$.proposalCount',1,'$.proposal',json(?))
               WHERE turn=?""",
            (
                json.dumps({
                    "action": str((data.get("proposal") or {}).get("action") or "invalid")[:64]
                    if isinstance(data.get("proposal"), dict) else "invalid",
                    "effectiveAction": None,
                    "mode": "rejected",
                    "downgradedReadOnly": False,
                    "reason": "proposal_invalid",
                }, ensure_ascii=False),
                row["id"],
            ),
        )
        return {"allowed": False, "reason": "proposal_invalid"}

    # Atomically consume the single proposal slot and clear the old snapshot
    # while resolving external reads/prepares outside the DB lock. Clearing
    # snapshot makes resolving() / _live() true during I/O and immediately
    # blocks any stale check/finish/propose using S1.
    db.execute("UPDATE conversation_turns SET snapshot=NULL WHERE id=?", (row["id"],))
    db.execute(
        """UPDATE conversation_turn_contexts
           SET options=json_set(options,'$.proposalCount',1,'$.streamable',json('false'))
           WHERE turn=?""",
        (row["id"],),
    )
    choice = db.execute("SELECT choice FROM conversation_decisions WHERE turn=?", (row["id"],)).fetchone()
    frozen = db.execute("SELECT preference FROM conversation_turn_bindings WHERE turn=?", (row["id"],)).fetchone()
    context = {
        "seen": dict(json.loads(ctx_row["sources"] or "[]")),
        "selected": ctx_row["selected"],
        "selection": ctx_row["selection"],
        "options": {**options, "proposalCount": 1, "streamable": False},
    }
    return ProposalClaim(
        row=dict(
            row,
            snapshot=None,
            context=context,
            input_budget=int(options.get("inputBudget") or compaction.INPUT_BYTES),
            context_protocol=int(options.get("contextProtocol") or 1),
            proposal_protocol=PROTOCOL_VERSION,
        ),
        run=run,
        message=row["prompt"] or "",
        proposal=proposal,
        offered=offered,
        choice=json.loads(choice[0]) if choice else None,
        preference=json.loads(frozen[0]) if frozen else decisions.preference(db, row["conversation"]),
    )


def _resolve_date(raw_date, today: date) -> str | None:
    if not isinstance(raw_date, str):
        return None
    text = unicodedata.normalize("NFKC", raw_date).strip().lower()
    if text in _RELATIVE_DAYS:
        return (today - timedelta(days=_RELATIVE_DAYS[text])).isoformat()
    if _ISO_DATE.fullmatch(text):
        try:
            date.fromisoformat(text)
            return text
        except ValueError:
            return None
    m = _CN_DATE.fullmatch(text)
    if m:
        try:
            return date(int(m[1]), int(m[2]), int(m[3])).isoformat()
        except ValueError:
            return None
    return None


def _normalize_workflow_type(value) -> str | None:
    text = _clean_text(value, max_len=64)
    if not text:
        return None
    return _WORKFLOW_ALIASES.get(text) or _WORKFLOW_ALIASES.get(text.lower())


def _match_oa_items(items: list[dict], *, keyword: str | None, workflow: str | None) -> list[tuple[int, dict]]:
    from agentbridge.adapters.seeyon_pending_batch import pending_workflow

    kw_lower = keyword.lower() if keyword else None
    matched: list[tuple[int, dict]] = []
    for num, item in enumerate(items, 1):
        title = pending._public_label(item.get("title")) or ""
        wf = pending_workflow(item)
        if workflow and wf != workflow:
            continue
        if kw_lower and kw_lower not in title.lower():
            continue
        matched.append((num, item))
    return matched


def _format_filtered_lookup(
    items: list[dict],
    matched: list[tuple[int, dict]],
    *,
    keyword: str | None,
    workflow: str | None,
    notice_kind: str | None = None,
) -> str:
    parts = []
    if workflow:
        parts.append(f"类别「{WORKFLOW_NAMES.get(workflow, workflow)}」")
    if keyword:
        parts.append(f"标题包含「{keyword}」")
    criteria = "且".join(parts)
    prefix = "按本轮只读要求已先查询 OA 待办，未生成审批卡。\n" if notice_kind == "readonly" else ""
    extra_footer = "（当前会话原无待办清单，本次已先只读查询，未生成审批卡。）" if notice_kind == "no_list" else ""
    if not matched:
        return (
            f"{prefix}已查询你的 OA 待办（共 {len(items)} 项），"
            f"未找到符合条件（{criteria}）的待办。本次未生成审批卡，未提交。{extra_footer}"
        )
    lines = [f"{prefix}已查询你的 OA 待办（共 {len(items)} 项），找到 {len(matched)} 项符合条件（{criteria}）："]
    size = 0
    shown_nums: list[int] = []
    for num, item in matched[:20]:
        valid_num, line = pending._labeled_line(num, item)
        size += len(line.encode("utf-16-le")) // 2 + 1
        if size > 2300:
            lines.append("其余匹配事项未显示，不能按本结果选择。")
            break
        lines.append(line)
        if valid_num is not None:
            shown_nums.append(valid_num)
    if len(matched) > 20:
        lines.append(f"（仅展示前 20 项，共 {len(matched)} 项匹配）")
    if shown_nums:
        first_num = shown_nums[0]
        lines.append(
            f"如需核对并办理，请发送「办理第 {first_num} 项」；"
            f"查看详情可发送「查看最近清单第 {first_num} 项详情」。本次未生成审批卡，未提交。{extra_footer}"
        )
    else:
        lines.append(f"本次未生成审批卡，未提交。{extra_footer}")
    return "\n".join(lines)


def _execute_oa_pending_lookup(
    service, subject, token, host, claim, args, still_active, *, notice_kind: str | None = None
):
    keyword = _keyword_arg(args)
    workflow = _normalize_workflow_type(args.get("workflow_type"))
    if args.get("workflow_type") and workflow is None and not keyword:
        # Preserve an unrecognized workflow label as a safe title keyword fallback.
        keyword = _clean_text(args.get("workflow_type"), max_len=_MAX_KEYWORD_LEN)
    query_claim = replace(claim, message="查询我的 OA 待办")
    with service.tasks._connect() as db:
        session = actions._oa_session(db, subject)
    if session and session["state"] in ("expired", "awaiting_login"):
        from . import conversation_login
        return conversation_login.begin(service, host, query_claim, "oa", read=True)
    result = pending.start(
        service,
        subject,
        host,
        query_claim,
        still_active=still_active,
        choice=None,
        attach=lambda db, tid, k: tasks._attach(db, service, host, query_claim, tid, k),
    )
    if result.get("reason") == "oa_login":
        return quality.direct(result["reply"], result.get("outcome", "continue"), "oa_login", purpose="task")
    reply = result["reply"]
    if keyword or workflow:
        with service.tasks._connect() as db:
            db.execute("BEGIN")
            src = db.execute(
                "SELECT * FROM conversation_pending WHERE task=? AND subject=?",
                (result["taskId"], subject),
            ).fetchone()
            if src and src["operation"]:
                items = pending._rows(db, src, fresh=False)
                matched = _match_oa_items(items, keyword=keyword, workflow=workflow)
                reply = _format_filtered_lookup(
                    items, matched, keyword=keyword, workflow=workflow, notice_kind=notice_kind
                )
    elif notice_kind == "readonly":
        reply = reply + "\n按本轮只读要求仅查询待办清单，未生成审批卡、未提交。"
    elif notice_kind == "no_list":
        reply = reply + "\n当前会话原无 OA 待办清单，本次已先只读查询，未生成审批卡。请确认序号后再发送「办理第 1 项」。"
    return tasks._reply(
        service,
        query_claim,
        result["taskId"],
        reply,
        outcome="continue",
        reason="proposal_pending_lookup",
    )


def _execute_oa_pending_detail(service, subject, host, claim, args, still_active):
    row = claim.row
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        pending._authority(service, db, subject)
        src = _active_oa_list_summary(db, subject, row["conversation"], row["epoch"])
        if not src:
            return quality.direct(
                "当前会话还没有 OA 待办清单，请先发送「查询我的 OA 待办」。本次未操作。",
                "clarify",
                "proposal_no_list",
                purpose="task",
            )
        items = pending._rows(db, {**src, "subject": subject}, fresh=False)
    num = args.get("item_number")
    keyword = _keyword_arg(args)
    target_num = None
    if isinstance(num, int) and not isinstance(num, bool) and 1 <= num <= len(items):
        target_num = num
    elif keyword:
        matched = _match_oa_items(items, keyword=keyword, workflow=None)
        if not matched:
            return quality.direct(
                f"当前会话的 OA 待办清单中未找到包含「{keyword}」的事项；如需更新列表，请发送「查询我的 OA 待办」。本次未操作。",
                "clarify",
                "proposal_no_match",
                purpose="task",
            )
        if len(matched) > 1:
            nums = "、".join(f"第 {n} 项" for n, _ in matched[:6])
            return quality.direct(
                f"当前待办清单中有 {len(matched)} 项包含「{keyword}」（{nums}），请明确发送「查看最近清单第 X 项详情」。本次未操作。",
                "clarify",
                "proposal_ambiguous",
                purpose="task",
            )
        target_num = matched[0][0]
    else:
        return quality.direct(
            "请明确要查看当前清单的哪一项，例如「查看最近清单第 1 项详情」。本次未操作。",
            "clarify",
            "proposal_scope",
            purpose="task",
        )
    detail_claim = replace(claim, message=f"查看最近清单第 {target_num} 项详情")
    result = pending.start(
        service,
        subject,
        host,
        detail_claim,
        still_active=still_active,
        choice=None,
        attach=lambda db, tid, k: tasks._attach(db, service, host, detail_claim, tid, k),
    )
    return quality.direct(
        result["reply"],
        result.get("outcome", "continue"),
        "proposal_pending_detail",
        purpose="task",
    )


def _execute_oa_pending_prepare(service, subject, token, host, claim, args, still_active):
    row = claim.row
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        pending._authority(service, db, subject)
        src = _active_oa_list_summary(db, subject, row["conversation"], row["epoch"])
        items = pending._rows(db, {**src, "subject": subject}, fresh=False) if src else None
    if not src or items is None:
        # Never jump straight to opening a write card without an active list in
        # this conversation: perform a read-only lookup first so the user sees
        # exact authoritative item numbers before choosing to prepare.
        return _execute_oa_pending_lookup(
            service, subject, token, host, claim, args, still_active, notice_kind="no_list"
        )

    raw_nums = args.get("item_numbers")
    keyword = _keyword_arg(args)
    selected_nums: list[int] = []
    if isinstance(raw_nums, list) and raw_nums:
        if (
            len(raw_nums) > _MAX_PREPARE_ITEMS
            or any(not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= len(items) for n in raw_nums)
        ):
            return quality.direct(
                f"当前待办清单共有 {len(items)} 项，请提供有效的序号（1 至 {len(items)}），本次未发起办理。",
                "clarify",
                "proposal_invalid_number",
                purpose="task",
            )
        seen: set[int] = set()
        for n in raw_nums:
            if n not in seen:
                seen.add(n)
                selected_nums.append(n)
    elif keyword:
        matched = _match_oa_items(items, keyword=keyword, workflow=None)
        if not matched:
            return quality.direct(
                f"当前待办清单中未找到标题包含「{keyword}」的事项。如需更新列表，请发送「查询我的 OA 待办」；本次未发起办理。",
                "clarify",
                "proposal_no_match",
                purpose="task",
            )
        if len(matched) > 1:
            preview = "\n".join(
                f"第 {n} 项　{(pending._public_label(it.get('title')) or '待办')[:50]}"
                for n, it in matched[:8]
            )
            return quality.direct(
                f"当前待办清单中有 {len(matched)} 项匹配「{keyword}」，请明确发送「办理第 X 项」确认目标（本次未建卡）：\n{preview}",
                "clarify",
                "proposal_ambiguous",
                purpose="task",
            )
        selected_nums = [matched[0][0]]
    else:
        return quality.direct(
            "请明确要核对办理的待办序号（例如「办理第 1 项」），本次未发起办理。",
            "clarify",
            "proposal_scope",
            purpose="task",
        )

    ordinal_text = "、".join(str(n) for n in selected_nums)
    prep_claim = replace(claim, message=f"办理最近清单第 {ordinal_text} 项待办")
    result = pending.start(
        service,
        subject,
        host,
        prep_claim,
        still_active=still_active,
        choice=None,
        attach=lambda db, tid, k: tasks._attach(db, service, host, prep_claim, tid, k),
    )
    return tasks._reply(
        service,
        prep_claim,
        result["taskId"],
        result["reply"],
        outcome=result.get("outcome", "continue"),
        reason=result.get("reason", "pending_selected"),
    )


def _execute_work_log(service, subject, token, host, claim, args, *, profile: str, today: date, still_active):
    day = _resolve_date(args.get("date"), today)
    if not day:
        return quality.direct(
            "请指定一个有效的工作日志日期（例如今天、昨天或 YYYY-MM-DD），本次未操作。",
            "clarify",
            "proposal_worklog_date",
            purpose="task",
        )
    raw_cols = args.get("collections")
    col_map = {"done": "已办", "sent": "已发", "已办": "已办", "已发": "已发"}
    cols: list[str] = []
    if isinstance(raw_cols, list):
        for c in raw_cols:
            mapped = col_map.get(str(c).strip().lower())
            if mapped and mapped not in cols:
                cols.append(mapped)
    if not cols:
        return quality.direct(
            "请明确使用 OA 已办、已发或两者生成工作日志，本次未操作。",
            "clarify",
            "proposal_worklog_source",
            purpose="task",
        )
    parts = [f"把我在 {day} 的 OA {'和'.join(cols)}"]
    if profile == "fill":
        hours = args.get("hours")
        if hours is not None:
            try:
                h = float(hours)
            except (TypeError, ValueError):
                return quality.direct(
                    "工时须为 0.5 至 16 小时（按半小时递增），本次未操作。",
                    "clarify",
                    "proposal_worklog_hours",
                    purpose="task",
                )
            if not (0.5 <= h <= 16.0 and abs(h * 2 - round(h * 2)) < 1e-6):
                return quality.direct(
                    "工时须为 0.5 至 16 小时（按半小时递增），本次未操作。",
                    "clarify",
                    "proposal_worklog_hours",
                    purpose="task",
                )
            h_str = str(int(h)) if h.is_integer() else f"{h:.1f}"
            parts.append(f"填成 {h_str} 小时工作日志")
        else:
            parts.append("填成工作日志")
        project = _clean_text(args.get("project"), max_len=255)
        if project:
            parts.append(f"，项目：{project}")
    else:
        parts.append("整理成工作日志，只看草稿")
    canonical_msg = "".join(parts)
    parsed = worklog.parse(canonical_msg, profile, today=today)
    catalog, _ = skills._catalog(service, subject)
    item = next((i for i in catalog["items"] if i["id"] == "oa-work-log"), None)
    if not item or profile not in item.get("profiles", {}):
        return quality.direct(
            "当前账号未分配可用的工作日志助手或模式，本次未操作。",
            "decline",
            "skill_unavailable",
            purpose="task",
        )
    wl_claim = replace(claim, message=canonical_msg)
    return tasks._new_log(service, subject, host, token, wl_claim, parsed, item, today, still_active)


def _execute_taihua_log_query(service, subject, token, host, claim, args, *, today: date, still_active):
    from . import conversation_skill_logs as skill_logs
    from . import skill_turn

    purpose = str(args.get("purpose") or "review").strip().lower()
    skill_map = {
        "review": ("log-review", "review"),
        "track": ("issue-tracking", "track"),
        "search": ("similar-cases", "search"),
        "comments": ("log-review", "review"),
    }
    if purpose not in skill_map:
        purpose = "review"
    sid, profile = skill_map[purpose]
    catalog, _ = skills._catalog(service, subject)
    item = next((i for i in catalog["items"] if i["id"] == sid), None)
    if not item or profile not in item.get("profiles", {}):
        return quality.direct(
            "当前账号未分配可用的泰华日志查询助手，本次未查询。",
            "decline",
            "skill_unavailable",
            purpose="logs",
        )
    allowed_sources = item["profiles"][profile].get("sources") or []
    raw_norm = skill_turn._normalize(claim.message)
    if skill_turn._NO_FETCH.search(raw_norm):
        return quality.direct(
            "本轮要求不查询日志库，未执行查询。",
            "decline",
            "SKILL_LOG_SCOPE",
            purpose="logs",
        )
    skill_logs.require_readable(raw_norm)

    # Source selection: strictly bound to user's authorized sources and any
    # source explicitly named in the user's own message.
    named_source = skill_turn._source(catalog, raw_norm)
    requested_source = _clean_text(args.get("source_id"), max_len=64)
    if requested_source and requested_source not in allowed_sources:
        return quality.direct(
            "指定的数据源当前不可用或未获授权，已停止查询。",
            "reselect",
            "SKILL_LOG_SOURCE",
            purpose="logs",
        )
    if named_source:
        if named_source not in allowed_sources or (requested_source and requested_source != named_source):
            return quality.direct(
                "指定的数据源当前不可用或与本轮消息不一致，已停止查询。",
                "reselect",
                "SKILL_LOG_SOURCE",
                purpose="logs",
            )
        source_id = named_source
    elif requested_source:
        source_id = requested_source
    elif len(allowed_sources) == 1:
        source_id = allowed_sources[0]
    else:
        return quality.direct(
            "请明确要查询的已获准日志数据源名称，本次未查询。",
            "clarify",
            "SKILL_LOG_SCOPE",
            purpose="logs",
        )

    # Zero-trust owner anchor: extract ONLY from the user's raw message, never
    # fabricated by the model or inferred from chat history.
    owners = skill_turn._OWNER.findall(raw_norm)
    if (
        len(owners) != 1
        or owners[0].startswith("0")
        or int(owners[0]) >= 2**63
        or skill_logs._ADDITIONAL_ID.search(skill_turn._DAY.sub(" ", raw_norm))
    ):
        return quality.direct(
            "请明确已获准的日志来源、唯一人员编号（如「人员编号 17」）和日期。共享会话不会从历史推断人员。",
            "clarify",
            "SKILL_LOG_SCOPE",
            purpose="logs",
        )
    owner_id = owners[0]

    # Single valid date / calendar week resolution.
    raw_date = args.get("date")
    resolved_day = _resolve_date(raw_date, today)
    if not resolved_day:
        raw_dates = skill_turn._DAY.findall(raw_norm) + skill_logs._RELATIVE.findall(raw_norm)
        if len(raw_dates) == 1:
            resolved_day = raw_dates[0]
    if not resolved_day:
        return quality.direct(
            "请明确一个要查询日志的日期（如今天、昨天或 YYYY-MM-DD），本次未查询。",
            "clarify",
            "SKILL_LOG_SCOPE",
            purpose="logs",
        )

    source_name = (catalog.get("source_names") or {}).get(source_id) or source_id
    pid = skill_logs.project(raw_norm)
    project_clause = f" 项目编号 {pid}" if pid else ""
    if purpose == "comments" or skill_logs.comments(raw_norm):
        date_basis = "按评论发表日期" if skill_logs._COMMENT_DATE.search(raw_norm) else ""
        query_msg = f"请查看{source_name}中人员编号 {owner_id} 在 {resolved_day} 的工作日志评论{project_clause}{date_basis}"
    else:
        verb = {"review": "总结", "track": "分析", "search": "分析"}.get(purpose, "总结")
        query_msg = f"请{verb}{source_name}中人员编号 {owner_id} 在 {resolved_day} 的工作日志{project_clause}"

    choice = {
        "skill_id": sid,
        "version": item["version"],
        "profile": profile,
        "source_id": source_id,
    }
    return skills.resolve(
        service,
        subject,
        token,
        host,
        query_msg,
        choice,
        turn_id=claim.row["id"],
        today=today,
        claim=claim,
        preference=None,
        still_active=still_active,
    )


def _commit_proposal(store, service, pclaim: ProposalClaim, *, effective_action: str, downgraded: bool, decision: dict):
    from .conversation_turns import STOP

    row = pclaim.row
    tid = row["id"]
    with store_transaction(store) as db:
        if not decisions._live(db, pclaim):
            return STOP
        # Discard ordinary-pass context links before recomputing the
        # authoritative post-proposal turn decision.
        db.execute("DELETE FROM conversation_dependencies WHERE turn=?", (tid,))
        db.execute("DELETE FROM conversation_summary_reads WHERE turn=?", (tid,))
        db.execute("DELETE FROM conversation_memory_sources WHERE turn=?", (tid,))
        db.execute("DELETE FROM conversation_references WHERE turn=?", (tid,))
        db.execute("UPDATE conversation_turn_contexts SET usage=NULL WHERE turn=?", (tid,))
        claim_obj = decisions.Claim(
            row=row,
            run=pclaim.run,
            message=pclaim.message,
            choice=pclaim.choice,
            preference=pclaim.preference,
            intent=None,
        )
        if not decision:
            decision = quality.direct("当前无法核实该业务请求，请明确具体操作。本次未执行。", "clarify", "proposal_empty")
        prepared = decisions._prepare(db, service, claim_obj, decision)
        if prepared.get("mode") != "shared":
            return prepared
        mode = "direct" if "directReply" in prepared else "synthesize"
        # Ensure proposals never re-enable streaming or offer a second proposal round.
        prepared.pop("streamable", None)
        prepared.pop("proposals", None)
        audit = {
            "action": pclaim.proposal["action"],
            "effectiveAction": effective_action,
            "mode": mode,
            "downgradedReadOnly": downgraded,
            "outcome": decision.get("outcome", "continue" if mode == "synthesize" else "unknown"),
            "reason": decision.get("reason", "proposal_" + effective_action),
        }
        if mode == "synthesize":
            current_attempt = db.execute(
                "SELECT attempt FROM conversation_turns WHERE id=?", (tid,)
            ).fetchone()[0]
            min_attempt = int(current_attempt or 0) + 1
            db.execute(
                """UPDATE conversation_turn_contexts
                   SET options=json_set(options,'$.proposal',json(?),'$.streamable',json('false'),'$.proposalMinAttempt',?)
                   WHERE turn=?""",
                (json.dumps(audit, ensure_ascii=False), min_attempt, tid),
            )
        else:
            db.execute(
                """UPDATE conversation_turn_contexts
                   SET options=json_set(options,'$.proposal',json(?),'$.streamable',json('false'))
                   WHERE turn=?""",
                (json.dumps(audit, ensure_ascii=False), tid),
            )
        if mode == "direct":
            return {
                "mode": "direct",
                "turnId": tid,
                "snapshotId": prepared["snapshotId"],
                "directReply": prepared["directReply"],
            }
        out = {
            "mode": "synthesize",
            "turnId": tid,
            "snapshotId": prepared["snapshotId"],
            "history": prepared.get("history", []),
            "skillSystem": prepared["skillSystem"],
            "streamable": False,
        }
        if "inputBytes" in prepared:
            out["inputBytes"] = prepared["inputBytes"]
        return out


def resolve_proposal(store, service, host, token, pclaim: ProposalClaim) -> dict:
    """Execute one bounded host proposal outside the DB write lock, then commit."""
    from .conversation_turns import STOP

    def still_active():
        with store._connect() as db:
            db.execute("BEGIN")
            return bool(decisions._live(db, pclaim))

    row = pclaim.row
    subject = row["subject"]
    today = datetime.fromtimestamp(row["created"], _SHANGHAI).date()
    requested = pclaim.proposal["action"]
    args = pclaim.proposal["arguments"]
    downgraded = False
    effective = requested

    if requested == "oa_pending_prepare" and forbids_card(pclaim.message):
        effective = "oa_pending_lookup"
        downgraded = True
    elif requested == "oa_work_log_prepare" and forbids_card(pclaim.message):
        effective = "oa_work_log_preview"
        downgraded = True

    base_claim = decisions.Claim(
        row=row,
        run=pclaim.run,
        message=pclaim.message,
        choice=pclaim.choice,
        preference=pclaim.preference,
        intent=None,
    )

    try:
        try:
            if not skills._authorized(service, subject, token, host) or not still_active():
                with store_transaction(store) as db:
                    conv.stop_turns(
                        db, "id=? AND run=? AND state='running' AND snapshot IS NULL",
                        (row["id"], pclaim.run),
                    )
                return STOP
            if effective == "oa_pending_lookup":
                decision = _execute_oa_pending_lookup(
                    service, subject, token, host, base_claim, args, still_active,
                    notice_kind="readonly" if downgraded else None,
                )
            elif effective == "oa_pending_detail":
                decision = _execute_oa_pending_detail(service, subject, host, base_claim, args, still_active)
            elif effective == "oa_pending_prepare":
                if not enabled("task-actions"):
                    decision = quality.direct("共享任务操作已暂停。请在工作台核对原任务。", "decline", "task_paused", purpose="task")
                else:
                    decision = _execute_oa_pending_prepare(service, subject, token, host, base_claim, args, still_active)
            elif effective == "oa_work_log_preview":
                decision = _execute_work_log(
                    service, subject, token, host, base_claim, args, profile="preview", today=today, still_active=still_active
                )
            elif effective == "oa_work_log_prepare":
                if not enabled("task-actions"):
                    decision = quality.direct("共享任务操作已暂停。请在工作台核对原任务。", "decline", "task_paused", purpose="task")
                else:
                    decision = _execute_work_log(
                        service, subject, token, host, base_claim, args, profile="fill", today=today, still_active=still_active
                    )
            elif effective == "taihua_log_query":
                decision = _execute_taihua_log_query(
                    service, subject, token, host, base_claim, args, today=today, still_active=still_active
                )
            else:
                decision = quality.direct("不支持的业务提案类型，本次未执行任何操作。", "decline", "proposal_unsupported")
        except pending.PendingError as exc:
            if getattr(exc, "reason", None) == "oa_login":
                from . import conversation_login
                decision = conversation_login.begin(
                    service, host, base_claim, "oa", read=(effective == "oa_pending_lookup")
                )
            else:
                decision = exc.decision("task")
        except actions.ActionableResultError:
            decision = pending.PendingError.changed().decision("task")
        except worklog.WorkLogRequestError as exc:
            decision = exc.decision("task")
        except (ValueError, KeyError, PermissionError, SkillRejected):
            decision = quality.direct(
                "无法核实本次业务请求或权限，请确认登录后重试，勿重复提交。",
                "decline",
                "proposal_unavailable",
                purpose="task",
            )

        committed = _commit_proposal(
            store, service, pclaim, effective_action=effective, downgraded=downgraded, decision=decision
        )
        if committed == STOP:
            with store_transaction(store) as db:
                conv.stop_turns(
                    db, "id=? AND run=? AND state='running' AND snapshot IS NULL",
                    (row["id"], pclaim.run),
                )
        return committed
    except Exception:
        with store_transaction(store) as db:
            conv.stop_turns(
                db, "id=? AND run=? AND state='running' AND snapshot IS NULL",
                (row["id"], pclaim.run),
            )
        return STOP
