"""Task-owned Workspace credentials and recovery of one recorded, read-only OA request."""

import logging
import threading

from agentbridge.core.endpoint_instances import endpoint_instances
from agentbridge.core.tasks import TaskIntegrityError
from agentbridge.core.task_state_rules import ACTIVE_TASK_STATUSES

META = "io.agentbridge/workspace-oa-login"
PENDING = "oa.workflow.pending.list"


def check_origin(service, subject, task_id, pin):
    host, instance, endpoint_id = pin["hostType"], pin["hostInstanceId"], pin["endpointId"]
    if host not in {"pi", "nanobot"} or not endpoint_id:
        raise PermissionError("Expected a private Workspace host")
    registration = service.require_host_registration(user_subject=subject, agent_host=host,
        host_instance_id=instance, host_version=pin["hostVersion"], minimum_level="L3")
    context = service.validate_host_call_context(user_subject=subject, registration=registration,
        task_id=task_id, endpoint_id=endpoint_id, expected_lease_version=int(pin["coordinatorLeaseVersion"]),
        require_coordinator_lease=True)
    task, endpoint = context["task"], context["endpoint"]
    with service.tasks._connect() as db:
        scope = endpoint_instances(db, subject).get(endpoint_id)
    if (scope != (host, instance) or endpoint["client_type"] != "web"
            or task["origin_endpoint_id"] != endpoint_id or task["host_task_key"] != pin["hostRunId"]
            or task["active_conversation_ref"] != endpoint["conversation_ref"]):
        raise PermissionError("The original Workspace run is unavailable")
    return task


def saved_read(service, task, identity, context, arguments):
    """Answer a redelivered read from its task before an old LOGIN_REQUIRED operation could reopen it."""
    interaction_id = task["current_interaction_id"]
    if not interaction_id:
        return None
    subject = identity["user_subject"]
    record = service.interactions.get(interaction_id, user_subject=subject)
    pin = record["resume_spec"].get("workspaceLogin")
    if not pin:
        return None
    if (not pin["operationId"] or pin["tokenId"] != identity["token_id"]
            or any(pin[key] != context[key] for key in ("hostType", "hostInstanceId", "endpointId", "hostRunId"))
            or service.operations.get(pin["operationId"])["input_summary"] != arguments):
        raise PermissionError("The original Workspace login belongs to another request")
    if task["status"] == "waiting_user":
        return {"status":"requires_user_action", "workspaceLogin":"waiting", "taskId":task["task_id"]}
    return {"status":task["status"], "taskId":task["task_id"], "message":"请在原任务查看本次待办查询的进度和结果。"}


def start(service, identity, task_id, context, card_base_url, ttl=300, *, operation_id=None):
    if not task_id or not context.get("coordinatorLeaseVersion"):
        raise PermissionError("Workspace login requires the original task and lease")
    subject = identity["user_subject"]
    pin = {key: context[key] for key in ("hostType", "hostInstanceId", "hostVersion", "endpointId",
                                         "hostRunId", "coordinatorLeaseVersion")}
    pin.update(tokenId=identity["token_id"], operationId=operation_id)
    with service._task_call_lock(task_id):
        task = check_origin(service, subject, task_id, pin)
        if (task["status"] not in ACTIVE_TASK_STATUSES or task["current_operation_id"] != operation_id
                or service.task_plans.get_for_task(parent_task_id=task_id, user_subject=subject)
                or service.tasks.get_batch_for_task(parent_task_id=task_id, user_subject=subject)):
            raise PermissionError("The original task changed before login")
        original = service.operations.get(operation_id) if operation_id else None
        if original and (original["user_subject"] != subject or original["capability_name"] != PENDING
                or original["status"] != "requires_user_action" or original["error"]["code"] != "LOGIN_REQUIRED"):
            raise PermissionError("The original OA read does not require login")
        if task["current_interaction_id"]:
            prior = service.interactions.get(task["current_interaction_id"], user_subject=subject)
            if prior["resume_spec"].get("workspaceLogin") != pin:
                raise PermissionError("The original task has another interaction")
            return {"status": "requires_user_action", "workspaceLogin": "waiting", "taskId": task_id}
        try:
            login = service.start_login(user_subject=subject, expected_principal_ref=None, task_id=task_id,
                                        card_base_url=card_base_url, ttl_seconds=ttl, workspace_login=pin)
        except ValueError:
            login = {}  # No usable login configuration for this original user/system.

        if login.get("interaction"):
            return {"status": "requires_user_action", "workspaceLogin": "waiting", "taskId": task_id}
        if login.get("status") != "succeeded":
            message = "暂时无法核实本人 OA 登录，请稍后重新发起登录。"
            service.fail_host_task(user_subject=subject, task_id=task_id, error_code="OA_LOGIN_UNAVAILABLE",
                                   message=message, causation_ref=pin["hostRunId"])
            return {"status": "failed", "taskId": task_id, "error": {"code": "OA_LOGIN_UNAVAILABLE", "message": message}}
        if original:
            # The same user can finish logging in on a second host during this request.
            return service.invoke(user_subject=subject, capability_name=PENDING, arguments=original["input_summary"],
                idempotency_key=f"workspace-session-ready:{operation_id}", task_id=task_id, host_type=pin["hostType"],
                host_instance_id=pin["hostInstanceId"], origin_endpoint_id=pin["endpointId"], host_run_id=pin["hostRunId"])
        service.tasks.complete_task(user_subject=subject, task_id=task_id, reason="verified_oa_login",
                                    causation_ref=pin["hostRunId"])
        return {"status": "succeeded", "workspaceLogin": "active", "taskId": task_id}


