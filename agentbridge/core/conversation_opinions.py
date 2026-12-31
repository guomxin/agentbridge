"""Read presented approval material locally. Owner adoption edits only the original draft."""

import json
import re
import sqlite3
from dataclasses import dataclass

from . import business_draft_confirmation as confirmation
from . import conversation_context as context
from . import conversation_lifecycle as lifecycle
from . import conversation_memory as memory
from . import conversation_opinion_facts as facts
from . import conversation_opinion_text as wording
from . import conversations
from .business_draft_profiles import BusinessDraftProfile, profile_for_source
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
_UNAVAILABLE = (BusinessDraftError, PermissionError, FieldSubmissionIntegrityError,
                FieldSubmissionStateError, CapabilityRejected, ValueError)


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


@dataclass(frozen=True, repr=False)
class _Card:
    stamp: str
    receipt: sqlite3.Row
    task: sqlite3.Row
    profile: BusinessDraftProfile
    source: dict
    interaction: dict
    draft: sqlite3.Row | None


def _card_review(db, service, row, token, tid=None):
    """Recheck the delivered original and exact live revision, including sibling cards."""
    from . import conversation_followups as followups
    from . import conversation_tasks as tasks

    original = tid is None
    if original:
        prior = followups.last_reference(db, row)
        _require(prior and prior["kind"] == "single" and prior["linked_task"])
        tid, ticket = prior["task_id"], prior["ticket"]
    else:
        ticket, = db.execute("""SELECT max(t.ticket) FROM conversation_turns t WHERE t.ticket<?
            AND t.conversation=? AND t.epoch=? AND t.subject=? AND t.id IN (
                SELECT turn FROM conversation_task_turns WHERE task_id=? UNION ALL
                SELECT a.turn FROM conversation_actions a JOIN conversation_item_receipts r
                    ON r.action_id=a.action_id AND r.turn=a.turn AND r.revision=a.revision
                WHERE a.kind='card' AND a.task_id=? AND r.state='presented' AND r.updated<=?)""",
            (row["ticket"], row["conversation"], row["epoch"], row["subject"], tid, tid, row["created"])).fetchone()
    receipt = context.source(db, row, ticket)
    _require(receipt and (receipt["task_id"] == tid or not original and not receipt["task_id"]))
    task = db.execute(tasks._JOIN + """
        WHERE b.task_id=? AND b.subject=? AND b.conversation=? AND b.epoch=?""",
        (tid, row["subject"], row["conversation"], row["epoch"])).fetchone()
    _require(task and task["kind"] in ("single", "batch") and task["status"] == "waiting_user")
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
    draft = _editor(db, source, task)  # Reject a refreshed review on the same submission.
    stamp = digest(row["id"], receipt["id"], tid, task["current_interaction_id"],
                   source["schema_hash"], context._task_version(db, tid))
    return _Card(stamp, receipt, task, profile, source, interaction, draft)


def _legacy_count(row):
    """Only old single-digest receipts were tied to the original phrasing."""
    from .conversation_oa_selection import ordinal
    from .conversation_tool_catalog import unquoted
    question = re.sub(r"\s+", "", unquoted(row["prompt"]))
    count = re.findall(r"(?:最近|刚才|前面|上面|上述|这)(?:的)?([\d两一二三四五六七八九十百]+)"
                       r"[张份个](?:原|审批|办理)?核对卡", question)
    if not count:
        # Never substitute a single card for an ambiguous group.
        _require(not re.search(r"[\d几两二三四五六七八九十百多][张份个](?:原|审批|办理)?核对卡|"
                               r"(?:逐[张单份]|每[张份]|所有|全部|这批|这些)", question))
        return 0
    _require(len(count) == 1)
    return ordinal(count[0].replace("两", "二"))


