"""Bounded, turn-local references for provenance, feedback and review recipients."""
import json
from uuid import uuid4

from .chat_mirror import public_mirror_text

REF = dict(type="string", pattern="^[a-f0-9]{32}$", minLength=32, maxLength=32)
TASKS = dict(type="array", minItems=1, maxItems=5, items=REF)
AUDIENCE = dict(type="array", minItems=1, maxItems=99, items=REF)
CODE = dict(type="string", pattern="^[a-fA-F0-9]{8}$", minLength=8, maxLength=8)


def _issue(private, slot, item):
    choices = private.setdefault(slot, {})
    for ref, known in choices.items():
        if item == known:
            return ref
    ref = uuid4().hex
    choices[ref] = item
    return ref


def _directory(service, owner):
    entries = service.skill_authoring.dispatch(owner, "recipients", {})["items"]
    with service.tasks._connect() as db:
        active = {(r[0], r[1]): r[2] for r in db.execute(
            "SELECT user_subject,username,account_id FROM workspace_accounts WHERE state='active'")}
    for item in entries:
        name, subject = item["name"], item["subject"]
        if subject != owner and (subject, name) in active and public_mirror_text(name) == name:
            yield dict(name=name, subject=subject, account=active[(subject, name)])


def recipients(service, owner, state):
    entries = list(_directory(service, owner))
    items = [dict(name=e["name"], recipientRef=_issue(state["private"], "reviewChoices", e))
             for e in entries if sum(t["name"] == e["name"] for t in entries) == 1]
    return dict(items=items, submissionAudience="self_plus_explicit_recipients",
                note="本人始终保留。共享送审还需明确指定接收人，独立审批后才会发布。")


def audience(service, owner, state, args):
    """A directory read never authorizes sharing. Rebind each name at dispatch."""
    selected = args.get("audienceRefs")
    if not selected:
        return [owner]
    if not state["route"].get("autonomy") or len(set(selected)) != len(selected):
        raise PermissionError
    directory = list(_directory(service, owner))
    choices = state["private"].get("reviewChoices", {})
    people = [choices.get(ref) for ref in selected]
    if any(item not in directory or [e for e in directory if e["name"] == item["name"]] != [item]
           for item in people):
        raise ValueError
    return [owner, *(item["subject"] for item in people)]


def sample(private, draft, item):
    if item["status"] == "reported":
        proof = dict(test_id=item["test_id"], skill_id=draft["skill_id"], profile=item["profile"],
                     version="draft:" + str(item["revision"]), draft_id=draft["draft_id"])
        item["sampleRef"] = _issue(private, "sampleChoices", proof)
        item["version"] = proof["version"]
    return item


def _tasks(service, row, state, selected=None):
    """Only completed tasks actually presented before this question, on this conversation epoch."""
    from . import conversation_tasks as tasks, conversation_context as context
    from . import conversation_presentation as presentation, conversation_decisions as decisions

    if not state["route"].get("autonomy") or state.get("limits", {}).get("noHistory"):
        raise PermissionError
    owner = row["subject"]
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        captured = db.execute("SELECT sources FROM conversation_turn_contexts WHERE turn=?", (row["id"],)).fetchone()
        if not captured:
            raise PermissionError
        ctx = dict(seen=dict(json.loads(captured[0])), options=context.options_for(db, row))
        current = dict(row, context=ctx)
        candidates = db.execute(tasks._JOIN + """
            WHERE b.subject=? AND b.conversation=? AND b.epoch=? AND t.status='succeeded'
            ORDER BY t.created_at DESC""", (owner, row["conversation"], row["epoch"]))
        found = {}
        for task in candidates:
            tid, code = task["task_id"], task["code"]
            if selected is not None and code not in selected:
                continue
            sources = db.execute("""SELECT t.* FROM conversation_turns t
                WHERE t.id IN (SELECT turn FROM conversation_task_turns WHERE task_id=? UNION
                    SELECT a.turn FROM conversation_actions a JOIN conversation_item_receipts r USING(action_id)
                    WHERE a.task_id=? AND r.turn=a.turn AND r.revision=a.revision
                    AND r.endpoint=? AND r.state IN ('presented','issued','received'))
                AND t.subject=? AND t.conversation=? AND t.epoch=? AND t.state='answered'
                AND t.ticket<? ORDER BY t.ticket DESC""",
                (tid, tid, "web" if row["channel"] == "web" else row["endpoint"],
                 owner, row["conversation"], row["epoch"], row["ticket"]))
            try:
                ticket = next((p["ticket"] for p in sources if context.source(db, current, p["ticket"])
                               and presentation.delivered(db, current, p)
                               and decisions.permitted(db, service, p, {"audience": row["channel"]})), None)
                if ticket is None:
                    continue
                binding = tasks._check(db, service, task)
                service.require_task_result_access(user_subject=owner, task_id=tid)
            except (PermissionError, KeyError, ValueError):
                continue
            proof = dict(code=code, task_id=tid, ticket=ticket, kind=task["kind"])
            if binding:
                proof.update({k: binding[k] for k in ("binding_id", "skill_id", "version", "profile")})
            found[code] = proof
        return found


