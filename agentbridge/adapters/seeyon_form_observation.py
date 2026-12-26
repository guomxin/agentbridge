"""Optional transport observations for authorized OA form actions.

Only fixed phase names leave the observer. A matching HTTP response does not
establish the business result, which still requires the normal readback.
"""
from contextlib import contextmanager, suppress
import json
from urllib.parse import parse_qs, urlsplit
from weakref import WeakKeyDictionary

from agentbridge.adapters import seeyon_observation_scope as scope


_COLLABORATION = "/seeyon/collaboration/collaboration.do"
_CHECKS = ("checkUserSecretLevel", "checkIsCanRepeal", "checkAffairValid")
_SEND_CHECKS = {
    "checkAffairAndLock4NewColJson": "affair_lock_check",
    "checkTemplate": "template_check",
}


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Ambiguous OA form data")
    return obj


def _rpc_phase(action, query, request, target):
    if query.get("method") != ["ajaxAction"] or "managerMethod" in query or "arguments" in query:
        return None
    media = [value.split(";", 1)[0].strip().lower() for key, value in getattr(request, "headers", {}).items()
             if key.lower() == "content-type"]
    if media and media != ["application/x-www-form-urlencoded"]:
        return None
    body = request.post_data
    if not isinstance(body, str) or len(body) > 65536:
        return None
    form = parse_qs(body, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=32)
    managers = query.get("managerName", []) + form.get("managerName", [])
    if "method" in form or len(managers) != 1 or len(form.get("managerMethod", [])) != 1:
        return None
    manager, method = managers[0], form["managerMethod"][0]
    if action == "send":
        return _SEND_CHECKS.get(method) if manager == "colManager" else None
    if not target or len(form.get("arguments", [])) != 1:
        return None
    affair, summary = target["affair_id"], target["summary_id"]
    if not all(isinstance(key, str) and key for key in (affair, summary)):
        return None
    if action == "check":
        argument = {
            ("secretAjaxManager", _CHECKS[0]): summary,
            ("colManager", _CHECKS[1]): {"summaryId": summary},
            ("portalAffairManager", _CHECKS[2]): affair,
        }.get((manager, method))
        if argument is not None and json.loads(form["arguments"][0], object_pairs_hook=_unique) == [argument]:
            return method
    elif action == "revoke" and (manager, method) == ("colManager", "transRepal"):
        args = json.loads(form["arguments"][0], object_pairs_hook=_unique)
        if (isinstance(args, list) and len(args) == 1 and isinstance(args[0], dict)
                and set(args[0]) == {"repealComment", "summaryId", "affairId", "isWFTrace"}
                and args[0]["summaryId"] == summary and args[0]["affairId"] == affair):
            return "workflow_revoke"
    return None


def _phase(action, origin, request, target):
    if request.method != "POST":
        return None
    url = urlsplit(request.url)
    if (url.scheme, url.netloc) != origin or url.fragment:
        return None
    query = parse_qs(url.query, keep_blank_values=True, strict_parsing=True, max_num_fields=32)
    if url.path == _COLLABORATION:
        if action == "draft" and query.get("method") == ["saveDraft"]:
            return "draft_save"
        if action == "send" and query.get("method") == ["send"]:
            return "workflow_send"
    if action == "send" and url.path == "/seeyon/rest/cap4/form/saveOrUpdate":
        return "cap4_form_save"
    if action in {"send", "check", "revoke"} and url.path == "/seeyon/ajax.do":
        return _rpc_phase(action, query, request, target)
    return None


@contextmanager
def observe_form(adapter, page, action, *, target=None):
    """Pair same-page requests and responses inside this one action window."""
    if not scope.enabled():
        yield
        return
    pending = WeakKeyDictionary()
    events = []
    listeners = []

    def started(request):
        with suppress(Exception):
            if len(pending) + len(events) < 24 and (phase := _phase(action, origin, request, target)):
                pending[request] = phase

    def completed(response):
        with suppress(Exception):
            request = response.request
            phase = pending.pop(request, None)
            if phase and type(response.status) is int and response.status == 200 and response.url == request.url:
                events.append(phase)

    # Optional observers must never change dispatch, validation or cleanup.
    with suppress(Exception):
        trusted, current = urlsplit(adapter.origin), urlsplit(page.url)
        origin = (trusted.scheme, trusted.netloc)
        if (trusted.scheme in {"http", "https"} and trusted.hostname and trusted.username is None
                and origin == (current.scheme, current.netloc) and callable(page.remove_listener)):
            for event, handler in (("request", started), ("response", completed)):
                page.on(event, handler)
                listeners.append((event, handler))
    try:
        yield
    finally:
        for event, handler in listeners:
            with suppress(Exception):
                page.remove_listener(event, handler)
        # Browser callbacks can run in a different context from the caller.
        # Publish on the original stack and only after a complete check chain.
        if action == "check":
            events = ["revoke_check"] if tuple(events) == _CHECKS else []
        for phase in events:
            with suppress(Exception):
                scope.emit(phase)
