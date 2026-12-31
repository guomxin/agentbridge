"""Link independently confirmed OA reads on one user request without pooling their authority."""
import json
import time

from . import conversation_actions as actions, conversation_tool_catalog as catalog

LABELS = {"oa_workflow_detail_get": "正文详情", "oa_workflow_opinions_list": "审批意见",
          "oa_workflow_state_get": "流程状态"}


def _identity(turn, ref, obj):
    # The original, opaque row reference is part of the identity. A lookalike
    # title, or a fresh list returning the same affair, cannot join this group.
    if (obj.get("kind") != "rowRef" or not ref or not obj.get("affair_id")
            or not obj.get("collection") or not obj.get("title")):
        raise PermissionError
    return catalog.digest([turn, ref, obj["collection"], obj["affair_id"], obj["title"],
                           obj.get("date"), obj.get("target_ref"), obj.get("displaySource")])


def _plan(db, tid):
    saved = db.execute("SELECT json_extract(options,'$.oaReadPlan') FROM conversation_turn_contexts WHERE turn=?",
                       (tid,)).fetchone()
    return json.loads(saved[0]) if saved and saved[0] else []


def reserve(db, row, state, key, args, aid):
    """Record only a fingerprint and the request binding before creating a waiting action.

    Return True for a duplicate. No effect or authorization passes from one item to another.
    """
    if key not in LABELS or not state["route"].get("autonomy"):
        return False
    ref = args["rowRef"]
    obj = state["private"]["oa"][ref]
    if not obj.get("affair_id") or not obj.get("title") or not obj.get("collection"):
        return False  # A standalone state lookup can have just an opaque target.
    identity = _identity(row["id"], ref, obj)
    plan = _plan(db, row["id"])
    request = catalog.digest([key, args])
    if any(p["request"] == request and p["identity"] == identity for p in plan):
        return True
    # Different arguments for one capability are distinct decisions. Do not
    # silently replace e.g. a request for one excerpt with a full-text read.
    ordinal = sum(p["identity"] == identity and p["key"] == key for p in plan)
    plan.append(dict(id=aid, key=key, identity=identity, ordinal=ordinal, request=request))
    db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.oaReadPlan',json(?))
                  WHERE turn=?""", (catalog.encode(plan).decode(), row["id"]))
    return False


def _entries(db, tid, aid):
    plan = _plan(db, tid)
    selected = next((p for p in plan if p["id"] == aid), None)
    if not selected:
        return []
    if (len(plan) == 2 and {p["key"] for p in plan} ==
            {"oa_workflow_detail_get", "oa_workflow_opinions_list"}):
        return plan
    return [p for p in plan if (p["identity"], p["ordinal"]) == (selected["identity"], selected["ordinal"])]


def members(db, turn, action):
    """Use the original order, including rejected items whose sealed payload has been erased."""
    entries = _entries(db, turn["id"], action["action_id"])
    if len(entries) < 2:
        return [action]
    by_id = {a["action_id"]: a for a in actions.rows(db, turn["id"])}
    return [by_id[p["id"]] for p in entries]


def ready(db, turn, action):
    return not any(a["action_id"] != action["action_id"] and a["state"] in ("waiting", "executing")
                   and a["expires"] > time.time() for a in members(db, turn, action))


def snapshot(db, parent, action, *, at):
    """Freeze exact versions and outstanding decisions. Only successes convey data."""
    entries = _entries(db, parent["id"], action["action_id"])
    if len(entries) < 2:
        return {}
    by_id = {a["action_id"]: a for a in actions.rows(db, parent["id"])}
    items, steps = [], []
    for p in entries:
        a = by_id.get(p["id"])
        if not a or a["kind"] != "confirm" or a["request_hash"] != p["request"] or p["key"] not in LABELS:
            raise PermissionError
        status = a["state"]
        if status in ("waiting", "completed") and a["expires"] <= at:
            status = "expired"
        if status == "completed":
            if not a["output"]:
                raise PermissionError
            items.append([a["action_id"], a["revision"]])
        steps.append([p["key"], status])
    return dict(confirmedItems=items, confirmedSteps=steps, confirmedIdentity=[e["identity"] for e in entries])


def combine(parent, frozen, values):
    """Verify each independent decision against its own original item."""
    scope = []
    current = iter(values)
    for (key, status), identity in zip(frozen["confirmedSteps"], frozen["confirmedIdentity"], strict=True):
        step = dict(source=key, status=status)
        if status == "completed":
            value = next(current)
            ref = value["result"].get("rowRef")
            if (value["source"] != key or
                    _identity(parent["id"], ref, value.get("objects", {}).get(ref, {})) != identity):
                raise PermissionError
            step["result"] = value["result"]
        scope.append(step)
    return dict(steps=scope)
