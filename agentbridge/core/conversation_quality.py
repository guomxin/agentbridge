"""Bounded per-turn diagnostics and replayable, content-free measurements.

The client cannot supply ground truth. Only an isolated verifier can join a
synthetic case to its oracle. In production an absent oracle remains unknown.
"""

import json
import time
from collections import Counter, defaultdict

POLICY = 4
OUTCOMES = frozenset(("continue", "clarify", "reselect", "decline", "lookup", "ordinary"))


def direct(reply, outcome, reason, **fields):
    """Keep the routing decision separate from its human-readable presentation."""
    return dict(reply=reply, outcome=outcome, reason=reason, **fields)


class SelectionError(ValueError):
    """Safe user instruction with a stable decision code and optional private menu."""

    menu = None

    def __init__(self, message, *, outcome="clarify", reason="task_selection", menu=None):
        super().__init__(message)
        if menu:
            self.menu = menu
        self.outcome = outcome
        self.reason = reason

    def decision(self, purpose):
        return direct(str(self), self.outcome, self.reason, purpose=purpose)


# Compatibility for callers of the former diagnostics helper.
from .conversation_intent import incompatible, SEPARATE  # noqa: F401


def record(db, claim, decision, payload, proof, reference):
    row = claim.row
    ctx = row.get("context") or {}
    tid = row["id"]

    def single(sql):
        result = db.execute(sql, (tid,)).fetchone()
        return result[0] if result else None

    ref = single("SELECT kind FROM conversation_references WHERE turn=?")
    task = single("SELECT task_id FROM conversation_task_turns WHERE turn=?")
    media = single("SELECT purpose FROM conversation_media_uses WHERE turn=? LIMIT 1")
    usage = json.loads(single("SELECT usage FROM conversation_turn_contexts WHERE turn=?") or "{}")
    materials = []
    if task:
        materials.append("task")
    if media:
        materials.append("media")
    if ref:
        materials.append("reference")
    if usage.get("historyPairs"):
        materials.append("history")
    if usage.get("summarySources"):
        materials.append("facts")
    if usage.get("memoryFields"):
        materials.append("memory")
    if decision.get("skill"):
        materials.append("skill")
    scope = proof and proof.get("capability")
    if scope:
        materials.append("comments" if scope == "database.comments.analyze" else "logs")
    if task:
        intent = "task"
    elif media or "media" in payload:
        intent = "attachment"
    elif scope:
        intent = materials[-1]
    elif ref:
        intent = ref
    elif single("SELECT 1 FROM conversation_documents WHERE turn=?"):
        intent = "document"
    elif decision.get("skill"):
        intent = "skill"
    elif "directReply" in payload:
        intent = decision.get("purpose", "control")
    else:
        intent = "ordinary"
    # A bound task can also be the one whose edit was refused. A fixed reply
    # can equally be a valid list, a clarification, or a request to reselect.
    # Record the decision of the responsible handler, never classify the text.
    if "directReply" in payload:
        # A missing diagnostic must not interrupt a business receipt or
        # manufacture a successful outcome for an unclassified reply.
        outcome = decision.get("outcome", "unknown")
        reason = decision.get("reason", "unclassified")
    elif intent == "ordinary":
        outcome, reason = "ordinary", "ordinary_question"
    else:
        outcome, reason = "continue", "context_verified"
    opts = ctx.get("options", {})
    routing = getattr(claim, "intent", None)
    if routing and routing.limited and any(k in materials for k in (
        "logs", "comments", "history", "reference", "facts", "memory", "media", "task"
    )):
        raise ValueError("Material exceeds the current-turn scope")
    event = dict(
        strategy=POLICY,
        authority="central_direct" if "directReply" in payload else "no_tools",
        isVersion=bool(single("SELECT 1 FROM conversation_documents WHERE turn=?")),
        actions=list(routing.actions) if routing else [],
        onlyCurrent=bool(routing and routing.limited),
        noEdit=bool(routing and routing.forbid_edit),
        intent=intent,
        materials=materials,
        outcome=outcome,
        reason=reason,
        project="bound" if opts.get("project") else "unbound",
        origin=ctx.get("selection"),
        seen=len(ctx.get("seen", {})),
        required=bool(task or media or reference or scope),
        skipMemory=bool(opts.get("skipMemory")),
        noHistory=not bool(usage.get("historyPairs")),
        inputBytes=usage.get("inputBytes", payload.get("inputBytes")),
        protocol=row.get("context_protocol", 0),
    )
    # A failed or empty read can end with no retained skill proof. Count its
    # round without keeping any binding identifier or making it quotable.
    if decision.get("readBinding"):
        summary = db.execute(
            """SELECT json_extract(payload_json,'$.read_summary')
               FROM skill_load_events WHERE user_subject=? AND dedupe_key=?""",
            (row["subject"], decision["readBinding"]),
        ).fetchone()
        if summary and summary[0]:
            read = json.loads(summary[0])
            event["read"] = {k: read.get(k) for k in ("calls", "coverage")}
    db.execute(
        """UPDATE conversation_turn_contexts SET options=json_set(options,'$.decision',json(?))
              WHERE turn=?""",
        (json.dumps(event), tid),
    )