def _inspect(db, service, row, token, size):
    if str(size).startswith("tasks/"):
        ids = size.split("/")[1:]
    elif not int(size):
        prior = context.source(db, row, context.previous_ticket(row))
        ids = [] if not prior else [r[0] for r in db.execute("""SELECT task_id FROM conversation_actions
            WHERE turn=? AND kind='card'""", (prior["id"],))]
        _require(len(ids) <= 1)
        card = _card_review(db, service, row, token, ids[0] if ids else None)
        return card.stamp, [card]
    else:
        ctx = row["context"]
        _require(not ctx["selected"] and ctx["selection"] in (None, "switch"))
        # Freeze the latest N before checking receipt, state and revision.
        # Never substitute an older card for an unpresented or expired one.
        matches = db.execute("""SELECT b.task_id, max(t.ticket) AS ticket FROM conversation_turns t
            LEFT JOIN conversation_task_turns l ON l.turn=t.id
            LEFT JOIN conversation_actions a ON a.turn=t.id AND a.kind='card'
            LEFT JOIN conversation_tool_calls c ON c.turn=a.turn AND c.call_id=a.call_id
            JOIN conversation_business_tasks b ON b.task_id=coalesce(a.task_id,l.task_id) AND b.subject=t.subject
              AND b.conversation=t.conversation AND b.epoch=t.epoch
            WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.ticket<? AND b.kind IN ('single','batch')
            GROUP BY b.task_id ORDER BY ticket DESC,c.step DESC,c.ordinal DESC,a.item DESC LIMIT ?""",
            (row["subject"], row["conversation"], row["epoch"], row["ticket"], int(size))).fetchall()
        _require(len(matches) == int(size) and all(ticket in ctx["seen"] for _, ticket in matches))
        ids = [tid for tid, _ in reversed(matches)]
    reviews = [_card_review(db, service, row, token, tid) for tid in ids]
    return digest(*(v.stamp for v in reviews)), reviews


def inspect(db, service, row, token, size, handles=()):
    from . import conversation_tool_catalog as catalog
    try:
        if handles:
            _require(all(catalog.digest(context._task_version(db, tid)) == version for tid, version, _ in handles))
            size = "tasks/" + "/".join(tid for tid, _, _ in handles)
        stamp, reviews = _inspect(db, service, row, token, size)
        result = [facts.projection(card.profile, card.source["form_schema"]["review"]) for card in reviews]
    except _UNAVAILABLE:
        # A missing card is a local gap. Do not disclose why it was inaccessible.
        raise ValueError from None
    db.execute("""UPDATE conversation_turn_contexts SET
               options=json_set(options,?,?),
               usage=json_set(COALESCE(usage,'{}'),'$.approvalRead',json('true'))
               WHERE turn=?""", (f'$.approvalObservation."{size}"', stamp, row["id"]))
    return result


def _observations(db, service, row, token, expected):
    event = db.execute("SELECT * FROM conversation_turn_contexts WHERE turn=?", (row["id"],)).fetchone()
    options = context.checked_options(row, event["options"])
    _require(expected and enabled("derived-read") and json.loads(event["usage"] or "{}").get("approvalRead"))
    seen = dict(json.loads(event["sources"]))
    for ticket, version in options.get("approvalRevisions", {}).items():
        _require(int(ticket) in seen)
        seen[int(ticket)] = version
    scope = dict(seen=seen, selected=event["selected"], selection=event["selection"], options=options)
    observed = {}
    for size, stamp in expected.items():
        current, cards = _inspect(db, service, dict(row, context=scope), token, size)
        _require(current == stamp)
        observed[size] = cards
    return scope, observed


def valid_observation(db, service, row, expected):
    try:
        token = conversations.endpoints(db, row["subject"])[row["endpoint"]]["credential"]
        if isinstance(expected, str):
            expected = {str(_legacy_count(row)): expected}
        _observations(db, service, row, token, expected)
        return True
    except Exception:
        return False


def _owner_wording(value, prompts):
    """Do not assemble short opinions from unrelated characters in the conversation."""
    import unicodedata

    def normalized(text):
        return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text)).casefold()

    words = normalized(value)
    phrases = [normalized(text) for text in prompts]
    if not words or any(words in p for p in phrases):
        return True
    # Dictation can be split into individual words or even letters.
    if any(re.search(r"原样|原文填|照抄|逐字|我的原话|我的意见是|按我说的|接着写|开头写|分两次说|"
                     r"第[一二三四五六七八九十\d]+个?[句段字]|上半句|下半句", p) for p in phrases):
        return True
    # Preserve a sequence of supplied clauses even across turns. A clause must
    # occur within one prompt, never span the boundary between two prompts.
    clauses = [normalized(v) for v in re.split(r"[，,。！？；;!?\n]", value)]
    remaining = "\n".join(phrases)
    for clause in filter(None, clauses):
        _, found, remaining = remaining.partition(clause)
        if not found:
            break
    else:
        return True
    # Punctuation may have been omitted by the assistant. Protect wording made
    # up of complete multi-character fragments, even if joined without a comma.
    if len(words) < 4:
        return False
    pairs = {p[i:i + 2] for p in phrases for i in range(len(p) - 1)}
    covered = [words[i:i + 2] in pairs for i in range(len(words) - 1)]
    return covered[0] and covered[-1] and all(a or b for a, b in zip(covered, covered[1:]))


