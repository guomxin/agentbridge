"""Receive public plan-admission v1 receipts without a central implementation dependency.

Keep independent host copies interoperable through the public protocol vectors in
tests/fixtures/plan_admission_receipts.json. Transport errors/private envelopes
remain the caller's responsibility and can never authorize a retry.
"""

SCHEMA = "agentbridge.plan-admission.v1"


def admission_rejection(payload, *, task_id, idempotency_key):
    """Only an exact, task-bound pre-acceptance receipt permits correction."""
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
