"""Trusted field preparation and single-use authorized write execution."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from sqlite3 import Connection
from typing import Callable, Protocol

import hashlib

import json

from agentbridge.adapters.seeyon_pending_batch import PENDING_BATCH_PREPARE_CAPABILITY

from agentbridge.adapters.base import AdapterBusinessRuleRejected

from agentbridge.adapters.seeyon_submit_phases import SeeyonBusinessValidationRequired

from agentbridge.admin.stores import GovernancePolicyDenied, GovernancePolicyStore
from agentbridge.core.capability import CapabilityRegistry

from agentbridge.core.capability_runtime import (
    CapabilityRejected,
    CapabilityContext,
    OutcomeUnknown,
    RequiresUserAction,
)

from agentbridge.core.write_catalog import resolve_write_function
from agentbridge.core.business_draft_profiles import BY_PREPARE, profile_for_definition

from agentbridge.core.field_submissions import (
    FieldSubmissionAccessDenied,
    FieldSubmissionIntegrityError,
    FieldSubmissionNotFound,
    FieldSubmissionStateError,
    FieldSubmissionStore,
)

from agentbridge.core.task_plan_validation import PlanValidationError
from agentbridge.core.task_plans import TaskPlanStore
from agentbridge.core.tasks import TaskHubStore
from agentbridge.core.user_grants import UserGrants

from agentbridge.core.write_authorizations import (
    WriteAuthorizationAccessDenied,
    WriteAuthorizationNotFound,
    WriteAuthorizationStateError,
    WriteAuthorizationStore,
)

TRUSTED_WRITE_INTERACTION_TTL_SECONDS = 1800


class PendingBatchDefinition(Protocol):
    def __call__(
        self, *, task_id: str, user_subject: str, arguments: dict,
    ) -> dict: ...


@dataclass(frozen=True)
class ControlledWriteDependencies:
    """Existing stores and narrow callbacks; construction performs no I/O.

    The skill guard must use the connection supplied by authorization consumption.
    Neither it nor plan validation may move that guard outside the transaction.
    """

    registry: CapabilityRegistry
    tasks: TaskHubStore
    field_submissions: FieldSubmissionStore
    write_authorizations: WriteAuthorizationStore
    user_grants: UserGrants
    task_plans: TaskPlanStore
    governance_policies: GovernancePolicyStore
    trusted_card_base_url: str
    business_input_interaction: Callable[[dict], dict]
    execution_authorization_interaction: Callable[[dict], dict]
    pending_batch_definition: PendingBatchDefinition
    guard_skill_authorization: Callable[[Connection, str, str], None]
    validate_task_plan_execution: Callable[[dict], None]
    business_draft_source_context: Callable[[str, str, str], dict] | None = None
    business_draft_successor: Callable[[str, str, str | None], dict | None] | None = None
    guard_pending_preparation: Callable[..., None] | None = None
    guard_pending_recovery: Callable[..., None] | None = None


class ControlledWriteExecutor:
    """Execute trusted writes using explicitly supplied collaborators."""

    def __init__(self, dependencies: ControlledWriteDependencies) -> None:
        self._dependencies = dependencies

    def prepare_preview(
        self,
        *,
        context: CapabilityContext,
        session: dict,
        adapter: object,
        worker: object,
        arguments: dict,
        field_submission: dict | None,
        definition: dict,
    ) -> dict:
        prepare_function = resolve_write_function(str(definition["prepare_function"]))
        if not callable(prepare_function):
            raise RuntimeError("trusted write prepare function is unavailable")
        self.assert_write_allowed(context=context, system_id=session["system_id"])
        if self._dependencies.guard_pending_preparation:
            self._dependencies.guard_pending_preparation(
                context=context, session=session, arguments=arguments, definition=definition,
                adapter=adapter, worker=worker,
            )
        prepared = prepare_function(adapter, worker, arguments)
        review_changed = False
        if field_submission is not None:
            expected_review_fingerprint = str(
                field_submission.get("form_schema", {}).get(
                    "_agentbridge_review_fingerprint"
                )
                or ""
            ).strip()
            actual_review_fingerprint = str(
                prepared.get("plan", {}).get("target", {}).get(
                    "review_fingerprint"
                )
                or ""
            ).strip()
            review_changed = bool(
                expected_review_fingerprint
                and actual_review_fingerprint
                and expected_review_fingerprint != actual_review_fingerprint
            )
        if field_submission is None:
            resume_arguments = {
                name: arguments[name]
                for name in definition.get("context_fields") or ()
                if name in arguments
            }
            if len(resume_arguments) != len(definition.get("context_fields") or ()):
                raise ValueError("trusted write is missing its target context")
        else:
            resume_arguments = dict(
                field_submission.get("form_schema", {}).get(
                    "_agentbridge_resume_arguments"
                )
                or {}
            )
        plan = {
            **prepared["plan"],
            "user_subject": session["user_subject"],
            "prepare_capability": context.spec.name,
            "resume_arguments": resume_arguments,
            "session_binding": {
                "session_id": session["session_id"],
                "expected_principal_ref": session.get("expected_principal_ref"),
                "downstream_principal_ref": session.get("downstream_principal_ref"),
                "last_verified_at": session.get("last_verified_at"),
            },
        }
        summary = {
            **prepared["summary"],
            "system": (definition.get("field_schema") or {}).get("system")
            or prepared["summary"].get("system")
            or session["system_id"],
            "principal": session.get("downstream_principal_ref")
            or session.get("expected_principal_ref")
            or session["user_subject"],
        }
        if review_changed:
            summary["fields"] = [
                {
                    "label": "详情变化",
                    "value": "填写意见后单据内容发生变化，请按当前详情重新核对本次授权。",
                },
                *list(summary.get("fields") or []),
            ]
            summary["authorization_notice"] = (
                "单据内容在填写意见后发生变化；本授权卡展示并绑定最新详情。"
                "请重新核对后再决定是否授权。"
            )
        if context.spec.name == PENDING_BATCH_PREPARE_CAPABILITY:
            batch = self._dependencies.tasks.get_batch_for_task(
                parent_task_id=context.task_id, user_subject=session["user_subject"],
            )
            summary["title"] = f"{summary['title']}（第 {batch['current_ordinal']}/{batch['total_count']} 条）"
        return {"plan": plan, "summary": summary, "review_changed": review_changed}

    def prepare(
        self, *, context: CapabilityContext, session: dict, adapter: object,
        worker: object, arguments: dict, field_submission: dict | None,
        definition: dict,
    ) -> dict:
        prepared = self.prepare_preview(context=context, session=session, adapter=adapter,
                                        worker=worker, arguments=arguments,
                                        field_submission=field_submission, definition=definition)
        plan, summary = prepared["plan"], prepared["summary"]
        resume_arguments = plan["resume_arguments"]
        commit_spec = self._dependencies.registry.get(str(definition["commit_capability"]))
        authorization = self._dependencies.write_authorizations.create(
            user_subject=session["user_subject"],
            system_id=session["system_id"],
            session_id=session["session_id"],
            capability_name=commit_spec.name,
            capability_version=commit_spec.version,
            prepare_operation_id=context.operation_id,
            supersession_key=(field_submission.get("supersession_key") if field_submission else None)
            or _trusted_write_supersession_key(
                resume_arguments, task_id=context.task_id,
                source_operation_id=context.operation_id,
            ),
            plan=plan,
            summary=summary,
            card_base_url=self._dependencies.trusted_card_base_url,
            ttl_seconds=TRUSTED_WRITE_INTERACTION_TTL_SECONDS,
        )
        interaction = self._dependencies.execution_authorization_interaction(authorization)
        if field_submission is not None:
            try:
                self._dependencies.field_submissions.consume(
                    field_submission["submission_id"],
                    user_subject=session["user_subject"],
                    system_id=session["system_id"],
                    session_id=session["session_id"],
                    capability_name=context.spec.name,
                    capability_version=context.spec.version,
                    consume_operation_id=context.operation_id,
                )
            except (
                FieldSubmissionAccessDenied,
                FieldSubmissionIntegrityError,
                FieldSubmissionStateError,
            ) as exc:
                raise ValueError(str(exc)) from exc
        raise RequiresUserAction(
            "WRITE_AUTHORIZATION_REQUIRED",
            str(definition["authorization_message"]),
            next_action={
                "type": "open_write_authorization_card",
                "interactionId": interaction["interactionId"],
                "authorizationId": authorization["authorization_id"],
                "cardUrl": authorization["card_url"],
                "planHash": authorization["plan_hash"],
                "expiresAt": authorization["expires_at"],
                "display": {
                    "title": summary.get("title"),
                    "effect": summary.get("effect"),
                    "fieldCount": len(summary.get("fields") or []),
                },
                "then": {
                    "capability": commit_spec.name,
                    "arguments": {"authorization_id": authorization["authorization_id"]},
                },
                "interaction": interaction,
            },
        )

    def resolve_field_input(
        self,
        *,
        context: CapabilityContext,
        session: dict,
        arguments: dict,
        definition: dict,
        form_schema: dict | None = None,
    ) -> tuple[dict, dict]:
        submission_id = str(arguments.get("input_submission_id") or "").strip()
        context_arguments = {
            name: arguments[name]
            for name in definition.get("context_fields") or ()
            if name in arguments
        }
        if len(context_arguments) != len(definition.get("context_fields") or ()):
            raise ValueError("trusted field input is missing its workflow target context")
        if not submission_id:
            selected_schema = (
                form_schema if form_schema is not None else definition["field_schema"]
            )
            submission_schema = {
                **_prefill_trusted_field_schema(selected_schema, arguments),
                "_agentbridge_resume_arguments": context_arguments,
            }
            profile = profile_for_definition(context.spec.name, definition)
            if context.task_id and profile and self._dependencies.business_draft_source_context is not None:
                submission_schema["_agentbridge_business_draft"] = "v1"
                submission_schema["_agentbridge_business_draft_profile"] = profile.marker
                submission_schema["notice"] = "请填写并核对办理内容；明确确认执行前不会向业务系统写入内容。"
                if profile.view_kind == "meeting_room":
                    # New time ranges may offer rooms absent from the source snapshot.
                    # The enhanced page binds choices itself; old hosts retain a name field.
                    submission_schema["fields"] = [
                        {"name": "room", "label": "会议室", "control": "text", "required": True, "max_length": 100}
                        if field["name"] == "room" else field for field in submission_schema["fields"]]
                submission_schema["_agentbridge_business_draft_context"] = self._dependencies.business_draft_source_context(
                    session["user_subject"], context.task_id, context.spec.name)
            submission = self._dependencies.field_submissions.create(
                user_subject=session["user_subject"],
                system_id=session["system_id"],
                session_id=session["session_id"],
                capability_name=context.spec.name,
                capability_version=context.spec.version,
                create_operation_id=context.operation_id,
                supersession_key=_trusted_write_supersession_key(
                    context_arguments, task_id=context.task_id,
                    source_operation_id=context.operation_id,
                ),
                form_schema=submission_schema,
                card_base_url=self._dependencies.trusted_card_base_url,
                ttl_seconds=TRUSTED_WRITE_INTERACTION_TTL_SECONDS,
            )
            raise self._field_input_required(submission, definition)
        try:
            submission = self._dependencies.field_submissions.get(submission_id, include_values=True)
        except (FieldSubmissionNotFound, FieldSubmissionIntegrityError) as exc:
            raise self._field_input_unavailable(
                "not_found",
                context.spec.name,
                context_arguments,
            ) from exc
        bindings_match = all(
            (
                submission["user_subject"] == session["user_subject"],
                submission["system_id"] == session["system_id"],
                submission["session_id"] == session["session_id"],
                submission["capability_name"] == context.spec.name,
                submission["capability_version"] == context.spec.version,
                submission.get("form_schema", {}).get("_agentbridge_resume_arguments")
                == context_arguments,
            )
        )
        if not bindings_match:
            raise self._field_input_unavailable(
                "binding_mismatch",
                context.spec.name,
                context_arguments,
            )
        draft_context = submission.get("form_schema", {}).get("_agentbridge_business_draft_context")
        if isinstance(draft_context, dict) and draft_context.get("taskId") != context.task_id:
            raise self._field_input_unavailable("task_binding_mismatch", context.spec.name, context_arguments)
        if self._dependencies.business_draft_successor is not None:
            continued = self._dependencies.business_draft_successor(submission_id, session["user_subject"], context.task_id)
            if continued is not None:
                raise RequiresUserAction("WRITE_AUTHORIZATION_RECORDED", "请继续原提交决定，不要重复准备或提交。",
                    next_action={"type": "resume_interaction", "interaction": continued["interaction"],
                                 "interactionId": continued["interaction"]["interactionId"]})
        if submission["state"] == "pending":
            raise self._field_input_required(submission, definition)
        if submission["state"] != "submitted" or not isinstance(submission.get("values"), dict):
            raise self._field_input_unavailable(
                submission["state"],
                context.spec.name,
                context_arguments,
            )
        return submission, {**context_arguments, **submission["values"]}

    def _field_input_required(self, submission: dict, definition: dict) -> RequiresUserAction:
        interaction = self._dependencies.business_input_interaction(submission)
        resume_arguments = {
            **dict(
                submission.get("form_schema", {}).get("_agentbridge_resume_arguments")
                or {}
            ),
            "input_submission_id": submission["submission_id"],
        }
        return RequiresUserAction(
            "FIELD_INPUT_REQUIRED",
            str(definition["field_message"]),
            next_action={
                "type": "open_field_input_card",
                "interactionId": interaction["interactionId"],
                "inputSubmissionId": submission["submission_id"],
                "cardUrl": submission["card_url"],
                "expiresAt": submission["expires_at"],
                "then": {
                    "capability": submission["capability_name"],
                    "arguments": resume_arguments,
                },
                "interaction": interaction,
            },
        )

    @staticmethod
    def _field_input_unavailable(
        state: str,
        prepare_capability: str,
        resume_arguments: dict,
    ) -> RequiresUserAction:
        return RequiresUserAction(
            "FIELD_INPUT_UNAVAILABLE",
            f"The trusted field submission is unavailable: {state}.",
            next_action={
                "type": "prepare_again",
                "capability": prepare_capability,
                "arguments": dict(resume_arguments),
            },
        )

    def commit(
        self,
        *,
        context: CapabilityContext,
        session: dict,
        adapter: object,
        worker: object,
        arguments: dict,
        prepare_capability: str,
        definition: dict,
    ) -> dict:
        authorization_id = str(arguments.get("authorization_id") or "").strip()
        if not authorization_id:
            raise ValueError("authorization_id is required")
        try:
            authorization = self._dependencies.write_authorizations.get(
                authorization_id,
                include_plan=True,
            )
        except WriteAuthorizationNotFound as exc:
            raise KeyError("write authorization not found") from exc
        if authorization["user_subject"] != session["user_subject"]:
            raise KeyError("write authorization not found")
        if authorization["state"] == "pending":
            interaction = self._dependencies.execution_authorization_interaction(authorization)
            raise RequiresUserAction(
                "WRITE_AUTHORIZATION_REQUIRED",
                "The trusted action card has not been approved.",
                next_action={
                    "type": "open_write_authorization_card",
                    "interactionId": interaction["interactionId"],
                    "authorizationId": authorization_id,
                    "cardUrl": authorization["card_url"],
                    "planHash": authorization["plan_hash"],
                    "expiresAt": authorization["expires_at"],
                    "interaction": interaction,
                },
            )
        plan = authorization["plan"]
        trusted_prepare_capability = str(
            plan.get("prepare_capability") or prepare_capability
        )
        if trusted_prepare_capability == PENDING_BATCH_PREPARE_CAPABILITY:
            batch_task_id = self._dependencies.tasks.task_id_for_operation(
                authorization["prepare_operation_id"], user_subject=session["user_subject"],
            )
            checked = self._dependencies.pending_batch_definition(
                task_id=batch_task_id, user_subject=session["user_subject"],
                arguments=plan.get("resume_arguments") or {},
            )
            if checked["commit_capability"] != context.spec.name:
                raise CapabilityRejected("BATCH_CAPABILITY_MISMATCH", "授权能力与冻结批次条目不一致。")
        if authorization["state"] != "approved":
            raise RequiresUserAction(
                "WRITE_AUTHORIZATION_UNAVAILABLE",
                f"The write authorization is {authorization['state']}.",
                next_action={
                    "type": "prepare_again",
                    "capability": trusted_prepare_capability,
                    "arguments": dict(plan.get("resume_arguments") or {}),
                },
            )
        if not self._trusted_write_session_binding_matches(plan, session):
            raise ValueError(
                "the downstream session changed after the write plan was authorized"
            )

        self.assert_write_allowed(context=context, system_id=session["system_id"])

        if session["system_id"] == "oa" and getattr(worker, "request_only", False) is True:
            # Check the live account only after checking the approved plan.
            # This probe is read-only and precedes any consumption or dispatch.
            from agentbridge.adapters.seeyon_read_transport import OaIdentityMismatch

            observed = adapter.probe_business_draft_session(worker).get("observed_principal_ref")
            if not observed:
                raise CapabilityRejected("OA_IDENTITY_UNAVAILABLE", "无法确认当前 OA 账号，尚未提交。")
            if observed != session.get("expected_principal_ref") or observed != session.get("downstream_principal_ref"):
                raise OaIdentityMismatch("OA portal identity differs from the approved session")

        boundary_entered = False

        def check_recovery_before_revalidation() -> None:
            if self._dependencies.guard_pending_recovery:
                self._dependencies.guard_pending_recovery(context=context, session=session,
                    adapter=adapter, worker=worker, plan=plan, authorization=authorization)

        def enter_commit_boundary() -> None:
            nonlocal boundary_entered
            from agentbridge.browser.read_budget import check_read_deadline
            self._dependencies.user_grants.require_capability(
                context.user_subject, context.spec.name, arguments
            )
            check_read_deadline()
            self._dependencies.write_authorizations.consume(
                authorization_id,
                user_subject=session["user_subject"],
                system_id=session["system_id"],
                session_id=session["session_id"],
                capability_name=context.spec.name,
                capability_version=context.spec.version,
                commit_operation_id=context.operation_id,
                before_consume=lambda connection: (self._dependencies.guard_skill_authorization(
                    connection, authorization_id, session["user_subject"]
                ), self._dependencies.task_plans.guard_authorization_consumption(
                    connection, authorization_id=authorization_id,
                    user_subject=session["user_subject"], operation_id=context.operation_id,
                    validate=self._dependencies.validate_task_plan_execution,
                ), self._dependencies.guard_pending_recovery(context=context, session=session,
                    plan=plan, authorization=authorization, connection=connection) if self._dependencies.guard_pending_recovery else None,
                    check_read_deadline()),
            )
            boundary_entered = True

        # Shared OA pending execution calls this before its final material,
        # identity and readiness checks. Consumption itself only rechecks the
        # immutable permit/session binding inside its transaction.
        enter_commit_boundary.before_pending_revalidation = check_recovery_before_revalidation
        observed_pending_phases = set()
        def observe_pending_phase(phase: str, reason: str | None = None) -> None:
            from agentbridge.core.business_execution_progress import PENDING_PHASES, record_pending_phase
            if phase not in PENDING_PHASES or phase in observed_pending_phases:
                return
            observed_pending_phases.add(phase)
            record_pending_phase(self._dependencies.tasks, context=context, authorization=authorization,
                                 phase=phase, reason=reason)
        enter_commit_boundary.observe_pending_phase = observe_pending_phase

        commit_function = resolve_write_function(str(definition["commit_function"]))
        if not callable(commit_function):
            raise RuntimeError("trusted write commit function is unavailable")
        try:
            from agentbridge.adapters.seeyon_observation_scope import collecting
            from agentbridge.core.oa_observation_progress import attach, should_observe
            observing = should_observe(self._dependencies.write_authorizations, context.user_subject, context.spec.name)
            with collecting(observing) as phases:
                result = commit_function(adapter, worker, plan, enter_commit_boundary=enter_commit_boundary)
            if observing and boundary_entered:
                return attach(result, context.spec.name, phases)
            return result
        except SeeyonBusinessValidationRequired as exc:
            validation = exc.validation
            continued_plan = deepcopy(plan)
            existing_validations = continued_plan.get("business_validation_overrides")
            if not isinstance(existing_validations, list):
                legacy_validation = continued_plan.get("business_validation_override")
                existing_validations = (
                    [dict(legacy_validation)]
                    if isinstance(legacy_validation, dict)
                    else []
                )
            existing_validations = [
                dict(item) for item in existing_validations if isinstance(item, dict)
            ]
            if validation["fingerprint"] in {
                item.get("fingerprint") for item in existing_validations
            }:
                raise ValueError("the OA confirmation was already authorized") from exc
            if len(existing_validations) >= 5:
                raise ValueError("too many chained OA confirmations") from exc
            if plan.get("_business_draft"):
                # Only the executor may mint this link. Consumption verifies the
                # exact parent operation, warning response and immutable delta.
                continued_plan["_business_draft_parent_authorization"] = authorization_id
            else:
                continued_plan["_validation_parent_authorization"] = authorization_id
            continued_plan.pop("business_validation_override", None)
            continued_plan["business_validation_overrides"] = [
                *existing_validations,
                dict(validation),
            ]
            continued_summary = deepcopy(authorization["summary"])
            original_title = str(
                continued_summary.get("title") or "OA 写操作"
            ).strip()
            continued_summary.update(
                {
                    "title": f"确认 OA 提示并继续{original_title}",
                    "effect": "仅在再次出现完全相同的 OA 提示时继续执行已授权操作",
                    "authorization_notice": (
                        "OA 返回了一条可继续的提交提示。授权后，AgentBridge "
                        "仅在再次出现完全相同的提示时点击“继续”并完成正式提交。"
                    ),
                    "authorize_label": "确认警告并继续提交",
                }
            )
            continued_summary["fields"] = [
                *list(continued_summary.get("fields") or []),
                {"label": "OA 提交提示", "value": validation["message"]},
            ]
            continued_authorization = self._dependencies.write_authorizations.create(
                user_subject=session["user_subject"],
                system_id=session["system_id"],
                session_id=session["session_id"],
                capability_name=context.spec.name,
                capability_version=context.spec.version,
                prepare_operation_id=context.operation_id,
                supersession_key=authorization.get("supersession_key"),
                plan=continued_plan,
                summary=continued_summary,
                card_base_url=self._dependencies.trusted_card_base_url,
                ttl_seconds=TRUSTED_WRITE_INTERACTION_TTL_SECONDS,
            )
            interaction = self._dependencies.execution_authorization_interaction(
                continued_authorization
            )
            raise RequiresUserAction(
                "OA_BUSINESS_VALIDATION_CONFIRMATION_REQUIRED",
                "OA returned a continuable business-validation warning.",
                next_action={
                    "type": "open_write_authorization_card",
                    "interactionId": interaction["interactionId"],
                    "authorizationId": continued_authorization["authorization_id"],
                    "cardUrl": continued_authorization["card_url"],
                    "planHash": continued_authorization["plan_hash"],
                    "expiresAt": continued_authorization["expires_at"],
                    "display": {
                        "title": continued_summary["title"],
                        "effect": continued_summary["effect"],
                        "fieldCount": len(continued_summary["fields"]),
                        "validationCode": validation["code"],
                    },
                    "then": {
                        "capability": context.spec.name,
                        "arguments": {
                            "authorization_id": continued_authorization[
                                "authorization_id"
                            ]
                        },
                    },
                    "interaction": interaction,
                },
            ) from exc
        except definition["outcome_error"] as exc:
            raise OutcomeUnknown("RESULT_UNKNOWN", str(exc)) from exc
        except AdapterBusinessRuleRejected as exc:
            raise CapabilityRejected(
                exc.error_code,
                str(exc),
            ) from exc
        except definition["contract_error"] as exc:
            if boundary_entered:
                raise OutcomeUnknown("RESULT_UNKNOWN", "写入已进入提交边界，但结果契约不匹配；请先对账。") from exc
            raise ValueError(str(exc)) from exc
        except (WriteAuthorizationAccessDenied, WriteAuthorizationStateError) as exc:
            raise ValueError(str(exc)) from exc
        except PlanValidationError as exc:
            raise CapabilityRejected(exc.code, exc.message) from exc
        except Exception as exc:
            if boundary_entered:
                raise OutcomeUnknown(
                    "RESULT_UNKNOWN",
                    f"写入已进入提交边界，但未取得权威结果（{type(exc).__name__}）；请先对账，不能自动重试。",
                ) from exc
            raise

    def assert_write_allowed(self, *, context: CapabilityContext, system_id: str) -> None:
        if context.spec.effect == "read":
            return
        try:
            self._dependencies.governance_policies.assert_write_allowed(
                system_id=system_id,
                user_subject=context.user_subject,
                capability_name=context.spec.name,
                capability_version=context.spec.version,
            )
        except GovernancePolicyDenied as exc:
            policy = exc.policy
            raise CapabilityRejected(
                "WRITE_PAUSED",
                "Write operation is paused by governance policy "
                f"{policy['scope_type']}:{policy['scope_value']}. "
                f"Reason: {policy['reason']}",
            ) from exc
    @staticmethod
    def _trusted_write_session_binding_matches(plan: dict, session: dict) -> bool:
        binding = plan.get("session_binding") if isinstance(plan.get("session_binding"), dict) else {}
        return all(
            (
                plan.get("user_subject") == session["user_subject"],
                binding.get("session_id") == session["session_id"],
                binding.get("expected_principal_ref") == session.get("expected_principal_ref"),
                binding.get("downstream_principal_ref") == session.get("downstream_principal_ref"),
                binding.get("last_verified_at") == session.get("last_verified_at"),
            )
        )


def _prefill_trusted_field_schema(schema: dict, arguments: dict) -> dict:
    selected = deepcopy(schema)
    for field in selected.get("fields") or []:
        if not isinstance(field, dict) or "value" in field:
            continue
        name = str(field.get("name") or "")
        if name and name in arguments and arguments[name] is not None:
            field["value"] = arguments[name]
    return selected

def _trusted_write_supersession_key(
    arguments: dict, *, task_id: str | None, source_operation_id: str,
) -> str:
    # New writers isolate each original intent, including multiple writes in a
    # single task. A resumed prepare retains its source field's frozen key.
    # Legacy rows keep their original keys; never re-key historical approvals.
    canonical = json.dumps(
        {"version": 2, "taskId": task_id, "sourceOperationId": source_operation_id,
         "arguments": arguments},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return f"v2:sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"