def _origin(db, turn, task_id, value, kind):
    """Bind the exact central edit and its user inputs, without retaining another text copy."""
    from .conversation_decisions import digest as text_hash

    supplied = db.execute("""SELECT t.id,t.prompt,t.input_hash,c.sources FROM conversation_turns o
        JOIN conversation_turn_contexts c ON c.turn=o.id
        JOIN conversation_turns t ON t.subject=o.subject AND t.conversation=o.conversation
          AND t.epoch=o.epoch AND t.ticket<=o.ticket
        WHERE o.id=? AND (t.id=o.id OR t.ticket IN
            (SELECT json_extract(value,'$[0]') FROM json_each(c.sources))) ORDER BY t.ticket""", (turn,)).fetchall()
    if (not supplied or len(supplied) != 1 + len(json.loads(supplied[-1]["sources"]))
            or any(not p or text_hash(p.strip()) != stamp for _, p, stamp, _ in supplied)):
        return None
    if _owner_wording(value, [r["prompt"] for r in supplied]):
        kind = "protected"
    evidence = [(r["id"], r["input_hash"]) for r in supplied]
    return dict(kind=kind, stamp=digest(turn, task_id, value, kind, supplied[-1]["sources"], evidence))


def record_origin(db, turn, task_id, value, kind):
    origin = _origin(db, turn, task_id, value, kind)
    db.execute("""UPDATE conversation_turn_contexts SET options=json_set(
        options,'$.opinionOrigins."' || ? || '"',json(?)) WHERE turn=?""",
        (task_id, json.dumps(origin), turn))


def _require_suggestion(db, turn, task_id, value, kind):
    saved = db.execute("""SELECT json_extract(options,'$.opinionOrigins."' || ? || '"')
        FROM conversation_turn_contexts WHERE turn=?""", (task_id, turn)).fetchone()
    _require(saved and saved[0])
    origin = _origin(db, turn, task_id, value, kind)
    _require(origin and origin["kind"] == kind and json.loads(saved[0]) == origin)


def _adoptable_value(db, row, card):
    """Opening an editor must not change whether the same suggestion can be replaced."""
    from . import actionable_results as actions, conversation_pending as pending

    draft, task, source = card.draft, card.task, card.source
    initial = BusinessDraftService.initial_values(source)
    if draft:
        _require(draft["state"] == "editing" and not draft["preview_id"])
        current = json.loads(draft["values_json"])
        if draft["revision"] != 1 or draft["version"] != 1:
            # A manual save (including saving identical text) changes the revision.
            prior = db.execute("""SELECT t.id,coalesce(j.value,json_extract(c.options,'$.adoptedOpinion'))
                FROM conversation_turn_contexts c JOIN conversation_turns t ON t.id=c.turn
                LEFT JOIN json_each(c.options,'$.adoptedOpinions') j ON j.key=?
                WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.ticket<?
                  AND (j.key IS NOT NULL OR json_extract(c.options,'$.adoptedOpinionTask')=?)
                  AND EXISTS (SELECT 1 FROM conversation_actions a WHERE a.turn=t.id
                              AND a.kind='confirm' AND a.state='completed')
                ORDER BY t.ticket DESC LIMIT 1""",
                (task["task_id"], row["subject"], row["conversation"], row["epoch"], row["ticket"],
                 task["task_id"])).fetchone()
            if prior and prior[1] == _receipt(prior[0], task, source, draft)["opinion"]:
                _require_suggestion(db, prior[0], task["task_id"], current["opinion"], "adopted")
            else:
                _require(_generated(db, row, task, source, draft))
            return current["opinion"]
        _require(current == initial)
    value = initial["opinion"]
    if value:
        # Only native, frozen, single-item assistant prefills may be replaced.
        origin = pending.task_source(db, row["subject"], task["task_id"])
        turn = db.execute("""
            SELECT t.id FROM conversation_actions a JOIN conversation_turns t ON t.id=a.turn
            JOIN conversation_tool_calls c ON c.turn=t.id AND c.call_id=a.call_id
            WHERE a.task_id=? AND a.kind='card' AND t.subject=? AND t.conversation=? AND t.epoch=?
              AND t.state='answered' AND c.state='done' AND c.name=?""",
            (task["task_id"], row["subject"], row["conversation"], row["epoch"],
             card.profile.prepare.replace(".", "_"))).fetchone()
        _require(task["kind"] == "single" and origin and turn)
        _require_suggestion(db, turn[0], task["task_id"], value, "prefill")
        _, command = actions._load_command(db, row["subject"], task["task_id"], origin["command"])
        _require(command["arguments"].get("opinion") == value)
    return value


