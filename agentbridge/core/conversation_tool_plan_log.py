"""Bridge a verified OA → draft → Taihua terminal into the existing task coordinator."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import conversation_tool_prepare as forms, conversation_worklog as log
from .conversation_controls import enabled
from . import conversation_tasks as tasks
from .conversation_tasks import _require
from .planning_policy import compile_temporal_constraints
from .store_transactions import store_transaction


def permitted(service, owner, token, route):
    if not (enabled("task-actions") and enabled("presentation-use")
            and all(route.get(k) for k in ("autonomy", "plans", "trustedPrepare", "oa", "taihua"))):
        return False
    try:
        service.user_grants.require_tool(owner, forms.KEYS[forms.LOG])
        forms.check(service, owner, token, forms.LOG)
    except (KeyError, ValueError, PermissionError):
        return False
    return True


def requested(args):
    return any(step.get("capabilityName") == forms.LOG for step in args["steps"])


def validate(service, owner, token, row, state, args, catalog):
    """Freeze the same input, ordered source set, day and dependency edges as the actual runner.

    Never dispatch an arbitrary graph to a writer. The established task service
    retains its task binding, daily reservation, refresh and approval contract.
    """
    if ("windows" in args or "sourceText" in args or not permitted(service, owner, token, state["route"])
            or state.get("isolated") or state.get("analysisTools") or state.get("independentOnly")):
        raise PermissionError
    from .planning_catalog import discover_planning_catalog
    if discover_planning_catalog(catalog)["catalogRevision"] != args["expected_revision"]:
        raise ValueError
    today = datetime.fromtimestamp(row["created"], ZoneInfo("Asia/Shanghai")).date()
    request = log.parse(state["view"]["prompt"], today=today)
    if not request or request["profile"] != "fill":
        raise ValueError
    expected = log.proposal_for(request)
    if args.get("schema_version", expected["schemaVersion"]) != expected["schemaVersion"]:
        raise ValueError
    original = dict(expected, steps=args["steps"], constraints=args["constraints"])
    accepted = datetime.fromtimestamp(row["created"], timezone.utc).isoformat()
    compiled, context = compile_temporal_constraints(original, accepted_at=accepted)
    reference, proof = compile_temporal_constraints(expected, accepted_at=accepted)
    if (not context or context["absoluteRange"] != proof["absoluteRange"]
            or context["stepDateBasis"] != proof["stepDateBasis"] or compiled["steps"] != reference["steps"]):
        raise ValueError
    seen = state["private"].get("contracts", {}).get(args["expected_revision"], {})
    for step in compiled["steps"]:
        name = step.get("capabilityName") or step["transformName"]
        entries = catalog["capabilities" if "capabilityName" in step else "transforms"]
        if not any(e["name"] == name for e in entries) or set(seen.get(name, [])) != {"input", "output", "planning"}:
            raise ValueError
        if "capabilityName" in step:
            service.user_grants.require_capability(owner, name, step.get("arguments", {}))
    tasks._authorize(service, owner, token, service.task_plan_required_scopes(reference))
    return request


def start(service, host, token, row, state, request):
    from . import conversation_media as media, conversation_pending as pending
    from . import conversation_tool_proposal as proposals, conversation_tool_trusted as trusted
    from . import conversation_tools as native, conversation_task_views as views

    owner = row["subject"]
    group = native.Claim(row["id"], state["view"]["step"], [], row["snapshot"])
    with store_transaction(service.tasks) as db:
        accepted = proposals._claim(db, row)
        claim = native.NativeEffect(accepted.row, service, host, token, group, accepted.message, accepted.run)
        _require(claim.live(db) and not media.restricted(db, row["id"]))
        ctx = claim.row["context"]
        _require(ctx["selection"] in (None, "reply", "switch") and not ctx["selected"]
                 and not any(ctx["options"].get(k) for k in ("businessOrigins", "listConflict", "digestSelection")))
        pending._workspace(db, owner, host, claim.row)
        checked, item, day, authority = trusted._log(db, service, token, claim)
        _require(checked == request)

    def active():
        with service.tasks._connect() as db:
            db.execute("BEGIN")
            _require(claim.live(db) and pending._authority(service, db, owner) == authority)
            return True

    state["private"]["planCommand"] = forms.LOG
    try:
        decision = tasks._new_log(service, owner, host, token, claim, checked, item,
                                  datetime.fromisoformat(day).date(), active)
        if decision.get("requestedCard"):
            with store_transaction(service.tasks) as db:
                _require(claim.live(db))
                views.request(db, service, row, decision["requestedCard"])
    except ValueError as exc:
        # The task may already own the day. Never turn uncertainty into an argument retry.
        raise PermissionError from exc
    state["private"]["preparationReply"] = decision["reply"]
    return dict(status="succeeded", result=dict(submitted=False))
