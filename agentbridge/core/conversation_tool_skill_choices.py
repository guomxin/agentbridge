"""Bounded, turn-local references for provenance, feedback and review recipients."""
import re
from uuid import uuid4

from .chat_mirror import public_mirror_text
from .conversation_tool_catalog import unquoted

REF = dict(type="string", pattern="^[a-f0-9]{32}$", minLength=32, maxLength=32)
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
        if (subject != owner and (subject, name) in active and public_mirror_text(name) == name
                and not re.search(r"[、，,；。\s“”《》]", name)):
            yield dict(name=name, subject=subject, account=active[(subject, name)])


def recipients(service, owner, state):
    entries = list(_directory(service, owner))
    items = [dict(name=e["name"], recipientRef=_issue(state["private"], "reviewChoices", e))
             for e in entries if sum(t["name"] == e["name"] for t in entries) == 1]
    return dict(items=items, submissionAudience="self_plus_explicit_recipients",
                note="本人始终保留。共享送审还需明确指定接收人，独立审批后才会发布。")


def audience(service, owner, state, args):
    """A directory read never authorizes sharing. Rebind each name at dispatch."""
    text = state["view"]["prompt"]
    selected = args.get("audienceRefs")
    if not selected:
        if re.search(r"共享|分享|分配|接收人|所有人|全员", unquoted(text)):
            raise ValueError
        return [owner]
    if not state["route"].get("autonomy") or len(set(selected)) != len(selected):
        raise PermissionError
    directory = list(_directory(service, owner))
    choices = state["private"].get("reviewChoices", {})
    people = [choices.get(ref) for ref in selected]
    if any(item not in directory or [e for e in directory if e["name"] == item["name"]] != [item]
           for item in people):
        raise ValueError
    # The entire audience clause must be present once and in the user's own
    # instruction, never inside the draft, reason, an example or a quote.
    labels = [p["name"] for p in people]
    match = re.fullmatch(r"([^，,；;。\n]+)[，,；;]\s*(?:并)?(?:共享给|分享给|接收人[：:])\s*"
                         r"(?:本人[、和及])?([^。；;\n]+)[。!]?", text.strip())
    if (not match or not re.search(r"送审|提请审核|提交审核|提交审批", unquoted(match[1]))
            or re.search(r"仅自己|仅本人|所有人|全员|示例|材料|假设", unquoted(match[1]))
            or re.split(r"\s*[、,，]\s*", match[2].rstrip("!").strip()) != labels):
        raise ValueError
    return [owner, *(item["subject"] for item in people)]


def sample(private, draft, item):
    if item["status"] == "reported":
        proof = dict(test_id=item["test_id"], skill_id=draft["skill_id"], profile=item["profile"],
                     version="draft:" + str(item["revision"]), draft_id=draft["draft_id"])
        item["sampleRef"] = _issue(private, "sampleChoices", proof)
        item["version"] = proof["version"]
    return item


def _task(service, row, code):
    from . import conversation_tasks as tasks, conversation_context as context
    from . import conversation_presentation as presentation, conversation_decisions as decisions
    owner = row["subject"]
    if not re.fullmatch(CODE["pattern"], code):
        raise ValueError
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        task = db.execute(tasks._JOIN + """WHERE b.subject=? AND b.code=? AND b.conversation=?
            AND b.epoch=? AND b.binding IS NOT NULL AND t.status='succeeded'""",
            (owner, code.upper(), row["conversation"], row["epoch"])).fetchone()
        if not task:
            raise PermissionError
        binding = tasks._check(db, service, task)
        sources = db.execute("""SELECT t.* FROM conversation_turns t JOIN conversation_task_turns a ON a.turn=t.id
            WHERE a.task_id=? AND t.subject=? AND t.conversation=? AND t.epoch=? AND t.state='answered'
            AND t.ticket<? ORDER BY t.ticket DESC""",
            (task["task_id"], owner, row["conversation"], row["epoch"], row["ticket"]))
        if not binding or not any(context.source(db, row, p["ticket"]) and presentation.delivered(db, row, p)
                                  and decisions.permitted(db, service, p, {"audience": row["channel"]}) for p in sources):
            raise PermissionError
        service.require_task_result_access(user_subject=owner, task_id=task["task_id"])
        return dict(code=code.upper(), task_id=task["task_id"], binding_id=binding["binding_id"],
                    skill_id=binding["skill_id"], version=binding["version"], profile=binding["profile"])


def source(service, row, state, code):
    prompt = unquoted(state["view"]["prompt"])
    if (not state["route"].get("autonomy") or state.get("independentOnly") or state.get("isolated")
            or not re.search(r"(?:任务|事项)(?:编号)?[：:\s]*" + re.escape(code) + "(?![a-z0-9_-])", prompt, re.I)):
        raise PermissionError
    item = _task(service, row, code)
    return dict(taskRef=_issue(state["private"], "taskChoices", item),
                **{k: item[k] for k in ("code", "skill_id", "version", "profile")})


def _selected_task(service, row, state, ref):
    item = state["private"].get("taskChoices", {}).get(ref)
    if not item or _task(service, row, item["code"]) != item:
        raise PermissionError
    return item


def provenance(service, row, state, args):
    if ref := args.get("taskRef"):
        item = _selected_task(service, row, state, ref)
        return dict(kind="interaction", task_ids=[item["task_id"]])
    return dict(kind="revision" if args.get("draft_id") else "request")


def feedback(service, row, state, args):
    data = dict(args)
    trial, task = data.pop("sampleRef", None), data.pop("taskRef", None)
    if not trial and not task:
        return data, ""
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
        label = "试用" + proof["test_id"]
    else:
        proof = _selected_task(service, row, state, task)
        data["binding_id"] = proof["binding_id"]
        label = "任务" + proof["code"]
    if any(data[k] != proof[k] for k in ("profile", "version", "skill_id")):
        raise ValueError
    return data, label


def remember(private, kind, proof):
    # Old sessions used a single slot. Retain the last proof for those
    # readers and use the per-draft index whenever the new reader is active.
    private[kind] = proof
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