def _candidate(db, service, row, token, task_id, opinion):
    options = context.options_for(db, row)
    limits = options.get("turnLimits", {})
    _require(not limits.get("noHistory") and not limits.get("previewOnly"))
    scope, observed = _observations(db, service, row, token, options.get("approvalObservation"))
    card = next((c for cards in observed.values() for c in cards if c.task["task_id"] == task_id), None)
    _require(card and card.profile.action_kind == "approval"
             and (row["channel"] != "web" or card.receipt["ticket"] in options.get("webRendered", ())))
    previous = _adoptable_value(db, row, card)
    _require(isinstance(opinion, str) and opinion.strip() and
             BusinessDraftService._schema_values(card.source, {"opinion": opinion}) == {"opinion": opinion})
    summary = f"第 {card.receipt['ticket']} 轮 · {card.task['code']} · {card.task['title']}"
    if previous:
        summary += f" · 确认后替换原卡建议「{previous}」，仅更新草稿"
    before = _revision(card.draft) if card.draft and card.draft["revision"] > 1 else None
    proof = dict(summary=summary, stamp=digest(card.stamp, before, previous, opinion))
    return proof, card, scope, observed


def proposal(db, service, row, token, task_id, opinion):
    """Freeze only a proposal. No OA fetch, editor creation or authority to submit."""
    try:
        return _candidate(db, service, row, token, task_id, opinion)[0]
    except _UNAVAILABLE:
        raise ValueError from None


def _initial_editor(db, app, source, interaction, task_id, *, initial=None):
    draft = app._ensure_draft(db, source, interaction, task_id)
    _require(json.loads(draft["values_json"]) == (initial if initial is not None else {"opinion": ""}))
    confirmation.ensure_initial(db, source, draft, app.store.clock())
    return draft


def adopt(db, service, row, token, task_id, opinion, proposal):
    """Called inside the signed owner's decision transaction. Never saves reusable content."""
    expected, card, scope, observed = _candidate(db, service, row, token, task_id, opinion)
    _require(proposal == expected)
    app = BusinessDraftService(service)
    draft = card.draft or _initial_editor(db, app, card.source, card.interaction, task_id,
                                          initial=app.initial_values(card.source))
    updated = app._replace_values(db, draft, {"opinion": opinion})
    record_origin(db, row["id"], task_id, opinion, "adopted")
    db.execute("""UPDATE conversation_turn_contexts SET options=json_set(
        options,'$.adoptedOpinions."' || ? || '"',?) WHERE turn=?""",
        (task_id, _receipt(row["id"], card.task, card.source, updated)["opinion"], row["id"]))

    # Keep intake immutable. Only this opinion's observations follow this exact edit.
    versions = scope["options"].get("approvalRevisions", {})
    stamps = scope["options"]["approvalObservation"]
    for size, cards in observed.items():
        match = next((c for c in cards if c.task["task_id"] == task_id), None)
        if not match:
            continue
        ticket = match.receipt["ticket"]
        if match.receipt["task_id"]:
            versions[str(ticket)] = scope["seen"][ticket] = context._version(db, match.receipt, task_id)
        stamps[size] = _inspect(db, service, dict(row, context=scope), token, size)[0]
    db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,
        '$.approvalRevisions',json(?),'$.approvalObservation',json(?)) WHERE turn=?""",
        (json.dumps(versions), json.dumps(stamps), row["id"]))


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
        draft = _initial_editor(db, app, source, interaction, tid)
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
