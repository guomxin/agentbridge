"""Bridge a verified OA → draft → Taihua terminal into the existing task coordinator."""
from datetime import datetime

from . import conversation_tool_prepare as forms
from .conversation_controls import enabled
from . import conversation_tasks as tasks
from .conversation_tasks import _require
from .store_transactions import store_transaction


def permitted(service, owner, token, route):
    if not (enabled("task-actions") and enabled("presentation-use")
            and all(route.get(k) for k in ("autonomy", "plans", "trustedPrepare", "oa", "taihua"))):
        return False
    try:
        service.user_grants.require_tool(owner, forms.KEYS[forms.LOG])
        forms.check(service, owner, token, forms.LOG)
        item = service.skills.available_item(owner, "oa-work-log", "fill")
        return tasks.reviewed(service, "oa-work-log", "fill", item["content_hash"])
    except (KeyError, ValueError, PermissionError):
        return False


def requested(args):
    return any(step.get("capabilityName") == forms.LOG for step in args["steps"])


def request(proposal, context, state):
    """The daily lock and refresh both need one date and the actual OA collections."""
    if state.get("analysisTools") or not context:
        raise PermissionError
    fields = proposal["steps"][-1].get("arguments", {})
    day = fields.get("log_date")
    if (not day or context["absoluteRange"] != {"start": day, "end": day}
            or set(fields) - {"log_date", "hours", "project"}):
        raise ValueError
    sources = []
    for step in proposal["steps"][:-1]:
        if name := step.get("capabilityName"):
            collection = {"oa.workflow.done.list": "done", "oa.workflow.sent.list": "sent"}.get(name)
            if not collection or collection in sources:
                raise ValueError
            sources.append(collection)
    if not sources or proposal["steps"][-1].get("capabilityName") != forms.LOG:
        raise ValueError
    return dict(profile="fill", collections=sources, proposal=proposal, **fields)


def start(service, host, token, row, state, request):
    from . import conversation_media as media, conversation_pending as pending
    from . import conversation_tool_proposal as proposals, conversation_tool_trusted as trusted
    from . import conversation_tools as native

    owner = row["subject"]
    group = native.Claim(row["id"], state["view"]["step"], [], row["snapshot"])
    with store_transaction(service.tasks) as db:
        accepted = proposals._claim(db, row)
        claim = native.NativeEffect(accepted.row, service, host, token, group, accepted.message, accepted.run,
                                    state["actionId"])
        _require(claim.live(db) and not media.restricted(db, row["id"]))
        pending._workspace(db, owner, host, claim.row)
        checked, item, day, authority = trusted._log(db, service, token, claim, request)
        _require(checked == request)

    def active():
        with service.tasks._connect() as db:
            db.execute("BEGIN")
            _require(claim.live(db) and pending._authority(service, db, owner) == authority)
            return True

    try:
        return tasks._new_log(service, owner, host, token, claim, checked, item,
                              datetime.fromisoformat(day).date(), active)
    except ValueError as exc:
        # The task may already own the day. Never turn uncertainty into an argument retry.
        raise PermissionError from exc