def tool_decision(db, turn, view, calls=(), *, blocked=0, parallel=False, answer=None, trusted=False):
    """Record the effective menu at decision time, never model IDs, argument values or output."""
    names = {t["name"] for t in view["tools"]}
    authority = "forced_tool" if trusted and len(names) == 1 else "model_choice" if names else "no_tools"
    event = dict(step=view["step"], authority=authority, offered=len(names), proposed=len(calls),
                 chosen=[c["key"] if c["key"] in names else "unavailable" for c in calls[:16]],
                 blocked=blocked, parallel=parallel, answer=answer)
    db.execute("""UPDATE conversation_turn_contexts SET options=json_insert(
        json_set(options,'$.decision.authority',?),'$.toolChoices',json_array(),
        '$.toolChoices[#]',json(?)) WHERE turn=? AND coalesce(json_array_length(options,'$.toolChoices'),0)<64""",
        (authority, json.dumps(event), turn))


def events(db, subject, *, after=0, limit=1000, as_of=None):
    """One event per ticket, irrespective of retries. No user text, IDs, or receipts."""
    from .conversation_presentation import origin_status
    cutoff = time.time() if as_of is None else as_of
    for r in db.execute(
        """SELECT t.*,c.completed,
              json_extract(c.options,'$.startedAt') AS started,
              json_extract(c.options,'$.attemptsAt') AS attempts_at,
              c.completed-t.created AS elapsed,json_extract(c.options,'$.decision') AS decision,c.usage,
              (EXISTS(SELECT 1 FROM conversation_presentations p WHERE p.turn=t.id AND p.presented<=?)
               OR EXISTS(SELECT 1 FROM conversation_renderings w WHERE w.turn=t.id AND w.presented<=?)) AS presented,
              json_extract(e.payload_json,'$.read_summary') AS summary
           FROM conversation_turns t LEFT JOIN conversation_turn_contexts c ON c.turn=t.id
           LEFT JOIN conversation_decisions d ON d.turn=t.id
           LEFT JOIN skill_load_events e ON e.user_subject=t.subject
              AND e.dedupe_key=json_extract(d.proof,'$.binding_id')
           WHERE t.subject=? AND t.ticket>? AND t.created<=? ORDER BY t.ticket LIMIT ?""",
        (cutoff, cutoff, subject, after, cutoff, min(10000, max(1, limit))),
    ):
        # Until a terminal event, only count attempts observed by the cutoff.
        # The eventual decision, input usage and completion are still unknown.
        if as_of is not None and (r["completed"] is None or r["completed"] > cutoff):
            started = r["started"] is not None and r["started"] <= cutoff
            attempts = sum(at <= cutoff for at in json.loads(r["attempts_at"] or "[]"))
            r = dict(r, state="running" if started else "queued", attempt=attempts,
                     decision=None, usage=None, summary=None,
                     completed=None, elapsed=None, presented=False)
        if r["state"] in ("queued", "running") and r["deadline"] <= cutoff:
            r = dict(r, state="expired")
        data = json.loads(r["decision"] or "{}")
        usage = json.loads(r["usage"] or "{}")
        read = data.get("read") or json.loads(r["summary"] or "{}")
        delivery = origin_status(db, r, as_of=cutoff)
        if r["state"] != "answered" or (r["completed"] and r["completed"] > cutoff):
            delivery = "waiting" if r["state"] in ("queued", "running", "answered") else "notRequired"
        yield dict(
            ticket=r["ticket"],
            entry=r["host"] + "-" + r["channel"],
            host=r["host"],
            channel=r["channel"],
            origin=("unknown" if not r["decision"] else (data.get("origin") or "none")),
            state=r["state"],
            intent=data.get("intent", "unknown"),
            outcome=data.get("outcome", "unknown"),
            reason=data.get("reason"),
            materials=data.get("materials"),
            policy=data.get("strategy"),
            attempts=r["attempt"],
            presented=delivery == "complete",
            anyPresented=bool(r["presented"]),
            delivery=delivery,
            inputBytes=data.get("inputBytes"),
            elapsedMs=round(r["elapsed"] * 1000) if r["elapsed"] is not None else None,
            summaryCount=len(usage.get("summarySources", [])),
            logicalReads=int(bool(read)),
            physicalReads=read.get("calls"),
            coverage=read.get("coverage"),
        )