def sources(service, row, state, code=None):
    if state.get("limits", {}).get("noHistory"):
        if code:
            raise ValueError
        return []
    items = _tasks(service, row, state, {code.upper()} if code else None)
    if code and not items:
        raise ValueError
    return [dict(taskRef=_issue(state["private"], "taskChoices", item),
                 **{k: v for k, v in item.items() if k not in ("code", "binding_id", "task_id")})
            for item in items.values()]


def _selected(service, row, state, refs):
    choices = state["private"].get("taskChoices", {})
    if len(set(refs)) != len(refs) or set(refs) - choices.keys():
        raise ValueError
    selected = [choices[ref] for ref in refs]
    current = _tasks(service, row, state, {item["code"] for item in selected})
    if any(item != current.get(item["code"]) for item in selected):
        raise PermissionError
    return selected


def provenance(service, row, state, args):
    if "taskRef" in args and "taskRefs" in args:
        raise ValueError
    refs = [args["taskRef"]] if "taskRef" in args else args.get("taskRefs")
    if refs:
        tasks = _selected(service, row, state, refs)
        return dict(kind="interaction", task_ids=[item["task_id"] for item in tasks])
    return dict(kind="revision" if args.get("draft_id") else "request")


def feedback(service, row, state, args):
    data = dict(args)
    trial, task = data.pop("sampleRef", None), data.pop("taskRef", None)
    if not trial and not task:
        return data
    if not state["route"].get("autonomy") or (trial and task):
        raise PermissionError
    if trial:
        proof = state["private"].get("sampleChoices", {}).get(trial)
        if not proof:
            raise PermissionError
        draft = service.skill_authoring.get(row["subject"], proof["draft_id"])
        if not any(t["test_id"] == proof["test_id"] and t["status"] == "reported"
                   and t["profile"] == proof["profile"] and proof["version"] == "draft:" + str(t["revision"])
                   for t in draft["tests"]):
            raise ValueError
        data["test_id"] = proof["test_id"]
    else:
        proof, = _selected(service, row, state, [task])
        if not proof.get("binding_id"):
            raise ValueError
        data["binding_id"] = proof["binding_id"]
    if any(data[k] != proof[k] for k in ("profile", "version", "skill_id")):
        raise ValueError
    return data


def remember(private, kind, proof):
    private.setdefault("draftProofs", {}).setdefault(kind, {})[proof[0]] = proof


def proof_for(private, kind, did):
    return private.get("draftProofs", {}).get(kind, {}).get(did, private.get(kind, []))


def merged(bundle, proposal):
    original = {k: bundle["manifest"][k] for k in ("profiles", "executionMode", "required_resources",
                                                    "standard_metadata") if k in bundle["manifest"]}
    original["references"] = {k: v for k, v in bundle["resources"].items() if k != "SKILL.md"}
    return {**original, **proposal}


def compare(authoring, draft, original, args):
    if draft["revision"] != args["expected_revision"]:
        raise ValueError
    candidate = authoring.normalize(draft["skill_id"], merged(original, args["proposal"]))
    old, new = original["resources"], candidate["resources"]
    keys = ("name", "description", "selection", "executionMode", "profiles", "required_resources", "standard_metadata")
    return dict(saved=False, revision=draft["revision"], candidateHash=candidate["content_hash"],
                changed=[k for k in keys if original["manifest"].get(k) != candidate["manifest"].get(k)],
                addedResources=sorted(new.keys() - old.keys()),
                removedResources=sorted(old.keys() - new.keys()),
                changedResources=sorted(k for k in old.keys() & new.keys() if old[k] != new[k]))
