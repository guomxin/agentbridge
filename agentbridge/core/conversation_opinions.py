"""Read-only comparison of presented approvals and single-card suggestions.

Only the short-lived trusted editor receives the suggestion. A direct turn stores
a digest of the revision it edited, never the review, opinion or a card URL.
"""

import json
import re
from dataclasses import dataclass

from . import business_draft_confirmation as confirmation
from . import conversation_lifecycle as lifecycle
from . import conversation_memory as memory
from . import conversation_opinion_facts as facts
from . import conversation_opinion_text as wording
from . import conversations
from .business_draft_profiles import profile_for_source
from .business_drafts import BusinessDraftError, BusinessDraftService
from .capability_runtime import CapabilityRejected
from .conversation_controls import enabled
from .conversation_followups import OPINION_SAVED
from .conversation_resume import _original, _validate
from .conversation_tasks import _reply, _require
from .conversations import digest
from .field_submissions import FieldSubmissionIntegrityError, FieldSubmissionStateError

_UNVERIFIED = "无法核实原审批材料或核对卡状态，未修改意见。请在原任务核对。"
_PROTECTED = "卡上已有个人修改或草稿版本已变化，未覆盖原意见。请在原核对卡调整。"
_STYLES = facts.STYLES


@dataclass(frozen=True, repr=False)
class _Edit:
    task: dict
    submission: str
    schema_hash: str
    original: str
    scopes: frozenset
    before: str | None
    opinion: str
    options: dict
    sources: list
    preferences: dict


def _revision(draft):
    if not draft:
        return None
    return digest(
        *(
            draft[k]
            for k in (
                "draft_id",
                "source_submission_id",
                "source_interaction_id",
                "user_subject",
                "task_id",
                "revision",
                "version",
                "state",
                "values_json",
                "preview_id",
            )
        )
    )


def _receipt(turn, task, source, draft):
    return {
        "opinion": digest(
            turn,
            task["conversation"],
            task["epoch"],
            task["task_id"],
            source["schema_hash"],
            _revision(draft),
        )
    }


def _generated(db, row, task, source, draft):
    """A manual save, even to identical text, invalidates the previous receipt."""
    prior = db.execute(
        """SELECT t.id,t.prompt,t.input_hash,t.answer,d.reply_hash,d.proof
        FROM conversation_task_turns l JOIN conversation_turns t ON t.id=l.turn
        JOIN conversation_decisions d ON d.turn=t.id
        WHERE l.task_id=? AND t.subject=? AND t.conversation=? AND t.epoch=?
          AND t.ticket<? AND t.state='answered' AND d.proof IS NOT NULL
          AND d.reply_hash IS NOT NULL ORDER BY t.ticket DESC LIMIT 1""",
        (task["task_id"], row["subject"], row["conversation"], row["epoch"], row["ticket"]),
    ).fetchone()
    if not prior:
        return False
    from .conversation_decisions import digest as text_hash

    return (
        prior["answer"].startswith(OPINION_SAVED)
        and text_hash(prior["answer"]) == prior["reply_hash"]
        and text_hash(prior["prompt"].strip()) == prior["input_hash"]
        and json.loads(prior["proof"]) == _receipt(prior["id"], task, source, draft)
    )


def _editor(db, source, task):
    draft = db.execute(
        "SELECT * FROM business_drafts WHERE source_submission_id=?", (source["submission_id"],)
    ).fetchone()
    if draft:
        _require(
            draft["task_id"] == task["task_id"]
            and draft["source_interaction_id"] == task["current_interaction_id"]
            and draft["user_subject"] == task["subject"]
        )
        review = confirmation.latest(db, draft)
        _require(review and review["fingerprint"] == source["form_schema"]["_agentbridge_review_fingerprint"])
    return draft


def context_request(row, question):
    """Reading referenced approval material grants no right to edit a card."""
    from .conversation_tool_catalog import unquoted
    question = unquoted(question)
    route = row.get("tool_route") or {}
    return bool(route.get("autonomy") and route.get("oa")
                and re.search(r"核对卡|(?:审批|办理|申请)材料", question)
                and re.search(r"材料|原单|明细|金额|疑点|意见", question)
                and not re.search(r"翻译|是什么意思|(?:不(?:要|必|用|需|允许)?|禁止|别|勿)"
                                  r"(?:再|去|向模型)?(?:读取|读|看|查|发|使用|参考|分析|核对|提供)", question))


