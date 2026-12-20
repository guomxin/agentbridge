"""Bounded per-turn diagnostics and replayable, content-free measurements.

The client cannot supply ground truth. Only an isolated verifier can join a
synthetic case to its oracle. In production an absent oracle remains unknown.
"""

import json
import re
from collections import Counter, defaultdict

POLICY = 3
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


BUSINESS = re.compile(
    r"(?:提交|办理|准备|同意|拒绝|取消|续办|恢复|修改|授权)(?:第.{1,6}项|原任务|待办|审批|日志|核对卡)"
)
READ = re.compile("查询|总结|读取|复核|重查|查一下|核实")
# A shared verb does not identify a target. Require an object and a
# corresponding change, independent of which operation matched first.
_EDIT = r"(?:改为|改成|修改为|调整为|换成|更正为|改短|精简|缩短|润色|重写|改写)"
_DOCUMENT = re.compile(r"(?:通知|文稿|邮件|稿件|初稿|上一版|报告)(?:的正文|内容)?(?:再)?" + _EDIT
                       +r"|(?:改写|润色|精简|重写|改短)(?:这份|上份|这封)?(?:通知|文稿|邮件|稿件|初稿|报告)")
_FACT = re.compile(r"(?:统计周期|项目周期|交付日|截止日|例会日|统计口径|估算单位)" + _EDIT)
_HOURS = re.compile(r"(?:日志|工时)(?:的?工时)?"+_EDIT+r"(?:为)?[0-9一二两三四五六七八九十.半]+(?:个)?小时")
SEPARATE = "本轮包含不同操作，请分开发送并分别指定目标。未执行操作。"


def incompatible(text):
    """A combined request cannot run the first matching side effect."""
    text = re.sub(r"\s+", "", text)
    actions = set()
    for part in re.split(r"[，,。；;\n]|然后|同时|顺便|并且|接着", text):
        if BUSINESS.search(part):
            actions.add("task")
        if _HOURS.search(part):
            actions.add("task")
        if _FACT.search(part):
            actions.add("fact")
        if _DOCUMENT.search(part):
            actions.add("document")
        if READ.search(part) and re.search(r"日志|评论|附件", part):
            actions.add("read")
        if re.search("切回文稿|切换文稿|文稿命名|撤回这次修改|起草一份通知", part):
            actions.add("document")
        if re.match("(?:请|帮我)?(?:记住|删除记忆|清除记忆)", part):
            actions.add("memory")
    # A confirmed memory may itself be a single project-field correction.
    if actions == {"memory","fact"} and not re.search(r"同时|然后|并且|另[外再]",text):
        return False
    return len(actions) > 1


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
    event = dict(
        strategy=POLICY,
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


def events(db, subject, *, after=0, limit=1000):
    """One event per ticket, irrespective of retries. No user text, IDs, or receipts."""
    for r in db.execute(
        """SELECT t.ticket,t.host,t.channel,t.state,t.attempt,c.completed,
              c.completed-t.created AS elapsed,json_extract(c.options,'$.decision') AS decision,c.usage,
              EXISTS(SELECT 1 FROM conversation_presentations p WHERE p.turn=t.id) AS presented,
              json_extract(e.payload_json,'$.read_summary') AS summary
           FROM conversation_turns t LEFT JOIN conversation_turn_contexts c ON c.turn=t.id
           LEFT JOIN conversation_decisions d ON d.turn=t.id
           LEFT JOIN skill_load_events e ON e.user_subject=t.subject
              AND e.dedupe_key=json_extract(d.proof,'$.binding_id')
           WHERE t.subject=? AND t.ticket>? ORDER BY t.ticket LIMIT ?""",
        (subject, after, min(10000, max(1, limit))),
    ):
        data = json.loads(r["decision"] or "{}")
        usage = json.loads(r["usage"] or "{}")
        read = data.get("read") or json.loads(r["summary"] or "{}")
        yield dict(
            ticket=r["ticket"],
            entry=r["host"] + "-" + r["channel"],
            state=r["state"],
            intent=data.get("intent", "unknown"),
            outcome=data.get("outcome", "unknown"),
            reason=data.get("reason"),
            materials=data.get("materials"),
            policy=data.get("strategy"),
            attempts=r["attempt"],
            presented=bool(r["presented"]),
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
        group.setdefault("reasons", Counter())[r.get("reason") or "unknown"] += 1
        if r["outcome"] not in OUTCOMES or not r.get("reason"):
            group["unclassified"] += 1
        group["attempts"] += r["attempts"]
        group["retries"] += max(0, r["attempts"] - 1)
        group["missingDelivery"] += int(not r["presented"])
        for name in ("elapsedMs", "inputBytes", "logicalReads", "physicalReads", "firstByteMs"):
            value = r.get(name, fact.get(name))
            if value is None:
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