def measure(rows, *, observations=None):
    """Join independently checked outcomes by ticket. Missing truth never counts as success."""
    groups = defaultdict(Counter)
    seen = set()
    for r in rows:
        ticket = r["ticket"]
        if ticket in seen:
            raise ValueError("duplicate ticket")
        seen.add(ticket)
        fact = (observations or {}).get(ticket, {})
        group = groups[r["entry"], r["intent"], r["outcome"]]
        group["turns"] += 1
        reason = r.get("reason") or "unknown"
        group.setdefault("reasons", Counter())[reason] += 1
        origin = r.get("origin") or "unknown"
        host = r.get("host") or (r["entry"].split("-", 1)[0] if "-" in r.get("entry", "") else "unknown")
        policy = r.get("policy") or "unknown"
        group.setdefault("dimensions", Counter())[
            f"{origin}|{r['intent']}|{host}|{reason}|{policy}"
        ] += 1
        if r["outcome"] not in OUTCOMES or not r.get("reason"):
            group["unclassified"] += 1
        group["attempts"] += r["attempts"]
        group["retries"] += max(0, r["attempts"] - 1)
        delivery = r.get("delivery", "complete" if r["presented"] else "unknown")
        group["delivery." + delivery] += 1
        group["expectedDelivery"] += int(delivery != "notRequired")
        group["anyPresented"] += int(r.get("anyPresented", r["presented"]))
        group["missingDelivery"] += int(delivery in {"partial", "failed", "unknown"})
        for name in (
            "elapsedMs",
            "inputBytes",
            "inputTokens",
            "outputTokens",
            "logicalReads",
            "physicalReads",
            "firstByteMs",
        ):
            value = r.get(name)
            if value is None:
                value = fact.get(name)
            if value is None or type(value) is bool:
                group[name + "Missing"] += 1
            else:
                group[name] += value
        for case in ("unique", "ambiguous", "invalid"):
            if fact.get("expected") == case:
                group[case + "Total"] += 1
                mismatch = "expectedOutcome" in fact and r["outcome"] != fact["expectedOutcome"]
                group["outcomeMismatch"] += int(mismatch)
                group[case + "Correct"] += int(fact.get("correct") is True and not mismatch)
                group[case + "Unknown"] += int(fact.get("correct") is None)
        group["unjudged"] += int(not fact.get("expected"))
        for key in (
            "wrongEdit",
            "duplicate",
            "outOfScope",
            "stale",
            "missingFact",
            "conflict",
            "unknownResult",
        ):
            if type(fact.get(key)) is bool:
                group[key] += int(fact[key])
            else:
                group[key + "Unknown"] += 1
    return [
        dict(entry=key[0], intent=key[1], outcome=key[2], **counts) for key, counts in sorted(groups.items())
    ]


def record_tool_outcomes(db, turn, step, calls, outputs, blocked, reused, *, direct=False):
    """Bounded aggregate independent of the detailed event window and of host retries."""
    row = db.execute("SELECT json_extract(options,'$.nativeStats') FROM conversation_turn_contexts WHERE turn=?",
                     (turn,)).fetchone()
    if row is None:
        return
    stats = json.loads(row[0] or "{}")
    counts = Counter(stats.get("counts", {}))
    counts["groups"] += 1
    for i, (call, output) in enumerate(zip(calls, outputs, strict=True)):
        name = call["key"]
        result = output.get("result")
        scope = result.get("scope") if isinstance(result, dict) else None
        coverage = result.get("coverage") if isinstance(result, dict) else None
        incomplete = any(isinstance(v, dict) and v.get("complete") is False for v in (scope, coverage))
        if i in blocked:
            kind = "preflightDenied"
        elif call["callId"] in reused:
            kind = "cached"
        elif name in {"discover", "describe"}:
            kind = "discovery"
        elif name in {"read_context", "search_context"}:
            kind = "history"
        elif name in {"list_results", "read_result", "analyze_results"}:
            kind = "local"
        elif output.get("cardPrepared") or isinstance(result, dict) and result.get("cardPrepared"):
            kind = "prepared"
        elif output.get("status") == "confirmation_required":
            kind = "waiting"
        else:
            # Count adapter calls here. Only the operations ledger proves
            # whether a provider was contacted, and how many times.
            kind = "adapter"
        counts[kind] += 1
        reason = None
        if i in blocked:
            reason = blocked[i].get("reason", "preflight")
        elif incomplete or output.get("status") == "partial":
            reason = "partial"
        elif output.get("status") in {"login_required", "invalid_arguments", "rejected", "unavailable",
                                     "failed", "unknown"}:
            reason = output["status"]
        if reason:
            counts["incomplete"] += 1
            stats.setdefault("firstIssue", dict(step=step, ordinal=i, reason=reason, kind=kind))
    stats.update(counts=dict(counts), lastGroupAt=time.time())
    if direct:
        stats["directReadyAt"] = stats["lastGroupAt"]
    db.execute("UPDATE conversation_turn_contexts SET options=json_set(options,'$.nativeStats',json(?)) WHERE turn=?",
               (json.dumps(stats), turn))
