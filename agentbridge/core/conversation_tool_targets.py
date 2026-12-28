"""Carry only the user's displayed OA choices, never raw downstream IDs in the model view."""
from collections import Counter
import re
import time

from . import conversation_compaction as compact, conversation_tool_catalog as catalog
from . import conversation_tool_continuation as prior, conversation_tool_resume as resume
from . import conversation_tool_store as store
from .conversation_controls import enabled
from .conversation_oa_selection import ordinal, proposed_ordinals

_ALLOWED = {"rowRef": ("oa_workflow_sent_list", "oa_workflow_revoke_prepare", "affair_id"),
            "applicationRef": ("oa_meeting_room_my_applications_list",
                               "oa_meeting_room_application_cancel_prepare", "application_id")}


def _eligible(state):
    route = state["route"]
    return (all(route.get(k) for k in ("autonomy", "oa", "links", "trustedPrepare"))
            and enabled("presentation-use") and enabled("derived-read")
            and not compact.only_current(state["view"]["prompt"])
            and not re.search("不保存|不记录|不记忆", state["view"]["prompt"]))


_DAY = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")


def _day(item):
    match = _DAY.match(str(item.get("date") or ""))
    return match[0] if match else None


def _positioned(rows, answer):
    """Ordinal references require a complete ordered presentation, even if the query had another order."""
    numbers = list(re.finditer(r"(?:^|[。；\n])\s*(?:\*\*)?([1-9][0-9]{0,2})[、.．)）]\s*", answer))
    if not numbers or [int(m[1]) for m in numbers] != list(range(1, len(numbers) + 1)):
        return {}
    refs = []
    for start, end in zip(numbers, [m.start() for m in numbers[1:]] + [len(answer)]):
        line = answer[start.end():end]
        matches = [ref for ref, row in rows.items() if resume._shown_title(line, row["title"])]
        if len(matches) > 1 and len({rows[r]["title"] for r in matches}) == 1:
            # A date disambiguates only if all competing records supply
            # one, and the numbered line itself displays just that date.
            dates = _DAY.findall(line)
            if len(dates) == 1 and all(_day(rows[r]) for r in matches):
                matches = [r for r in matches if _day(rows[r]) == dates[0]]
        if len(matches) != 1 or matches[0] in refs:
            return {}
        refs.extend(matches)
    return {r: i for i, r in enumerate(refs, 1)}


def _shown(state, answer):
    candidates = {r: entry for r, entry in state["private"].get("oa", {}).items()
                  if entry["kind"] in _ALLOWED and entry.get("title")
                  and entry.get("collection") in ("sent", "my_applications")
                  and set(_ALLOWED[entry["kind"]][:2]) <= state["index"].keys()}
    titles = Counter(v["title"] for v in candidates.values())
    positions = _positioned(candidates, answer)
    rows = {}
    for ref, entry in candidates.items():
        title, kind = entry["title"], entry["kind"]
        repeated = titles[title] > 1
        if (answer.count(title) != titles[title]
                or repeated and any(r not in positions for r, v in candidates.items() if v["title"] == title)
                or ref not in positions and not resume._shown_title(answer, title)):
            continue
        rows[ref] = dict(kind=kind, title=title, repeated=repeated, target=entry[_ALLOWED[kind][2]],
                         date=entry.get("date"), position=positions.get(ref),
                         unique=sum(v["kind"] == kind for v in candidates.values()) == 1)
    return rows


def save(db, service, row, state, answer):
    if not _eligible(state) or not (rows := _shown(state, answer)):
        return
    tid = row["id"]
    record = db.execute("SELECT * FROM conversation_tool_resume WHERE turn=?", (tid,)).fetchone()
    value = (store.unseal(service, dict(turn="resume/" + tid, sealed=record["sealed"])) if record
             else dict(answer=catalog.digest(answer), expires=time.time() + resume.LIFETIME, resume={}, hints={}))
    value.update(binding=state["binding"], grant=service.user_grants.get(row["subject"])["revision"], proposals=rows)
    if len(catalog.encode(value)) <= resume.LIMIT:
        db.execute("INSERT OR REPLACE INTO conversation_tool_resume VALUES(?,?,?)",
                   (tid, value["expires"], store.seal(service, "resume/" + tid, value)))


def _number(db, parent):
    # Database tickets are global, not a user's ordinal. Number answered
    # turns inside this topic and epoch only, without leaking other traffic.
    return db.execute("""SELECT count(*) FROM conversation_turns
        WHERE subject=? AND conversation=? AND epoch=? AND ticket<=? AND state='answered'""",
        (parent["subject"], parent["conversation"], parent["epoch"], parent["ticket"])).fetchone()[0]


