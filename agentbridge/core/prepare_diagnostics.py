"""Content-free error codes for the host-private fixed preparation command."""
import sqlite3


PREPARE_ERROR_META = "io.agentbridge/prepare-error-code"
_PREPARE_CODES = frozenset({
    "CENTRAL_PREPARE_ERROR", "PREPARE_REJECTED",
    "ACTION_COMMAND_INVALID", "ACTION_COMMAND_NOT_PENDING", "ACTION_ENDPOINT_INVALID",
    "ACTION_IDENTITY_CHANGED", "ACTION_LOGIN_UNAVAILABLE", "ACTION_PERMISSION_DENIED",
    "ACTION_SKILL_BINDING_INVALID", "ACTION_SKILL_CHANGED", "ACTION_SOURCE_CHANGED",
    "ACTION_SOURCE_EXPIRED", "ACTION_SOURCE_INCOMPLETE", "ACTION_SOURCE_INVALID",
    "ACTION_SOURCE_NOT_COMPLETE", "ACTION_SOURCE_NOT_FOUND", "BATCH_REMAINING_SELECTION_INVALID",
    "BATCH_LIMIT_EXCEEDED", "BATCH_REMAINING_IDENTITY_CHANGED", "BATCH_REMAINING_UNAVAILABLE",
    "BATCH_SELECTION_MISMATCH", "BATCH_SOURCE_INCOMPLETE", "BATCH_SOURCE_INVALID",
    "BATCH_TARGET_UNAVAILABLE", "BATCH_UNSUPPORTED_ITEMS",
})


def is_prepare_error_code(code):
    return isinstance(code, str) and (code in _PREPARE_CODES or (
        code.startswith("SQLITE_") and isinstance(getattr(sqlite3, code, None), int)))


def prepare_exception_code(exc):
    from agentbridge.core.actionable_results import ActionableResultError
    from agentbridge.core.tasks import TaskIntegrityError
    from agentbridge.workspace.stores import WorkspaceLinkError

    if isinstance(exc, sqlite3.Error):
        name = getattr(exc, "sqlite_errorname", None)
        return name if is_prepare_error_code(name) else "SQLITE_ERROR"
    if isinstance(exc, ActionableResultError) and isinstance(exc.code, str) and exc.code in _PREPARE_CODES:
        return exc.code
    if isinstance(exc, (ValueError, PermissionError, KeyError, TaskIntegrityError, WorkspaceLinkError)):
        return "PREPARE_REJECTED"
    return "CENTRAL_PREPARE_ERROR"