def _card_review(db, service, row, token):
    """Recheck the original, delivered single-task receipt and its exact live revision."""
    from . import conversation_context as context, conversation_followups as followups
    from . import conversation_tasks as tasks

    prior = followups.last_reference(db, row)
    _require(prior and prior["kind"] == "single" and prior["linked_task"])
    receipt = context.source(db, row, prior["ticket"])
    _require(receipt and receipt["task_id"] == prior["task_id"])
    task = db.execute(tasks._JOIN + """
        WHERE b.task_id=? AND b.subject=? AND b.conversation=? AND b.epoch=?""",
        (prior["task_id"], row["subject"], row["conversation"], row["epoch"])).fetchone()
    _require(task and task["kind"] == "single" and task["status"] == "waiting_user")
    _validate(db, service, None, task)
    card = lifecycle._card(db, task)
    _require(card and not card[1])
    app = BusinessDraftService(service)
    source, interaction, tid, _ = app._source(db, card[0]["submission_id"], None, _internal=True)
    _require(tid == task["task_id"] and interaction["interaction_id"] == task["current_interaction_id"]
             and source["state"] == "pending" and source["user_subject"] == row["subject"]
             and confirmation.eligible(source))
    profile, scopes, plan = lifecycle._authority(service, task, source)
    _require(not plan and enabled("opinion", kind=profile.review_kind))
    lifecycle._verify(db, service, task, source, profile, token, scopes, None)
    app._authority(db, source, interaction, tid)
    _editor(db, source, task)  # Reject a refreshed review on the same submission.
    stamp = digest(row["id"], receipt["id"], tid, task["current_interaction_id"],
                   source["schema_hash"], context._task_version(db, tid))
    return stamp, profile, source["form_schema"]["review"]


def _inspect(db, service, row, token):
    """Reconstruct the exact requested set in user-visible order at each check."""
    from .conversation_oa_selection import ordinal
    from .conversation_tool_catalog import unquoted
    question = re.sub(r"\s+", "", unquoted(row["prompt"]))
    count = re.findall(r"(?:最近|刚才|前面|上面|上述|这)(?:的)?([\d两一二三四五六七八九十百]+)"
                       r"[张份个](?:原|审批|办理)?核对卡", question)
    if not count:
        # Never substitute a single card for an ambiguous group.
        _require(not re.search(r"[\d几两二三四五六七八九十百多][张份个](?:原|审批|办理)?核对卡|"
                               r"(?:逐[张单份]|每[张份]|所有|全部|这批|这些)", question))
        value = _card_review(db, service, row, token)
        return value[0], [value]
    ctx = row["context"]
    _require(len(count) == 1 and not ctx["selected"] and ctx["selection"] in (None, "switch"))
    size = ordinal(count[0].replace("两", "二"))
    _require(1 <= size <= len(ctx["seen"]))
    # Select before checking delivery, state and revision. A stale source
    # invalidates this comparison instead of silently shifting the window.
    tickets = db.execute("""SELECT max(t.ticket) AS ticket FROM conversation_turns t
        JOIN conversation_task_turns l ON l.turn=t.id
        JOIN conversation_business_tasks b ON b.task_id=l.task_id AND b.subject=t.subject
          AND b.conversation=t.conversation AND b.epoch=t.epoch
        WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.ticket<? AND b.kind='single'
        GROUP BY b.task_id ORDER BY max(t.ticket) DESC LIMIT ?""",
        (row["subject"], row["conversation"], row["epoch"], row["ticket"], size)).fetchall()
    _require(len(tickets) == size and all(t[0] in ctx["seen"] for t in tickets))
    reviews = [_card_review(db, service, dict(row, context=dict(ctx, selected=t[0])), token)
               for t in reversed(tickets)]
    return digest(*(v[0] for v in reviews)), reviews


