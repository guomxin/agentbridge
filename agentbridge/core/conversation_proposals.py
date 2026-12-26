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
from .conversation_pending import match_oa_items as _match_oa_items
from .conversation_oa_selection import WORKFLOW_NAMES, proposed_ordinals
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
    r"|(?:只|仅)(?:要|需|做|生成|给我|提供|看)?(?:文字|工作日志)?(?:草稿|预览|看)"
    r"|(?:不必|不用|无需|不要|别|勿|不)(?:办|处理|核对|打开|写入|填单|填表|录入)"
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
    "产品立项": "product_initiation",
    "产品立项审批单": "product_initiation",
    "产品审批": "product_initiation",
    "产品审批单": "product_initiation",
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
    return bool(_READ_ONLY_GUARD.search(re.sub(r"\s+", "", plain)))


def _has_capability_grant(service, subject: str, capability: str) -> bool:
    perm = CAPABILITY_PERMISSIONS.get(capability)
    if not perm:
        return False
    grant = service.user_grants.get(subject)
    return bool(grant and perm in set(grant.get("permissions") or ()))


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
        last = pending.latest_query(db, row)
        if last and last["state"] == "answered" and last["operation"]:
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


_SELECTION_CONFLICT = "待办标题、类别或序号与本轮要求不一致，请按当前清单明确选择。本次未操作。"


def _filters(message, args, *, lookup=False):
    """Never let a secondary selector silently override the first one."""
    text = unicodedata.normalize("NFKC", message).casefold()
    fields = {"title_keyword", "keyword", "query"}
    keywords = {_clean_text(args[k], max_len=_MAX_KEYWORD_LEN) for k in fields if k in args}
    if None in keywords or len(keywords) > 1 or set(args) - fields - {"workflow_type", "item_number", "item_numbers"}:
        raise pending.PendingError(_SELECTION_CONFLICT)
    keyword = next(iter(keywords), None)
    workflow = _normalize_workflow_type(args.get("workflow_type"))
    if "workflow_type" in args:
        if workflow is None:
            # Unrecognized category labels can only be used as literal title filters.
            raw = _clean_text(args["workflow_type"], max_len=_MAX_KEYWORD_LEN)
            if not lookup or not raw or keyword not in (None, raw):
                raise pending.PendingError(_SELECTION_CONFLICT)
            keyword = raw
        elif not any(alias.casefold() in text for alias, kind in _WORKFLOW_ALIASES.items() if kind == workflow):
            raise pending.PendingError(_SELECTION_CONFLICT)
    if lookup and not re.search(r"待办|(?<![a-z])oa(?![a-z])|流程|单子|单据|审批", text) and not workflow:
        raise pending.PendingError("请明确是否要查询本人的 OA 待办，本次未查询。")
    if keyword and keyword.casefold() not in text:
        raise pending.PendingError(_SELECTION_CONFLICT)
    if re.search(r"标题|关键[字词]", text) and not keyword:
        raise pending.PendingError(_SELECTION_CONFLICT)
    # A workflow mentioned outside a literal title is a separate filter.
    remainder = text.replace(keyword.casefold(), "") if keyword else text
    categories = {kind for alias, kind in _WORKFLOW_ALIASES.items() if alias.casefold() in remainder}
    if len(categories) > 1 or (workflow and categories and workflow not in categories):
        raise pending.PendingError(_SELECTION_CONFLICT)
    if not workflow and categories:
        workflow = categories.pop()
    titles = re.findall(r"""(?:标题|关键[字词])(?:含有|包含|含|为|是|[:=])?\s*['"‘“「《]([^'”’」》"]+)["'”’」》]""", text)
    if titles and (not keyword or set(titles) != {keyword.casefold()}):
        raise pending.PendingError(_SELECTION_CONFLICT)
    return keyword, workflow


