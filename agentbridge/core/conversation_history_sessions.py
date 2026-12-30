"""Authority for displayed session notices. A login prompt never attests to a business read."""
import sqlite3

from . import conversation_tool_catalog as catalog, conversation_tool_store as store
from . import conversation_tool_resources as resources, conversation_tasks as tasks
from .conversation_login import SYSTEMS
from .user_grants import PERMISSIONS


def _system_call(key):
    return catalog.domain(key) in SYSTEMS and key.endswith(("_session_status", "_session_login"))


def _anchor(session):
    if session is None:
        return None
    if (session["state"] not in ("active", "awaiting_login", "expired", "new")
            or not session["session_id"] or not session["expected_principal_ref"]
            or session.get("downstream_principal_ref") not in (None, session["expected_principal_ref"])):
        raise PermissionError
    return catalog.digest([session["session_id"], session["expected_principal_ref"],
                           session["state"], session["authority_generation"]])


def capture(service, row, token, state, call, output):
    """Capture per-call results during settlement, including automatic login from an ordinary read."""
    key, status = call["key"], output.get("status")
    domain = catalog.domain(key)
    if domain not in SYSTEMS or not (_system_call(key) or status == "login_required"):
        return
    cid = catalog.digest(call["callId"])
    facts = state["private"].setdefault("sessionReads", {})
    facts[cid] = None
    try:
        if status not in {"active", "unavailable", "login_required", "login_card_prepared"}:
            return
        if set(output) - {"status", "system", "message", "nextStep", "loginCardPrepared", "cardPrepared", "reused"}:
            return  # not a pure session notice
        if output.get("system", domain) != domain:
            return
        subject = row["subject"]
        grant = service.user_grants.get(subject)
        if not grant:
            return
        service.user_grants.require_tool(subject, key, call["args"])
        scopes = {domain + ":read"}
        if key.startswith("oa_addressbook_"):
            scopes = {"oa:read:addressbook"}
            if output.get("loginCardPrepared"):
                scopes.add("oa:read")
        tasks._authorize(service, subject, token, scopes)
        permissions = ["any:" + "|".join(sorted(p for p in PERMISSIONS if p.startswith(domain + ".")))]
        if not _system_call(key):
            extra = resources._snapshot_permissions(key, call["args"], grant, state["private"].get("templateAccess"))
            if not extra:
                return
            permissions.extend(extra)
        if status == "active":
            anchor = resources._generation(service, subject, token, domain)
            if not anchor:
                return
        else:
            anchor = _anchor(service.sessions.find(user_subject=subject, system_id=domain))
        facts[cid] = dict(key=key, result=catalog.digest(output), status=status, scopes=sorted(scopes),
                          revision=grant["revision"], grant=catalog.digest(grant["permissions"]),
                          permissions=permissions, anchor=anchor)
    except (KeyError, PermissionError, ValueError, sqlite3.Error):
        return


def permitted(db, service, row, token, facts):
    from .conversation_tool_revalidation import continuous
    subject = row["subject"]
    grant = service.user_grants.get(subject)
    for fact in facts:
        domain = catalog.domain(fact["key"])
        tasks._authorize(service, subject, token, set(fact["scopes"]))
        if not continuous(db, subject, grant, fact["revision"], fact["grant"], fact["permissions"]):
            return False
        anchor = fact["anchor"]
        if fact["status"] == "active":
            if (resources._generation(service, subject, token, domain) != anchor
                    and not store._same_principal_generation(service, subject, token, domain, anchor)):
                return False
        elif _anchor(service.sessions.find(user_subject=subject, system_id=domain)) != anchor:
            # A notice from an as-yet unverified account may follow the same
            # account's first login. It cannot renew any session or query.
            if not anchor or not store._session_history_matches(
                    service, subject, domain,
                    lambda sid, status, expected, principal, gen:
                        catalog.digest([sid, expected, status, gen]) == anchor):
                return False
    return True


def freeze(db, service, row, state, token):
    saved = state["private"].get("sessionReads", {})
    facts = []
    for cid, key, result in db.execute("""SELECT call_id,name,result_hash FROM conversation_tool_calls
                                         WHERE turn=?""", (row["id"],)):
        if cid in saved or _system_call(key):
            item = saved.get(cid)
            if not item or item["key"] != key or item["result"] != result:
                return
            facts.append(item)
    if len(facts) == len(saved) and (not facts or permitted(db, service, row, token, facts)):
        return facts