def restore(db, service, row, state, audience):
    if not _eligible(state) or "oa" not in state.get("domains", ()):
        return
    parent = prior.previous(db, row)
    if not parent or not db.execute("SELECT 1 FROM conversation_dependencies WHERE turn=? AND source=? AND digest=?",
                                    (row["id"], parent["id"], compact._hash(parent))).fetchone():
        return
    record = prior.load(db, service, row, parent, audience)
    if not record or not record.get("proposals"):
        return
    rows = {ref: v for ref, v in record["proposals"].items()
            if set(_ALLOWED[v["kind"]][:2]) <= state["index"].keys()}
    hints = [{v["kind"]: ref, "title": v["title"], "displayPosition": v["position"], "date": v["date"]}
             for ref, v in rows.items()]
    if not hints or len(catalog.encode(hints)) > min(16384, state["budget"] // 4):
        return
    proof = prior.proof(db, parent, record)
    prior.validate(db, service, row, proof)
    private = state["private"]
    ticket = _number(db, parent)
    private.update(proposalRows={r: dict(v, ticket=ticket) for r, v in rows.items()}, snapshotProof=proof,
                   resumeExpiry=min(private.get("resumeExpiry", record["expires"]), record["expires"]))
    state["view"]["system"] += ("\n上一轮本人实际看到的清单引用，仅按本轮原话选择。"
                                "位置按展示顺序，缺位置不可按序号选。\n" + catalog.encode(hints).decode())


def historical(db, service, row, state, parent, audience):
    """Rehydrate handles only after an explicit, authorized history read.

    Never derive positions from prose summaries, refreshed lists, or from a
    broader grant than the one which originally sealed the presentation.
    """
    if (not _eligible(state) or state.get("independentOnly")
            or not db.execute("SELECT 1 FROM conversation_dependencies WHERE turn=? AND source=? AND digest=?",
                              (row["id"], parent["id"], compact._hash(parent))).fetchone()):
        return []
    private = state["private"]
    proofs = private.setdefault("historyProofs", {})
    if parent["id"] not in proofs and len(proofs) >= 8:
        return []
    record = prior.load(db, service, row, parent, audience, historical=True)
    if not record or not record.get("proposals"):
        return []
    current = private.setdefault("proposalRows", {})
    ticket = _number(db, parent)
    rows = {ref: dict(v, ticket=ticket, historical=True)
            for ref, v in record["proposals"].items()
            if set(_ALLOWED[v["kind"]][:2]) <= state["index"].keys()}
    if not rows or any(r in current and current[r].get("ticket") != ticket for r in rows):
        return []
    hints = [{v["kind"]: r, "title": v["title"], "displayPosition": v["position"],
              "date": v["date"], "sourceTurn": ticket} for r, v in rows.items()]
    if len(catalog.encode(hints)) > min(16384, state["budget"] // 4):
        return []
    proof = dict(prior.proof(db, parent, record), historical=True)
    prior.validate(db, service, row, proof)
    proofs[parent["id"]] = proof
    private["resumeExpiry"] = min(private.get("resumeExpiry", record["expires"]), record["expires"])
    for ref, item in rows.items():
        current.setdefault(ref, item)
    return hints


_TICKET = re.compile(r"第\s*([0-9一二三四五六七八九十百]+)\s*轮")


def target(state, ref, kind, prompt):
    shown = state["private"].get("proposalRows", {})
    item = shown.get(ref)
    if not item or item["kind"] != kind:
        raise ValueError
    tickets = [ordinal(raw) for raw in _TICKET.findall(prompt)]
    if tickets:
        if tickets != [item.get("ticket")]:
            raise ValueError
        prompt = _TICKET.sub(" ", prompt)
    elif item.get("historical"):
        # A model-selected history entry can never rebind "the second one".
        # Require an explicit source for old lists, even if only one was read.
        raise ValueError
    peers = [v for v in shown.values() if v.get("ticket") == item.get("ticket")]
    if any(other["title"] != item["title"] and other["title"] in prompt for other in peers):
        raise ValueError
    dates = _DAY.findall(prompt)
    if dates and dates != [_day(item)]:
        raise ValueError
    numbers = proposed_ordinals(re.sub(r"(第\s*[一二三四五六七八九十百0-9]+\s*)份", r"\1条", prompt))
    if numbers:
        if numbers != [item["position"]]:
            raise ValueError
    elif item.get("repeated") and (not dates or item["title"] not in prompt):
        raise ValueError
    elif item["title"] not in prompt:
        # Only an unqualified deictic may point to the sole result. A
        # different named application must never match just by recency.
        pointer = r"(?:刚才|刚提交|刚发起|刚发|这)(?:的)?(?:这|那)?[条份项个]?(?:已发流程|流程|会议室申请|申请)"
        if not (item["unique"] and re.search(pointer, prompt)):
            raise ValueError
    return item["target"]
