"""Explicit pre-persistence rejection, bound to one host task and admission key."""

SCHEMA = "agentbridge.plan-admission.v1"


def rejected_admission(task_id, idempotency_key, error):
    return {"status": "rejected", "error": error,
            "admission": {"schemaVersion": SCHEMA, "status": "not_accepted",
                          "taskId": task_id, "idempotencyKey": idempotency_key}}


def admission_rejection(payload, *, task_id, idempotency_key):
    """No text/error/absence heuristic can grant a retry after uncertain execution."""
    if not isinstance(payload, dict) or set(payload) != {"status", "error", "admission"}:
        return None
    expected = {"schemaVersion": SCHEMA, "status": "not_accepted",
                "taskId": task_id, "idempotencyKey": idempotency_key}
    error = payload.get("error")
    if (payload.get("status") != "rejected" or payload.get("admission") != expected
            or not task_id or not idempotency_key or not isinstance(error, dict)
            or not set(error) <= {"code", "message", "stepKey"}
            or not isinstance(error.get("code"), str) or not error["code"].startswith("PLAN_")
            or not isinstance(error.get("message"), str) or len(error["message"]) > 2000
            or "stepKey" in error and (not isinstance(error["stepKey"], str) or len(error["stepKey"]) > 160)):
        return None
    return {"status": "rejected", "planAccepted": False, "retryAllowed": True, "error": error}