def inspect(db, service, row, token):
    try:
        stamp, reviews = _inspect(db, service, row, token)
        result = [facts.projection(profile, review) for _, profile, review in reviews]
    except (BusinessDraftError, PermissionError, FieldSubmissionIntegrityError,
            FieldSubmissionStateError, CapabilityRejected, ValueError):
        # A missing card is a local gap. Do not disclose why it was inaccessible.
        raise ValueError from None
    db.execute("""UPDATE conversation_turn_contexts SET
               options=json_set(options,'$.approvalObservation',?),
               usage=json_set(COALESCE(usage,'{}'),'$.approvalRead',json('true'))
               WHERE turn=?""", (stamp, row["id"]))
    return result


def valid_observation(db, service, row, expected):
    try:
        ctx = db.execute("SELECT * FROM conversation_turn_contexts WHERE turn=?", (row["id"],)).fetchone()
        scope = dict(seen=dict(json.loads(ctx["sources"])), selected=ctx["selected"], selection=ctx["selection"])
        token = conversations.endpoints(db, row["subject"])[row["endpoint"]]["credential"]
        stamp, _ = _inspect(db, service, dict(row, context=scope), token)
        return bool(expected and expected == stamp and enabled("derived-read"))
    except Exception:
        return False


def _can_edit(db, row, task, source, action, draft):
    initial = not draft or (
        draft["revision"] == draft["version"] == 1 and json.loads(draft["values_json"]) == {"opinion": ""}
    )
    if draft and (draft["state"] != "editing" or draft["preview_id"]):
        return _PROTECTED
    if initial:
        if action == "改写":
            return "请先为这项办理拟写审批意见，原核对卡未修改。"
    elif not _generated(db, row, task, source, draft):
        return _PROTECTED
    return None


def _options(db, row, style, request, kind):
    items = (
        memory.select(db, row, memory.OPINION, memory.scope(row)) if enabled("opinion-preferences") else {}
    )
    if kind not in facts.TIMED:
        items.pop("checklist", None)
    used = {}

    def choose(key, current, default):
        if current:
            return current
        if key in items:
            used[items[key]["id"]] = items[key]["revision"]
            return items[key]["value"]
        return default

    options = {
        "style": choose("opinion", style if not request or request.explicit_style else None, "standard"),
        "layout": choose("layout", request and request.layout, "paragraph"),
        "reminder": choose("checklist", request and request.reminder, "normal"),
        "keepTime": bool(request and request.keep_time),
    }
    if request and request.personal and not items:
        raise facts.Conflict("当前没有可使用的审批偏好，请先设置或指定文风")
    return {**options, "usesPreferences": bool(used)}, used


def prepare(service, token, claim, task, action, style, still_active, *, request=None):
    """Check the exact pending task and read through the controlled OA session."""
    tid = task["task_id"]

    def reply(message, outcome="decline", reason="opinion_unsupported"):
        return _reply(service, claim, tid, message, outcome=outcome, reason=reason)

    if task["kind"] != "single":
        return reply("请打开单项审批的原核对卡。批量办理和其他事项不能在聊天中拟写意见。")
    try:
        with service.tasks._connect() as db:
            db.execute("BEGIN")
            card = lifecycle._card(db, task)
        if not card or card[1]:
            return reply("原任务没有有效的待填写核对卡，未修改意见。", "reselect", "card_inactive")
        source = service.field_submissions.get(card[0]["submission_id"])
        _require(source["state"] == "pending" and still_active())
        profile, scopes, plan = lifecycle._authority(service, task, source)
        if plan or profile.action_kind != "approval" or not confirmation.eligible(source):
            return reply("当前事项不支持审批意见草稿，请打开原任务核对。")
        if action != "材料" and not enabled("opinion", kind=profile.review_kind):
            return reply("此类事项的意见拟写已暂停，请在原核对卡手工填写。", reason="opinion_paused")
        _original(service, claim, task, token, scopes)
        with service.tasks._connect() as db:
            db.execute("BEGIN")
            original = lifecycle._verify(db, service, task, source, profile, token, scopes, None)
            draft = _editor(db, source, task)
            if action != "材料":
                from .conversation_context import selected_task

                selected_task(db, claim.row, task, action, record=False)
                options, preferences = _options(db, claim.row, style, request, profile.review_kind)
                reason = _can_edit(db, claim.row, task, source, action, draft)
                if reason:
                    return reply(reason, "reselect", "opinion_protected")
        fresh = lifecycle._oa_fields(service, source, profile, still_active)
        _require(still_active())
        if action == "材料":
            return reply(wording.summary(profile, fresh["review"]), "continue", "opinion_material")
        _require(action in ("拟写", "改写") and options["style"] in _STYLES)
        style = options["style"]
        basis = facts.evidence(profile, fresh["review"], options)
        value = wording.compose(
            profile,
            fresh["review"],
            style,
            layout=options["layout"],
            reminder=options["reminder"],
            keep_time=options["keepTime"],
        )
        _require(
            value and BusinessDraftService._schema_values(source, {"opinion": value}) == {"opinion": value}
        )
        result = reply(
            f"{OPINION_SAVED}（{_STYLES[style]}版），尚未提交。"
            "可说“改得简短一点”或“正式一点”。请重新打开原卡核对。",
            "continue", "opinion_saved",
        )
        result["opinion"] = _Edit(
            dict(task),
            source["submission_id"],
            source["schema_hash"],
            original,
            frozenset(scopes),
            _revision(draft),
            value,
            options,
            facts.references(basis),
            preferences,
        )
        return result
    except facts.Conflict as conflict:
        return reply(f"{conflict}，未修改意见。请在原任务核对。", reason="opinion_evidence")
    except (
        BusinessDraftError,
        CapabilityRejected,
        FieldSubmissionIntegrityError,
        FieldSubmissionStateError,
        PermissionError,
        ValueError,
        KeyError,
        TypeError,
    ):
        return reply(_UNVERIFIED, reason="opinion_unverified")


