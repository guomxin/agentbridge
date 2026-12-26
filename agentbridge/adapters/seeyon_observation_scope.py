"""Optional, per-execution OA diagnostics. Never dispatch an action here."""

from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlparse


_events: ContextVar[list[str] | None] = ContextVar("oa_observation", default=None)
_PHASES = frozenset({
    "draft_save", "affair_lock_check", "template_check", "cap4_form_save",
    "workflow_send", "workflow_revoke", "revoke_check",
    "approval_finish", "workflow_preprocessing", "html_lock", "html_flow", "html_form",
    "html_end", "html_event",
})


def enabled() -> bool:
    return _events.get() is not None


def emit(phase: str) -> None:
    events = _events.get()
    if events is not None and len(events) < 24 and isinstance(phase, str) and phase in _PHASES:
        events.append(phase)


def pending_signals(entry, *, matched, url, target):
    """Return only bound signals. Callbacks may run outside the caller's Context."""
    if not target or entry["status"] != 200:
        return ()
    parsed = urlparse(url)
    if (parsed.scheme, parsed.netloc) != target[:2] or parsed.params or parsed.fragment:
        return ()
    phase = entry["phase"]
    checks = entry.get("html_checks") or {}
    if matched:
        if (all(checks.get(key) is True for key in ("same_workflow_node", "expected_domains",
                "empty_auxiliary_domains", "agree_pair", "node_condition_present"))
                and type(checks.get("workflow_last")) is bool and type(checks.get("current_node_last")) is bool):
            return ("html_form", "html_end") if checks["workflow_last"] else ("html_form",)
        return ("approval_finish",)
    if phase == "cap4_form_save" and parsed.path == "/seeyon/rest/cap4/form/saveOrUpdate":
        return (phase,) if entry.get("business_status") == "form_save_accepted" else ()
    if phase == "affair_lock_check":
        if checks.get("approve_policy") is True and checks.get("empty_form_flag") is True:
            return ("html_lock",)
        return (phase,)
    if phase == "workflow_preprocessing":
        if checks.get("node_identified") is True and checks.get("no_popup_requested") is True:
            return ("html_flow",)
        return (phase,)
    if (phase == "workflow_before_event" and checks.get("before_process_finished") is True
            and checks.get("same_activity") is True):
        return ("html_event",)
    return ()


@contextmanager
def collecting(active: bool):
    events: list[str] = []
    token = _events.set(events if active else None)
    try:
        yield events
    finally:
        _events.reset(token)