def reconcile(service, identities):
    # Pending challenges need no work until their authoritative state changes or they expire.
    with service.tasks._connect() as db:
        rows = db.execute("""SELECT t.user_subject, t.task_id, i.interaction_id
            FROM agent_tasks t JOIN interactions i ON i.interaction_id=t.current_interaction_id
            JOIN auth_challenges c ON c.challenge_id=json_extract(i.resume_json,'$.challengeId')
                AND c.user_subject=i.user_subject AND c.session_id=i.session_id AND c.system_id=i.system_id
            WHERE t.status IN ('waiting_user','active','running') AND i.user_subject=t.user_subject
                AND (i.system_id='oa' OR json_type(i.resume_json,'$.workspaceLogin.sharedTurn')='text')
                AND i.interaction_type='credential'
                AND json_type(i.resume_json,'$.workspaceLogin')='object'
                AND (c.state NOT IN ('pending','processing') OR julianday(c.expires_at)<=julianday('now'))
            ORDER BY c.updated_at, t.task_id""").fetchall()
    for subject, task_id, interaction_id in rows:
        try:
            with service._task_call_lock(task_id):
                card = service.get_interaction(user_subject=subject, interaction_id=interaction_id)["interaction"]
                if card["state"] != "completed":
                    continue
                record = service.interactions.get(interaction_id, user_subject=subject)
                pin = record["resume_spec"].get("workspaceLogin")
                if pin.get("sharedTurn"):
                    from . import conversation_login
                    try:
                        conversation_login.resume(service, subject, task_id, record, pin)
                    except ValueError as exc:
                        raise PermissionError("Original shared query no longer valid") from exc
                    continue
                if not pin["operationId"]:
                    continue  # get_interaction already observed the login-only task.
                identity = identities.resolve_client(pin["tokenId"], required_scopes={"oa:read"})
                if identity["user_subject"] != subject:
                    raise PermissionError("OA read owner changed")
                if pin["hostType"] == "pi":
                    service.require_pi_identity(identity, {"agentHost":"pi", "hostInstanceId":pin["hostInstanceId"],
                                                           "hostVersion":pin["hostVersion"]})
                session = service.sessions.find(user_subject=subject, system_id="oa")
                challenge = service.challenges.get(record["resume_spec"]["challengeId"])
                principal = challenge["expected_principal_ref"]
                if (not session or session["session_id"] != record["session_id"] or session["state"] != "active"
                        or not principal or session["downstream_principal_ref"] != principal
                        or session["expected_principal_ref"] != principal):
                    raise PermissionError("The original OA session changed")
                task = check_origin(service, subject, task_id, pin)
                if task["status"] not in ACTIVE_TASK_STATUSES or task["current_interaction_id"] != interaction_id:
                    continue
                original = service.tasks.operation_before_interaction(task_id=task_id, user_subject=subject,
                                                                      interaction_id=interaction_id)
                if not original or original["operation_id"] != pin["operationId"]:
                    raise PermissionError("OA read no longer matches")
                service.validate_skill_task(subject, task_id)
                service._resume_login_read(user_subject=subject, record=record)
        except (PermissionError, KeyError, TaskIntegrityError):
            service.fail_host_task(user_subject=subject, task_id=task_id, error_code="OA_LOGIN_READ_UNAVAILABLE",
                                   message="原查询的身份或权限已变化，请重新发起查询。", causation_ref=interaction_id)
        except Exception as exc:
            logging.getLogger(__name__).warning("Workspace login observation deferred (%s)", type(exc).__name__)
    try:
        from . import conversation_login
        conversation_login.reconcile_native_actions(service)
    except Exception as exc:
        logging.getLogger(__name__).warning("Native login action reconciliation deferred (%s)", type(exc).__name__)
    try:
        from . import conversation_oa_pages
        conversation_oa_pages.recover(service)
    except Exception as exc:
        logging.getLogger(__name__).warning("OA read reconciliation deferred (%s)", type(exc).__name__)


def observe_until_stopped(service, identities, stop: threading.Event):
    while not stop.is_set():
        try:
            reconcile(service, identities)
        except Exception as exc:
            logging.getLogger(__name__).warning("Workspace login observations deferred (%s)", type(exc).__name__)
        stop.wait(2)