def _targets(message, args, items, visible, *, prepare):
    keyword, workflow = _filters(message, args)
    numbers = args.get("item_numbers", []) if prepare else [args["item_number"]] if "item_number" in args else []
    try:
        explicit = proposed_ordinals(message)
    except ValueError as exc:
        raise pending.PendingError(_SELECTION_CONFLICT) from exc
    if (
        ("item_number" if prepare else "item_numbers") in args
        or not isinstance(numbers, list)
        or len(numbers) > _MAX_PREPARE_ITEMS
        or any(type(n) is not int or n not in visible for n in numbers)
        or ("item_numbers" in args and not numbers)
        or (explicit and set(explicit) != set(numbers))
    ):
        raise pending.PendingError(_SELECTION_CONFLICT)
    matches = [(n, it) for n, it in _match_oa_items(items, keyword=keyword, workflow=workflow) if n in visible]
    allowed = {n for n, _ in matches}
    if numbers and (not set(numbers) <= allowed or (not explicit and (not keyword or len(allowed) != 1))):
        raise pending.PendingError(_SELECTION_CONFLICT)
    if not numbers and not keyword:
        raise pending.PendingError("请明确选择当前清单的序号或标题，本次未操作。")
    if not matches:
        raise pending.PendingError("当前清单未找到匹配的待办。请核对标题或重新查询，本次未操作。")
    if not numbers and len(matches) > 1:
        labels = "、".join(f"第 {n} 项" for n, _ in matches[:8])
        raise pending.PendingError(
            f"当前待办清单中有 {len(matches)} 项匹配（{labels}），请明确选择一个序号。本次未建卡。"
        )
    action = message.replace(keyword, "") if keyword else message
    if prepare and not re.search(r"办理|处理|办一下|办了|核对|审批(?!单|表)|准备.{0,4}卡|打开.{0,4}卡", action):
        raise pending.PendingError("请明确要查看详情还是准备办理核对卡，本次未建卡。")
    return list(dict.fromkeys(numbers)) if numbers else [matches[0][0]]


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
    choice = db.execute("SELECT choice FROM conversation_decisions WHERE turn=?", (row["id"],)).fetchone()
    frozen = db.execute("SELECT preference FROM conversation_turn_bindings WHERE turn=?", (row["id"],)).fetchone()
    chosen = json.loads(choice[0]) if choice and choice[0] else None
    preference = json.loads(frozen[0]) if frozen else decisions.preference(db, row["conversation"])
    if not skills.allows_proposals(row["prompt"] or "", chosen, preference):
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
        choice=chosen,
        preference=preference,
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


def _execute_oa_pending_lookup(
    service, subject, token, host, claim, args, still_active, *, notice_kind: str | None = None
):
    keyword, workflow = _filters(claim.message, args, lookup=True)
    if ("item_number" in args or "item_numbers" in args) and not (notice_kind and (keyword or workflow)):
        raise pending.PendingError(_SELECTION_CONFLICT)
    query_filter = dict(keyword=keyword, workflow=workflow, notice=notice_kind) if keyword or workflow else None
    if query_filter:
        pending.check_filter(query_filter)
    query_claim = replace(claim, message="查询我的 OA 待办")
    try:
        result = pending.start(
            service,
            subject,
            host,
            query_claim,
            still_active=still_active,
            choice=None,
            query_filter=query_filter,
            attach=lambda db, tid, k: tasks._attach(db, service, host, query_claim, tid, k),
        )
    except pending.PendingError as exc:
        if exc.reason != "oa_login":
            raise
        from . import conversation_login
        return conversation_login.begin(service, host, query_claim, "oa", read=True, query_filter=query_filter)
    if result.get("reason") == "oa_login":
        return quality.direct(result["reply"], result.get("outcome", "continue"), "oa_login", purpose="task")
    reply = result["reply"]
    if not query_filter and notice_kind == "readonly":
        reply = reply + "\n按本轮只读要求仅查询待办清单，未生成审批卡、未提交。"
    elif not query_filter and notice_kind == "no_list":
        reply = reply + "\n当前会话原无 OA 待办清单，本次已先只读查询，未生成审批卡。请确认序号后再发送「办理第 1 项」。"
    return tasks._reply(
        service,
        query_claim,
        result["taskId"],
        reply,
        outcome="continue",
        reason="proposal_pending_lookup",
    )


def _proposal_list(service, subject, claim):
    """Resolve against the same signed, visible list as a numbered command."""
    from .conversation_oa_selection import Scope

    row = claim.row
    context = row.get("context") or {}
    quoted = context.get("selected") or context.get("options", {}).get("priorPick")
    if not quoted and re.search(r"(?:上一次|上一份|之前|上回|较早|最早|第一份|原来|先前|上次)的?(?:OA)?(?:待办)?(?:清单|列表)", claim.message):
        raise pending.PendingError("请引用之前的清单或在原清单中勾选事项，本次未操作。")
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        authority = pending._authority(service, db, subject)
        if not quoted and not pending.latest_query(db, row):
            return None, [], set()
        src, items, _ = pending._chosen(
            db, claim, authority, fresh=False, list_only=True, service=service, scope=Scope()
        )
        return src, items, pending._visible(src, items)