def apply(db, service, claim, edit):
    """Apply in the live turn's transaction, with no public editor or submit capability."""
    task = edit.task
    row = claim.row
    from .conversation_task_focus import check_revision
    from .conversation_followups import Clarify

    try:
        check_revision(db, row)
    except Clarify:
        return None
    _validate(db, service, claim, task)
    current = lifecycle._card(db, task)
    if not current or current[1] or current[0]["submission_id"] != edit.submission:
        return None
    if edit.preferences:
        active = memory.intake(db, row)
        if any(active.get(key) != revision for key, revision in edit.preferences.items()):
            return None
    app = BusinessDraftService(service)
    source, interaction, tid, _ = app._source(db, edit.submission, None, _internal=True)
    _require(
        source["state"] == "pending"
        and source["schema_hash"] == edit.schema_hash
        and source["user_subject"] == task["subject"] == row["subject"]
        and tid == task["task_id"]
        and interaction["interaction_id"] == task["current_interaction_id"]
        and task["conversation"] == row["conversation"]
        and task["epoch"] == row["epoch"]
        and db.execute(
            "SELECT 1 FROM conversation_task_turns WHERE turn=? AND task_id=?", (row["id"], tid)
        ).fetchone()
    )
    profile = profile_for_source(source)
    if (
        not enabled("opinion", kind=profile.review_kind)
        or edit.preferences
        and not enabled("opinion-preferences")
    ):
        return None
    token = conversations.endpoints(db, row["subject"])[row["endpoint"]]["credential"]
    _require(lifecycle._verify(db, service, task, source, profile, token, edit.scopes, None) == edit.original)
    app._authority(db, source, interaction, tid)
    draft = _editor(db, source, task)
    if _revision(draft) != edit.before:
        return None
    if draft is None:
        draft = app._ensure_draft(db, source, interaction, tid)
        _require(json.loads(draft["values_json"]) == {"opinion": ""})
        confirmation.ensure_initial(db, source, draft, app.store.clock())
    # The suggested value belongs only to this card. Cross-card retention is
    # reserved for the owner's authenticated, manual save on the trusted page.
    review = confirmation.latest(db, draft)
    if not review or review["fingerprint"] != source["form_schema"]["_agentbridge_review_fingerprint"]:
        return None
    if (
        facts.references(facts.evidence(profile, json.loads(review["review_json"]), edit.options))
        != edit.sources
    ):
        return None
    before = draft["revision"]
    if json.loads(draft["values_json"]) != {"opinion": edit.opinion}:
        draft = app._replace_values(db, draft, {"opinion": edit.opinion})
    facts.save(db, row["id"], before, draft, _revision(draft), review, edit.options, edit.sources)
    return _receipt(row["id"], task, source, draft)
