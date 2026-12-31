"""Owner-bound reads without reusable result projections.

Each adapter supplies object identities from the actual page returned to the
model. Keep only those identities, authorization requirements and digests in
the sealed text proof. Never replay a tool, keep arguments, or restore refs.
"""
import json
import sqlite3

from . import conversation_tool_catalog as catalog
from . import conversation_tool_operations as operations, conversation_tool_plans as plans
from . import conversation_tool_authoring as authoring
from .conversation_tool_catalog import digest
from .user_grants import CAPABILITY_PERMISSIONS

_ERRORS = (LookupError, PermissionError, ValueError, TypeError, sqlite3.Error)
_PUBLISHED = {catalog.CATALOG, catalog.DETAIL, *authoring.resources.KEYS}


def handles(key):
    return key in (catalog.CATALOG, catalog.DETAIL) or catalog.domain(key) in {"operations", "plans", "authoring"}


def _check(ok):
    if not ok:
        raise PermissionError


def begin(service, row, token, key):
    """Anchor the permission chains before the read, never at answer time."""
    try:
        owner = row["subject"]
        grant = service.user_grants.get(owner)
        if not grant:
            return
        start = dict(revision=grant["revision"], permissions=digest(grant["permissions"]))
        if key == plans.GET:
            from .conversation_tool_resources import _generation
            start["oa"] = _generation(service, owner, token, "oa")
        if key in _PUBLISHED or key in (plans.CATALOG, plans.PREVIEW, authoring.LIST):
            start["assignments"] = []
            for name in ("global", "user:" + owner):
                config = service.skills.config(name)
                start["assignments"].append([config["revision"], digest(config)])
        return start
    except _ERRORS:
        return


def _skills(key, output):
    if key == catalog.CATALOG:
        return [[i["id"], i["version"], i["profiles"]] for i in output["items"]]
    if key == catalog.DETAIL:
        # Even a single-mode detail includes all visible modes in its header.
        item = output["item"]
        return [[item["id"], item["version"], item["profiles"]]]
    result = output["result"]
    if key == authoring.resources.DISCOVER:
        return [[i["skill_id"], i["version"], [p["profile"] for p in i["profiles"]]] for i in result["items"]]
    items = result["steps"] if key == authoring.resources.COMPOSITION else [result]
    return [[i["skill_id"], i["version"], [i["profile"]]] for i in items]


def _assignments(db, service, subject, anchors, profiles):
    """Check changes to the profiles actually shown. Gaps cannot prove continuity."""
    for owner, (revision, stamp) in zip(("global", "user:" + subject), anchors, strict=True):
        current = service.skills.config(owner, db)
        if current["revision"] != revision:
            for before, after in db.execute("""SELECT before_json,after_json FROM skill_events
                    WHERE owner=? AND json_extract(after_json,'$.revision')>? ORDER BY rowid""", (owner, revision)):
                cfg = json.loads(after)
                _check(digest(json.loads(before)) == stamp and cfg["revision"] == revision + 1)
                for sid, modes in profiles.items():
                    setting = cfg["value"].get(sid)
                    if owner == "global":
                        _check(setting != "disabled" and (setting or
                               service.skills.current(sid, db)["manifest"].get("status") != "disabled"))
                    else:
                        _check(setting and modes <= set(setting["profiles"]))
                revision, stamp = cfg["revision"], digest(cfg)
        _check(stamp == digest(current))


def _published(db, service, subject, items, anchors, required):
    if not items:
        return []
    from . import conversation_skills
    profiles = {}
    for sid, _, modes in items:
        _check(modes)
        profiles.setdefault(sid, set()).update(modes)
    _assignments(db, service, subject, anchors, profiles)
    bundles = {sid: service.skills.current(sid, db) for sid in profiles}
    visible, _ = conversation_skills._catalog(service, subject, entries=bundles)
    available = {item["id"]: item for item in visible["items"]}
    evidence, sources = [], set()
    for sid, version, modes in items:
        item = available[sid]
        _check(item["version"] == version)
        evidence.append(item["content_hash"])
        for mode in modes:
            profile = item["profiles"][mode]
            requirements = bundles[sid]["manifest"]["profiles"][mode]
            required.update(requirements.get("all", []))
            if choices := requirements.get("any"):
                required.add("any:" + "|".join(sorted(choices)))
            sources.update(profile["sources"])
            evidence.append(digest([profile, item["settings"].get("source_id")]))
    if sources:
        from agentbridge.database.independent import IndependentDatabase
        from agentbridge.database.sources import Sources
        records, grants = Sources(service.home), IndependentDatabase(service.home).grants
        for source in sorted(sources):
            evidence.append([source, records.get(source)["revision"], grants.get(subject, source)["revision"]])
    return evidence


def capability(service, subject, name, args, required):
    """Same parameter-sensitive policy used for the original receipt."""
    from .conversation_tool_resources import _snapshot_permissions
    service.user_grants.require_capability(subject, name, args)
    if name in {"oa.template.list", "oa.addressbook.export", "oa.addressbook.group.list",
                "oa.addressbook.group.members", "smartlight.report.export"}:
        permissions = _snapshot_permissions(name.replace(".", "_"), args, service.user_grants.get(subject), [])
        _check(permissions)
        required.update(permissions)
    elif name == "oa.workflow.pending.batch.prepare":
        required.add("oa.workflow.read")
    else:
        required.add(CAPABILITY_PERMISSIONS[name])