def _execute_oa_pending_detail(service, subject, host, claim, args, still_active):
    src, items, visible = _proposal_list(service, subject, claim)
    if not src:
        return quality.direct(
            "当前会话还没有 OA 待办清单，请先发送「查询我的 OA 待办」。本次未操作。",
            "clarify",
            "proposal_no_list",
            purpose="task",
        )
    target_num, = _targets(claim.message, args, items, visible, prepare=False)
    detail_claim = replace(claim, message=f"查看清单 {src['code']} 第 {target_num} 项详情")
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
    src, items, visible = _proposal_list(service, subject, claim)
    if not src:
        # Never jump straight to opening a write card without an active list in
        # this conversation: perform a read-only lookup first so the user sees
        # exact authoritative item numbers before choosing to prepare.
        return _execute_oa_pending_lookup(
            service, subject, token, host, claim, args, still_active, notice_kind="no_list"
        )

    selected_nums = _targets(claim.message, args, items, visible, prepare=True)
    ordinal_text = "、".join(str(n) for n in selected_nums)
    prep_claim = replace(claim, message=f"办理清单 {src['code']} 第 {ordinal_text} 项待办")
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
    col_map = {"done": "done", "sent": "sent", "已办": "done", "已发": "sent"}
    if not isinstance(raw_cols, list) or not raw_cols or any(
        not isinstance(c, str) or c.strip().lower() not in col_map for c in raw_cols
    ):
        raise worklog.WorkLogRequestError("请明确使用 OA 已办、已发或两者生成工作日志，本次未操作。")
    parsed = worklog.proposal_request(claim.message, today=today)
    if (
        set(args) - {"date", "collections", "hours", "project"}
        or day != parsed["log_date"]
        or {col_map[c.strip().lower()] for c in raw_cols} != set(parsed["collections"])
        or (profile == "fill" and parsed["profile"] != "fill")
    ):
        raise worklog.WorkLogRequestError("日期、来源或操作与原话不一致，请确认后重试。本次未查询、未建卡。")
    if profile == "fill":
        hours = args.get("hours")
        if (
            (hours is not None and type(hours) not in (int, float))
            or hours != parsed.get("hours")
            or args.get("project") != parsed.get("project")
        ):
            raise worklog.WorkLogRequestError("工时或项目与原话不一致。请明确工时和项目，或留到填写卡中补充。")
    else:
        # Read-only downgrade must discard all proposed write fields.
        parsed = {k: parsed[k] for k in ("log_date", "collections", "refresh") if k in parsed}
        parsed["profile"] = "preview"
    catalog, _ = skills._catalog(service, subject)
    item = next((i for i in catalog["items"] if i["id"] == "oa-work-log"), None)
    if not item or profile not in item.get("profiles", {}):
        return quality.direct(
            "当前账号未分配可用的工作日志助手或模式，本次未操作。",
            "decline",
            "skill_unavailable",
            purpose="task",
        )
    verified = replace(claim, message=worklog.proposal_message(parsed, today=today))
    return tasks._new_log(service, subject, host, token, verified, parsed, item, today, still_active)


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
        return quality.direct("请明确查询用途，未读取日志。", "clarify", "SKILL_LOG_SCOPE", purpose="logs")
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
    requested_source = _clean_text(args.get("source_id"), max_len=64)
    if args.get("source_id") is not None and requested_source not in allowed_sources:
        return quality.direct(
            "指定的数据源当前不可用或未获授权，已停止查询。",
            "reselect", "SKILL_LOG_SOURCE", purpose="logs",
        )
    # Validate the ENTIRE original scope first. A proposal cannot choose among
    # several sources, discard a filter, add comments, or narrow a week to a day.
    original_source = skill_logs._source(catalog, raw_norm, allowed_sources, None)
    if original_source is None:
        return quality.direct("请明确本轮唯一的已授权日志来源，本次未查询。",
                              "clarify", "SKILL_LOG_SOURCE", purpose="logs")
    query_msg = re.sub(r"(?:具体)?工作进展", "工作日志", raw_norm).replace("复盘", "总结")
    try:
        scope = skill_logs.scope_for(catalog, query_msg, allowed_sources, original_source, today)
    except SkillRejected as exc:
        return quality.direct(str(exc), "clarify", exc.code, purpose="logs")
    source_id = scope["source_id"]
    expected = skill_turn._purpose(query_msg) or "log-review"
    if (
        set(args) - {"date", "purpose", "source_id", "owner_id", "project_hint", "project_id"}
        or (requested_source and requested_source != source_id)
        or ("owner_id" in args and str(args["owner_id"]) != scope["owner_id"])
        or any(k in args and str(args[k]) != scope.get("project_id") for k in ("project_id", "project_hint"))
        or expected != sid
        or (purpose == "comments" and "date_basis" not in scope)
        or ("date" in args and (
            _resolve_date(args["date"], today) != scope["start_date"]
            or date.fromisoformat(scope["end_date_exclusive"]) - date.fromisoformat(scope["start_date"]) != timedelta(days=1)
        ))
    ):
        return quality.direct(
            "日志提案与本轮指定的人员编号、来源、日期、项目或用途不一致。请确认查询范围，本次未读取。",
            "clarify", "SKILL_LOG_SCOPE", purpose="logs",
        )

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
        if decision.get("skill"):
            decision["skill"]["via"] = "proposal"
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