def _select(state, key, args, output):
    if key in _PUBLISHED:
        return dict(skills=_skills(key, output))
    _check(output.get("status") == "succeeded")
    result = output["result"]
    if catalog.domain(key) == "operations":
        return operations.history_source(state, key, args, result)
    if catalog.domain(key) == "plans":
        return plans.history_source(state, key, args, result)
    return authoring.history_source(state, key, result)


def _task_sources(db, service, row, fact, required):
    """Recheck the exact presented, completed tasks. Never store task choice references."""
    from . import conversation_tool_skill_choices as choices
    from .conversation_context import _task_version, options_for

    selected = fact["taskSources"]
    state = dict(route=fact["taskRoute"], limits=options_for(db, row).get("turnLimits", {}))
    current = choices._tasks(service, row, state, set(selected))
    owner = row["subject"]
    evidence, profiles = [], []
    for code, stamp in sorted(selected.items()):
        task = current[code]
        _check(digest(task) == stamp and task.get("binding_id"))
        profiles.append([task["skill_id"], task["version"], [task["profile"]]])
        tid = task["task_id"]
        evidence.append(digest(_task_version(db, tid)))
        for op in db.execute("""SELECT t.operation_id,o.capability_name,o.input_summary_json
                FROM task_operations t LEFT JOIN operations o ON o.operation_id=t.operation_id
                  AND o.user_subject=t.user_subject WHERE t.task_id=? AND t.user_subject=?
                ORDER BY t.operation_id""", (tid, owner)):
            # Complex task results need independent authority beyond the draft.
            _check(op[1] and op[1] != "oa.template.list")
            capability(service, owner, op[1], json.loads(op[2]), required)
            evidence.append(digest(list(op)))
    evidence.extend(_published(db, service, owner, profiles, fact["assignments"], required))
    return evidence


def _authority(db, service, row, token, fact, *, text_only=False):
    subject, key, source = row["subject"], fact["key"], fact["source"]
    required, evidence = set(), []
    if catalog.domain(key) == "authoring":
        binding = authoring._binding(service, subject, token, fact["host"], row)
        evidence.append(digest(binding["telegram_origin"]))
        if fact.get("taskSources"):
            evidence.extend(_task_sources(db, service, row, fact, required))
    if key in _PUBLISHED:
        evidence.extend(_published(db, service, subject, source["skills"], fact["assignments"], required))
    elif catalog.domain(key) == "operations":
        grant = (fact["revision"], fact["permissions"]) if text_only and row["state"] == "answered" else None
        evidence.extend(operations.history_authority(db, service, row, token, key, source, required,
                                                    text_grant=grant))
    elif catalog.domain(key) == "plans":
        evidence.extend(plans.history_authority(db, service, subject, token, key, source, required))
        if source.get("counts"):
            from .conversation_tool_store import _same_principal_generation
            _check(fact["oa"] and _same_principal_generation(service, subject, token, "oa", fact["oa"]))
        if source.get("log"):
            _assignments(db, service, subject, fact["assignments"], {"oa-work-log": {"fill"}})
    else:
        evidence.extend(authoring.history_authority(db, service, subject, key, source))
    return sorted(required), digest(evidence)


def remember(service, row, state, token, key, args, output, start, *, wire_args=None):
    """Capture successful reads only. An unprovable call invalidates the full proof."""
    try:
        fact = dict(start, key=key, input=digest([key, args if wire_args is None else wire_args]), result=digest(output),
                    source=_select(state, key, args, output))
        if key == plans.GET and not fact["source"]["counts"]:
            del fact["oa"]
        if catalog.domain(key) == "authoring":
            fact["host"] = state["binding"]
        if key == authoring.LIST:
            result = output["result"]
            items = [result["source"]] if "source" in result else result.get("sources", [])
            if items:
                _check(not state.get("limits", {}).get("noHistory"))
                tasks = [state["private"]["taskChoices"][item["taskRef"]] for item in items]
                fact["taskRoute"] = {"autonomy": state["route"]["autonomy"]}
                fact["taskSources"] = {t["code"]: digest(t) for t in tasks}
                _check(len(fact["taskSources"]) == len(items))
        with service.workspace._connect() as db:
            db.execute("BEGIN")
            fact["required"], fact["evidence"] = _authority(db, service, row, token, fact)
        state["private"].setdefault("historyCatalog", []).append(fact)
    except _ERRORS:
        # This optional proof never changes a live tool result.
        return


def _ledger(db, row):
    return [call for call in db.execute("""SELECT name,input_hash,result_hash,state,call_id
            FROM conversation_tool_calls WHERE turn=? ORDER BY step,ordinal""", (row["id"],))
            if handles(call[0])]


def freeze(db, service, row, state, token):
    facts = state["private"].get("historyCatalog", [])
    calls = _ledger(db, row)
    if len(facts) != len(calls):
        return
    frozen = [dict(f, call=c[4]) for f, c in zip(facts, calls, strict=True)]
    if permitted(db, service, row, token, frozen):
        return frozen


def permitted(db, service, row, token, facts, *, text_only=False):
    from .conversation_tool_revalidation import continuous
    try:
        subject = row["subject"]
        grant = service.user_grants.get(subject) if facts else None
        for call, fact in zip(_ledger(db, row), facts, strict=True):
            _check(tuple(call) == (fact["key"], fact["input"], fact["result"], "done", fact["call"]))
            required, stamp = _authority(db, service, row, token, fact, text_only=text_only)
            _check(stamp == fact["evidence"] and required == fact["required"])
            _check(continuous(db, subject, grant, fact["revision"], fact["permissions"], required))
        return True
    except _ERRORS:
        return False
