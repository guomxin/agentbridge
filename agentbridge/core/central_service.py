from __future__ import annotations

from contextlib import contextmanager, ExitStack
from copy import deepcopy
from datetime import (
    datetime,
    timedelta,
    timezone,
)
from functools import partial, wraps
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import threading
from time import perf_counter
from typing import (
    Any,
    Callable,
    Iterator,
)
from uuid import uuid4

from agentbridge.core.endpoint_instances import PRIVATE_BOT_HOSTS
from agentbridge.core.trusted_flow_presentation import (
    FLOW_ENDPOINT_CAPABILITY,
    continuous_flow_presentation,
)

from agentbridge.adapters.seeyon_pending_batch import (
    PENDING_BATCH_PREPARE_CAPABILITY,
    PendingBatchSelectionError,
    select_pending_batch_items,
)

from agentbridge.adapters.seeyon_central import (
    OA_CARD_SEED_VALIDATORS,
    OA_REQUEST_FIRST_COMMITS,
    OA_REQUEST_FIRST_PREPARATIONS,
    OA_REQUEST_ONLY_READS,
    SeeyonCentralAdapter,
    build_central_capability_registry,
)
from agentbridge.adapters.seeyon_read_transport import OaIdentityMismatch, OaPageRequired
from agentbridge.adapters.seeyon_documents import DOCUMENT_CERTIFICATE_SEARCH_CAPABILITY
from agentbridge.adapters.seeyon_addressbook import ADDRESSBOOK_EXPORT_CAPABILITY
from agentbridge.adapters.base import (
    AdapterBusinessRuleRejected,
    AdapterLoginRequired,
    AdapterSessionCheckUnavailable,
)
from agentbridge.adapters.timing import timing_scope as adapter_timing_scope
from agentbridge.adapters.taihua import (
    TAIHUA_ADAPTER_ID,
    TAIHUA_SYSTEM_ID,
    TaihuaCentralAdapter,
    build_taihua_capability_registry,
)
from agentbridge.adapters.smartlight import (
    SMARTLIGHT_ADAPTER_ID,
    SMARTLIGHT_REPORT_EXPORT_CAPABILITY,
    SMARTLIGHT_SYSTEM_ID,
    SmartlightCentralAdapter,
    build_smartlight_capability_registry,
)
from agentbridge.adapters.yuque import (
    YUQUE_ADAPTER_ID,
    YUQUE_SYSTEM_ID,
    YuqueCentralAdapter,
    build_yuque_capability_registry,
)
from agentbridge.adapters.seeyon_missed_punch import (
    MISSED_PUNCH_APPROVAL_BATCH_PREPARE_CAPABILITY,
    MISSED_PUNCH_APPROVE_CAPABILITY,
    select_missed_punch_approval_batch_items,
)
from agentbridge.admin.stores import GovernancePolicyDenied
from agentbridge.browser.central import (
    AttachedCentralBrowserWorker,
    CentralBrowserWorker,
)
from agentbridge.browser.http import CentralHttpWorker
from agentbridge.core.capability import CapabilityRegistry
from agentbridge.core.business_skills import SkillRejected, validate_binding
from agentbridge.core.capability_runtime import (
    CapabilityRejected,
    CapabilityContext,
    CapabilityEngine,
    OutcomeUnknown,
    RequiresUserAction,
)
from agentbridge.core.central_storage import CentralAccessStores, CentralRuntimeStores
from agentbridge.core.login_recovery import resume_login_read
from agentbridge.core.controlled_write_executor import (
    ControlledWriteDependencies,
    ControlledWriteExecutor,
)
from agentbridge.core.write_catalog import (
    _TRUSTED_WRITE_DEFINITIONS,
    _TRUSTED_WRITE_COMMITS,
    _CAPABILITY_SCOPES,
    capability_required_scopes,
    resolve_write_function,
)
from agentbridge.core.runtime_governance import classify_runtime_error
from agentbridge.core.document_downloads import (
    DocumentDownloadAccessDenied,
    DocumentDownloadIntegrityError,
    DocumentDownloadNotFound,
    DocumentDownloadStateError,
    PREPARED_DOCUMENT_TTL_SECONDS,
)
from agentbridge.core.report_exports import (
    ADDRESSBOOK_REPORT_ARTIFACT_TYPE,
    ADDRESSBOOK_REPORT_CONTENT_TYPE,
    ADDRESSBOOK_REPORT_DOCUMENT_TYPE,
    SMARTLIGHT_REPORT_ARTIFACT_TYPE,
    SMARTLIGHT_REPORT_CONTENT_TYPE,
    SMARTLIGHT_REPORT_DOCUMENT_TYPE,
    addressbook_report_filename,
    addressbook_report_recipe,
    is_addressbook_report_recipe,
    is_smartlight_report_recipe,
    render_addressbook_report_csv,
    render_smartlight_report_csv,
    smartlight_report_filename,
    smartlight_report_recipe,
)
from agentbridge.core.field_submissions import FieldSubmissionStateError
from agentbridge.core.interactions import (
    InteractionIntegrityError,
    build_interaction_envelope,
)
from agentbridge.core.session_secrets import (
    SessionSecretError,
    SessionStateAccessDenied,
    SessionStateStore,
)
from agentbridge.core.tasks import (
    TaskIntegrityError,
    TaskNotFound,
)
from agentbridge.core.planning_catalog import build_planning_catalog
from agentbridge.core.planning_policy import (
    COMPOSED_TASK_POLICY_VERSION,
    authority_snapshot,
    compile_temporal_constraints,
    planning_capability_for_tool,
    planning_descriptor,
)
from agentbridge.core.task_plan_runtime import TaskPlanRuntime
from agentbridge.core.task_plan_validation import (
    PlanValidationError,
    validate_and_compile_task_plan,
)
from agentbridge.core.task_plans import (
    ACTIVE_PLAN_STATES,
    task_plan_response,
)
from agentbridge.core.write_authorizations import WriteAuthorizationStateError
from agentbridge.core.store_transactions import store_transaction


WorkerFactory = Callable[[dict, object], object]
ACTIVITY_GATED_CLIENT_TYPES = {"openclaw-weixin", "wechat", "weixin"}


def _serialize_host_task_calls(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        task_id = kwargs.get("task_id")
        if not task_id:
            return method(self, *args, **kwargs)
        with self._task_call_lock(str(task_id)):
            return method(self, *args, **kwargs)

    return wrapped


class CentralCapabilityService:
    def __init__(
        self,
        *,
        home: Path | str,
        base_url: str,
        taihua_base_url: str | None = None,
        smartlight_base_url: str | None = None,
        smartlight_allow_insecure_http: bool = False,
        yuque_base_url: str | None = None,
        yuque_organization_id: int | None = None,
        registry: CapabilityRegistry | None = None,
        worker_factory: WorkerFactory | None = None,
        session_state_store: SessionStateStore | None = None,
        trusted_card_base_url: str = "http://127.0.0.1:8780",
        session_keepalive_lease_seconds: float | None = None,
    ) -> None:
        self.home = Path(home)
        self.db_path = self.home / "agentbridge.db"
        from agentbridge.core.oa_history_queries import OaHistoryQueryStore
        from agentbridge.core.oa_history_query_service import OaHistoryQueryService
        self.oa_history_queries = OaHistoryQueryStore(self.db_path)
        self.oa_history_query_service = OaHistoryQueryService(self.oa_history_queries)
        access_stores = CentralAccessStores.create(self.db_path)
        self.user_grants = access_stores.user_grants
        self.skills = access_stores.skills
        from agentbridge.core.skill_authoring import SkillAuthoring
        self.skill_authoring = SkillAuthoring(self)
        if registry is None:
            self.registry = build_central_capability_registry()
            for spec in build_taihua_capability_registry().list():
                self.registry.register(spec)
            for spec in build_smartlight_capability_registry().list():
                self.registry.register(spec)
            for spec in build_yuque_capability_registry().list():
                self.registry.register(spec)
        else:
            self.registry = registry
        runtime_stores = CentralRuntimeStores.create(
            self.home,
            session_state_store=session_state_store,
            release_id=os.environ.get("AGENTBRIDGE_RELEASE_ID") or "development",
        )
        self.operations = runtime_stores.operations
        self.sessions = runtime_stores.sessions
        self.session_states = runtime_stores.session_states
        self.challenges = runtime_stores.challenges
        self.field_submissions = runtime_stores.field_submissions
        self.document_downloads = runtime_stores.document_downloads
        self.timeline_attachments = runtime_stores.timeline_attachments
        self.write_authorizations = runtime_stores.write_authorizations
        self.interactions = runtime_stores.interactions
        self.tasks = runtime_stores.tasks
        self.task_plans = runtime_stores.task_plans
        self.business_drafts = runtime_stores.business_drafts
        self.transforms = runtime_stores.transforms
        self.host_contract = runtime_stores.host_contract
        self.workspace = runtime_stores.workspace
        self.governance_policies = runtime_stores.governance_policies
        self.runtime_governance = runtime_stores.runtime_governance
        self.adapter = SeeyonCentralAdapter(base_url=base_url)
        self.worker_factory = worker_factory or self._default_worker_factory
        self._adapters_by_system: dict[str, object] = {"oa": self.adapter}
        self._worker_factories_by_system: dict[str, WorkerFactory] = {
            "oa": self.worker_factory
        }
        self._adapter_systems: dict[str, str] = {"seeyon-central": "oa"}
        if taihua_base_url:
            taihua_adapter = TaihuaCentralAdapter(base_url=taihua_base_url)
            self._adapters_by_system[TAIHUA_SYSTEM_ID] = taihua_adapter
            self._worker_factories_by_system[TAIHUA_SYSTEM_ID] = (
                self._default_http_worker_factory
            )
            self._adapter_systems[TAIHUA_ADAPTER_ID] = TAIHUA_SYSTEM_ID
        if smartlight_base_url:
            smartlight_adapter = SmartlightCentralAdapter(
                base_url=smartlight_base_url,
                allow_insecure_http=smartlight_allow_insecure_http,
            )
            self._adapters_by_system[SMARTLIGHT_SYSTEM_ID] = smartlight_adapter
            self._worker_factories_by_system[SMARTLIGHT_SYSTEM_ID] = (
                self._default_http_worker_factory
            )
            self._adapter_systems[SMARTLIGHT_ADAPTER_ID] = SMARTLIGHT_SYSTEM_ID
        if yuque_base_url and yuque_organization_id:
            yuque_adapter = YuqueCentralAdapter(
                base_url=yuque_base_url,
                organization_id=yuque_organization_id,
            )
            self._adapters_by_system[YUQUE_SYSTEM_ID] = yuque_adapter
            self._worker_factories_by_system[YUQUE_SYSTEM_ID] = (
                self._default_browser_worker_factory
            )
            self._adapter_systems[YUQUE_ADAPTER_ID] = YUQUE_SYSTEM_ID
        self.trusted_card_base_url = trusted_card_base_url
        if (
            session_keepalive_lease_seconds is not None
            and session_keepalive_lease_seconds <= 0
        ):
            raise ValueError("session keepalive lease must be positive")
        self.session_keepalive_lease_seconds = session_keepalive_lease_seconds
        self._locks_guard = threading.Lock()
        self._session_locks: dict[str, threading.Lock] = {}
        self._task_call_locks = tuple(threading.RLock() for _ in range(64))
        self.task_plan_runtime = TaskPlanRuntime(
            service=self,
            plans=self.task_plans,
            transforms=self.transforms,
        )
        self._task_plan_authority_resolver = None
        from agentbridge.workspace.daily_work import DailyWork
        self.daily_work = DailyWork()
        from agentbridge.core.business_watch_service import BusinessWatchService
        from agentbridge.core.oa_digest_settings import OADigestSettings
        from agentbridge.core.taihua_log_reminder import TaihuaLogReminder
        self.business_watch = BusinessWatchService(self)
        self.oa_digest_settings = OADigestSettings(self)
        self.taihua_log_reminder = TaihuaLogReminder(self)
        self.oa_history_query_service.target_ref_factory = self.business_watch.target_reference
        self.write_authorizations.decision_observer = self._record_authorization_decision

    def _record_authorization_decision(self, connection, authorization):
        """Persist the exact task's continuation event in the decision transaction."""
        from agentbridge.core.interactions import _interaction_from_row
        rows = connection.execute(
            "SELECT i.*,t.task_id FROM interactions i JOIN task_interactions t ON t.interaction_id=i.interaction_id "
            "WHERE i.resource_id=? AND i.interaction_type='execution_authorization' AND i.user_subject=?",
            (authorization["authorization_id"], authorization["user_subject"]),
        ).fetchall()
        # Standalone legacy authorizations have no task coordinator to notify.
        for row in rows:
            record = _interaction_from_row(row)
            envelope = build_interaction_envelope(record, authorization)
            self.tasks.link_interaction(task_id=row["task_id"], user_subject=authorization["user_subject"],
                interaction_record=record, interaction=envelope, connection=connection)
            if authorization["state"] == "approved":
                from .conversation_execution import enqueue
                enqueue(connection, authorization["user_subject"], row["task_id"], record["interaction_id"])

    def prepare_host_task(self, *, user_subject, task_id, command_key, session_key, endpoint_key, registration, runtime_context=None):
        """The coordinator may prepare only its exact source-bound private task."""
        from agentbridge.core.actionable_results import execute_preparation
        runtime_context = runtime_context or {}
        lease_version = runtime_context.get("coordinatorLeaseVersion")
        if lease_version is None or not str(lease_version).isdigit() or int(lease_version) < 1:
            raise TaskIntegrityError("prepare command requires the exact coordinator lease version")
        self.validate_host_call_context(user_subject=user_subject, registration=registration, task_id=task_id,
            endpoint_id=runtime_context.get("endpointId"), expected_lease_version=int(lease_version), require_coordinator_lease=True)
        task = self.tasks.get_task(task_id, user_subject=user_subject)
        endpoint = self.tasks.get_endpoint(task["origin_endpoint_id"], user_subject=user_subject)
        if (task.get("summary", {}).get("command") or {}).get("originKind") == "telegram":
            from agentbridge.core.actionable_results import _telegram_endpoint
            with self.tasks._connect() as connection:
                checked = _telegram_endpoint(connection, user_subject, endpoint["endpoint_id"])
            command = task["summary"]["command"]
            if (checked["_binding_hash"] != command.get("endpointBindingHash")
                    or task["active_conversation_ref"] != session_key or endpoint["conversation_ref"] != session_key
                    or endpoint["endpoint_key"] != endpoint_key or endpoint["agent_host"] != registration["agentHost"]):
                raise TaskIntegrityError("prepare command does not match its original Telegram private endpoint")
        else:
            if registration["agentHost"] == "openclaw":
                account = self.workspace.resolve_gateway_session(user_subject=user_subject, session_key=session_key)
            else:
                with self.workspace._connect() as db:
                    db.execute("BEGIN")
                    row = db.execute("""SELECT a.account_id FROM workspace_host_bindings b
                        JOIN workspace_accounts a USING(account_id) WHERE b.endpoint_id=? AND b.instance_id=?
                        AND a.user_subject=? AND a.state='active'""",
                        (endpoint["endpoint_id"], registration["hostInstanceId"], user_subject)).fetchone()
                    if row is None:
                        raise TaskIntegrityError("Original Workspace host binding is unavailable")
                    account = self.workspace.hosts.resolve(db, row["account_id"],
                        instance_id=registration["hostInstanceId"], existing=True)
                    if account["session_key"] != session_key:
                        raise TaskIntegrityError("Request does not match the bound Workspace conversation")
            if (task["active_conversation_ref"] != session_key or endpoint["endpoint_key"] != endpoint_key
                    or endpoint["client_type"] != "web" or endpoint["state"] != "active"
                    or account["endpoint_id"] != endpoint["endpoint_id"] or account["endpoint_key"] != endpoint_key
                    or endpoint["conversation_ref"] != session_key or endpoint["agent_host"] != registration["agentHost"]):
                raise TaskIntegrityError("prepare command does not match the task's Workspace session and endpoint")
        verified = {**runtime_context, "hostType": registration["agentHost"], "hostInstanceId": registration["hostInstanceId"],
            "endpointId": endpoint["endpoint_id"]}
        return execute_preparation(self, user_subject, task_id, command_key, runtime_context=verified)

    def skill_catalog_stamps(self, user_subject, *, catalog=None):
        from agentbridge.core.skill_catalog_version import skill_catalog_stamps
        return skill_catalog_stamps(self, user_subject, catalog=catalog)


    def list_capabilities(self, *, system: str | None = None) -> dict:
        return {
            "protocolVersion": "0.1",
            "capabilities": [spec.to_dict() for spec in self.registry.list(system=system)],
        }

    def describe_capability(self, name: str) -> dict:
        return {
            "protocolVersion": "0.1",
            "capability": self.registry.describe(name),
        }

    def planning_required_scopes(self, capability_name: str) -> frozenset[str]:
        if capability_name in _CAPABILITY_SCOPES:
            return _CAPABILITY_SCOPES[capability_name]
        spec = self.registry.get(capability_name)
        if spec.effect != "read":
            raise KeyError(
                f"capability has no planning scope policy: {capability_name}"
            )
        if capability_name.startswith("oa.addressbook."):
            return frozenset({"oa:read:addressbook"})
        return frozenset({f"{spec.system}:read"})

    def planning_catalog(
        self, *, granted_scopes: list[str] | set[str], user_subject: str | None = None,
        view: str = "full", kind: str | None = None, name: str | None = None,
        section: str = "all", system: str | None = None, cursor: str | None = None,
        expected_revision: str | None = None,
    ) -> dict:
        from agentbridge.core.planning_catalog import discover_planning_catalog, filter_planning_examples

        catalog = build_planning_catalog(
            registry=self.registry,
            transforms=self.transforms,
            trusted_write_prepares=_TRUSTED_WRITE_DEFINITIONS,
            hidden_commit_capabilities=_TRUSTED_WRITE_COMMITS,
            scope_resolver=self.planning_required_scopes,
            granted_scopes=granted_scopes,
        )
        grant = self.user_grants.get(user_subject) if user_subject else None
        if user_subject is not None:
            allowed = set(grant["permissions"] if grant else [])
            from agentbridge.core.user_grants import CAPABILITY_PERMISSIONS
            catalog["capabilities"] = [
                item for item in catalog.get("capabilities", [])
                if CAPABILITY_PERMISSIONS.get(item["name"]) in allowed
            ]
            filter_planning_examples(catalog)
        if view == "full":
            # Internal skill authoring still consumes complete contracts.
            if any(value is not None for value in (kind, name, system, cursor, expected_revision)) or section != "all":
                raise ValueError("The internal full planning catalog does not accept discovery filters")
            return catalog
        return discover_planning_catalog(catalog, view=view, kind=kind, name=name, section=section,
                                         system=system, cursor=cursor, expected_revision=expected_revision)

    def task_plan_required_scopes(self, proposal: dict) -> frozenset[str]:
        compiled = validate_and_compile_task_plan(
            proposal,
            registry=self.registry,
            transforms=self.transforms,
            trusted_write_prepares=_TRUSTED_WRITE_DEFINITIONS,
            hidden_commit_capabilities=_TRUSTED_WRITE_COMMITS,
            scope_resolver=self.planning_required_scopes,
        )
        return frozenset(compiled["requiredScopes"])

    def task_request_accepted_at(self, task: dict) -> str:
        repair = (task.get("summary") or {}).get("planRepair")
        if not isinstance(repair, dict):
            return task["created_at"]
        original = self.tasks.get_task(repair.get("sourceTaskId"), user_subject=task["user_subject"])
        if (original["agent_host"] != task["agent_host"]
                or original["origin_endpoint_id"] != task["origin_endpoint_id"]
                or original["active_conversation_ref"] != task["active_conversation_ref"]
                or original["created_at"] != repair.get("originalAcceptedAt")):
            raise TaskIntegrityError("planning repair request time binding is invalid")
        return original["created_at"]

    def prepare_task_plan(
        self,
        *,
        user_subject: str,
        task_id: str,
        proposal: dict,
        granted_scopes: list[str] | set[str],
        authority_identity: dict | None = None,
        idempotency_key: str | None = None,
        coordinator_lease_version: int | None = None,
        proposal_source: str = "agent_host",
    ) -> dict:
        task = self.tasks.get_task(task_id, user_subject=user_subject)
        try:
            compiled_proposal, temporal_context = compile_temporal_constraints(
                proposal,
                accepted_at=self.task_request_accepted_at(task),
            )
        except ValueError as exc:
            raise PlanValidationError(
                "PLAN_TEMPORAL_CONSTRAINT_INVALID", str(exc)
            ) from exc
        compiled = validate_and_compile_task_plan(
            compiled_proposal,
            registry=self.registry,
            transforms=self.transforms,
            trusted_write_prepares=_TRUSTED_WRITE_DEFINITIONS,
            hidden_commit_capabilities=_TRUSTED_WRITE_COMMITS,
            scope_resolver=self.planning_required_scopes,
            granted_scopes=granted_scopes,
            temporal_context=temporal_context,
        )
        if proposal_source != "central_planner" and any(
            "confirmedSelection" in (step.get("arguments") or {}) or "confirmedSelection" in (step.get("bindings") or {})
            for step in compiled["steps"]
        ):
            raise PlanValidationError("PLAN_PROVENANCE_REQUIRED", "选取工作事项需要本人在工作汇总中确认。")
        if compiled["proposalSchemaVersion"].endswith(".v2") or authority_identity is not None:
            if not isinstance(authority_identity, dict):
                raise PlanValidationError(
                    "PLAN_AUTHORITY_REQUIRED",
                    "计划必须绑定当前 MCP 执行授权。",
                )
            if authority_identity.get("user_subject") != user_subject:
                raise PlanValidationError(
                    "PLAN_AUTHORITY_INVALID",
                    "计划执行授权与用户不匹配。",
                )
            compiled["authoritySnapshot"] = authority_snapshot(
                authority_identity,
                required_scopes=compiled["requiredScopes"],
            )
        plan, reused = self.task_plans.create(
            user_subject=user_subject,
            parent_task_id=task_id,
            compiled_plan=compiled,
            proposal_source=proposal_source,
            coordinator_lease_version=coordinator_lease_version,
            idempotency_key=idempotency_key,
        )
        if reused:
            response = self.task_plan_runtime.advance(
                plan["plan_id"], user_subject=user_subject
            )
            return {**response, "reused": True}
        self.tasks.record_plan_event(
            task_id=task_id,
            user_subject=user_subject,
            event_type="plan.proposed",
            payload={
                "planId": plan["plan_id"],
                "revision": plan["revision"],
                "stepCount": len(plan["steps"]),
            },
            causation_ref=plan["plan_id"],
        )
        self.tasks.record_plan_event(
            task_id=task_id,
            user_subject=user_subject,
            event_type="plan.validated",
            payload={
                "planId": plan["plan_id"],
                "systems": plan["risk_summary"].get("systems") or [],
                "writeSinkCount": plan["risk_summary"].get(
                    "writeSinkCount", 0
                ),
            },
            causation_ref=plan["plan_id"],
        )
        response = self.task_plan_runtime.start(
            plan["plan_id"], user_subject=user_subject
        )
        return {**response, "reused": False}

    def set_task_plan_authority_resolver(self, resolver) -> None:
        self._task_plan_authority_resolver = resolver

    def validate_task_plan_authority(self, plan: dict) -> None:
        snapshot = plan.get("authority_snapshot")
        if not isinstance(snapshot, dict):
            if str(plan.get("schema_version") or "").endswith(".v2"):
                raise PlanValidationError(
                    "PLAN_AUTHORITY_INVALID", "v2 计划缺少执行授权快照。"
                )
            return
        resolver = self._task_plan_authority_resolver
        if not callable(resolver):
            raise PlanValidationError(
                "PLAN_AUTHORITY_UNAVAILABLE", "中央服务暂时无法复核计划执行授权。"
            )
        try:
            identity = resolver(
                snapshot.get("tokenId"),
                set(snapshot.get("requiredScopes") or []),
            )
        except Exception as exc:
            raise PlanValidationError(
                "PLAN_AUTHORITY_INVALID", "计划执行授权已过期、撤销或缩权。"
            ) from exc
        if identity.get("user_subject") != plan.get("user_subject"):
            raise PlanValidationError(
                "PLAN_AUTHORITY_INVALID", "计划执行授权主体已不匹配。"
            )

    def validate_task_plan_execution(self, plan: dict) -> None:
        try:
            self.validate_skill_task(plan["user_subject"], plan["parent_task_id"])
        except SkillRejected as exc:
            raise PlanValidationError(exc.code, str(exc)) from exc
        if plan["state"] not in ACTIVE_PLAN_STATES:
            raise PlanValidationError("PLAN_NOT_ACTIVE", "任务计划已结束，不能继续执行。")
        self.validate_task_plan_authority(plan)
        self.task_plan_runtime.validate_versions(plan)

    def retire_plan_interactions(self, plan: dict, *, extra: dict | None = None) -> None:
        interaction_ids = {s["interaction_id"] for s in plan["steps"] if s.get("interaction_id")}
        if isinstance(extra, dict) and extra.get("interactionId"):
            interaction_ids.add(extra["interactionId"])
        for interaction_id in interaction_ids:
            record = self.interactions.get(interaction_id, user_subject=plan["user_subject"])
            if record["interaction_type"] == "business_input":
                self.field_submissions.supersede(record["resource_id"], user_subject=plan["user_subject"])
            elif record["interaction_type"] == "execution_authorization":
                self.write_authorizations.supersede(record["resource_id"], user_subject=plan["user_subject"])
            # A login challenge may also serve other reads in the same session.

    def planning_gate_for_call(
        self,
        *,
        user_subject: str,
        task_id: str | None,
        capability_name: str,
        host_type: str,
    ) -> dict | None:
        if not task_id or host_type in {
            "task_plan",
            "batch_coordinator",
            "interaction_resume",
        }:
            return None
        descriptor = planning_descriptor(capability_name)
        if not descriptor:
            return None
        roles = set(descriptor.get("roles", []))
        if not self._task_has_business_source(user_subject=user_subject, task_id=task_id):
            return None
        if "business_source" in roles:
            message = (
                "该请求正在汇聚多个业务来源，必须进入持久计划后再继续读取。"
            )
        elif "write_sink" in roles:
            message = "该写入内容依赖本任务已读取的业务数据，必须进入持久计划。"
        else:
            return None
        return self._planning_control(message)

    def _task_has_business_source(self, *, user_subject: str, task_id: str) -> bool:
        source_names = {
            spec.name for spec in self.registry.list()
            if "business_source" in (planning_descriptor(spec.name) or {}).get("roles", [])
        }
        return self.tasks.task_has_succeeded_capability(
            task_id=task_id, user_subject=user_subject, capability_names=source_names,
        )

    @staticmethod
    def _planning_control(message: str) -> dict:
        return {
            "status": "planning_control",
            "error": {
                "code": "PLAN_REQUIRED",
                "message": message + (
                    " 只读持久计划只保存AgentBridge内部执行状态，不向OA或其他业务系统写入。"
                    "用户要求不写入时，应创建无写入步骤、以结果投影结束的只读计划，"
                    "不要因此停止读取；业务写入仍须单独授权。"
                ),
            },
            "nextAction": {
                "type": "tool_sequence",
                "tool": "agentbridge_task_plan_catalog",
                "then": "agentbridge_task_plan_prepare",
                "doNotRetryCapability": True,
            },
            "recovery": {
                "action": "prepare_task_plan",
                "policyVersion": COMPOSED_TASK_POLICY_VERSION,
                "maximumRepairAttempts": 1,
                "requiredProposalShape": {
                    "schemaVersion": "agentbridge.task-plan.proposal.v2",
                    "readOnlyTerminal": "catalog_result_projection_transform",
                    "bindEveryBusinessSource": True,
                },
            },
        }

    def validate_skill_task(self, user_subject, task_id, *, capability=None, source_id=None, connection=None):
        binding = self.skills.for_task(user_subject, task_id, connection)
        if binding:
            validate_binding(self, user_subject, binding, capability=capability)
            if source_id and binding['settings']['source_id'] and source_id != binding['settings']['source_id']:
                raise SkillRejected('SKILL_SOURCE_MISMATCH', '数据源与本次业务助手选择不一致')

    def guard_skill_authorization(self, connection, authorization_id, user_subject):
        rows = connection.execute(
            "SELECT ti.task_id FROM task_interactions ti JOIN interactions i ON i.interaction_id=ti.interaction_id "
            "WHERE i.resource_id=? AND ti.user_subject=?", (authorization_id, user_subject)
        ).fetchall()
        for row in rows:
            self.validate_skill_task(user_subject, row[0], connection=connection)
            from . import skill_continuity
            binding = self.skills.for_task(user_subject,row[0],connection)
            if (binding and binding["skill_id"] in skill_continuity.WRITE_PROFILES
                    and not skill_continuity.compatible(self.skills,connection,binding,"resume")):
                raise SkillRejected("SKILL_REVIEW_CHANGED","原技能的兼容审查已失效，无法继续。")
        from agentbridge.core.business_drafts import BusinessDraftService
        BusinessDraftService(self).guard_consumption(connection, authorization_id, user_subject)

    def get_task_plan(self, *, user_subject: str, plan_id: str) -> dict:
        plan = self.task_plans.get(plan_id, user_subject=user_subject)
        for step in plan["steps"]:
            capability = step.get("capability_name")
            if capability:
                self.user_grants.require_capability(user_subject, capability, step.get("arguments"))
        return {
            "protocolVersion": "0.1",
            "status": "succeeded",
            "plan": task_plan_response(plan),
        }

    def _pi_report_origin(self, subject, plan_id, endpoint_id, conversation):
        from agentbridge.core.task_projections import plan_result_response
        plan = self.task_plans.get(plan_id, user_subject=subject)
        parent = self.tasks.get_task(plan["parent_task_id"], user_subject=subject)
        repair = (parent.get("summary") or {}).get("planRepair") or {}
        if (plan["state"] != "succeeded" or parent["agent_host"] != "pi"
                or parent["origin_endpoint_id"] != endpoint_id or parent["active_conversation_ref"] != conversation
                or not repair.get("sourceTaskId") or not all(step.get("kind") == "transform" or
                    self.registry.get(step["capability_name"]).effect == "read" for step in plan["steps"])):
            raise TaskIntegrityError("An owned completed read-only Pi repair plan is required")
        for step in plan["steps"]:
            if step.get("capability_name"):
                self.user_grants.require_capability(subject, step["capability_name"], step.get("arguments"))
        packet = plan_result_response(plan)
        next_action = packet.get("nextAction") or {}
        if next_action.get("tool") != "oa_workflow_history_next" or next_action.get("readOnly") is not True:
            raise TaskIntegrityError("The Pi plan did not return a saved history report")
        source = self.tasks.get_task(repair["sourceTaskId"], user_subject=subject)
        if source["origin_endpoint_id"] != endpoint_id or source["active_conversation_ref"] != conversation:
            raise TaskIntegrityError("Pi report source belongs to another endpoint")
        return source["host_task_key"], next_action["arguments"]["cursor"]

    @_serialize_host_task_calls
    def cancel_unsubmitted_task(self, *, user_subject: str, task_id: str) -> dict:
        task = self.tasks.get_task(task_id, user_subject=user_subject)
        plan = self.task_plans.get_for_task(parent_task_id=task_id, user_subject=user_subject)
        if plan:
            return self.cancel_task_plan(user_subject=user_subject, plan_id=plan["plan_id"])
        if task["status"] == "canceled":
            return {"status": "succeeded", "task": task_response(task), "businessWriteOccurred": False}
        interaction_id = task.get("current_interaction_id")
        if task["status"] != "waiting_user" or not interaction_id:
            if task["status"] == "active" and interaction_id and self._submitted_atomic_task_action(
                task_id=task_id, user_subject=user_subject, interaction_id=interaction_id,
            ):
                return {"status": "rejected", "error": {"code": "TASK_ACTION_ALREADY_STARTED",
                        "message": "卡片已提交或授权，不能再当作未提交任务取消；请先核对最新结果。"}}
            return {"status": "rejected", "error": {"code": "TASK_NOT_CANCELABLE",
                    "message": "只能取消尚未提交的填写或授权任务；已完成、执行中及结果未知的业务不能通过此入口撤销。"}}
        interaction = self.interactions.get(interaction_id, user_subject=user_subject)
        batch = self.tasks.get_batch_for_task(parent_task_id=task_id, user_subject=user_subject)
        def cancel_batch(connection):
            self.tasks.cancel_task(task_id=task_id, user_subject=user_subject,
                reason="user_canceled_unsubmitted_task", causation_ref=interaction_id, connection=connection)
        retire_options = {"before_supersede": cancel_batch} if batch else {}
        # Check and retire the pending resource in its own write transaction;
        # approval/submission that wins this race must never be called canceled.
        try:
            if interaction["interaction_type"] == "credential":
                preceding = self.tasks.operation_before_interaction(
                    task_id=task_id, user_subject=user_subject, interaction_id=interaction_id,
                )
                original = self.operations.get(preceding["operation_id"]) if preceding else None
                if not original or (
                    self.registry.get(original["capability_name"]).effect != "read"
                    or original["status"] != "requires_user_action"
                    or (original.get("error") or {}).get("code") != "LOGIN_REQUIRED"
                    or task.get("current_operation_id") != original["operation_id"]
                ):
                    return {"status": "rejected", "error": {"code": "TASK_NOT_CANCELABLE",
                            "message": "Only the original waiting read can be canceled during login."}}
                # Authentication can serve other tasks. Cancel only this read;
                # the same task lock serializes cancellation with read resume.
            elif interaction["interaction_type"] == "business_input":
                self.field_submissions.supersede(interaction["resource_id"], user_subject=user_subject, pending_only=True, **retire_options)
            elif interaction["interaction_type"] == "execution_authorization":
                self.write_authorizations.supersede(interaction["resource_id"], user_subject=user_subject, pending_only=True, **retire_options)
            else:
                return {"status": "rejected", "error": {"code": "TASK_NOT_CANCELABLE",
                        "message": "该交互不是独立业务填写或授权卡，不能在此取消。"}}
        except (FieldSubmissionStateError, WriteAuthorizationStateError):
            return {"status": "rejected", "error": {"code": "TASK_ACTION_ALREADY_STARTED",
                    "message": "卡片已提交或授权，不能再当作未提交任务取消；请先核对最新结果。"}}
        try:
            task = self.tasks.cancel_task(task_id=task_id, user_subject=user_subject,
                                         reason="user_canceled_unsubmitted_task", causation_ref=interaction_id)
        except TaskIntegrityError:
            # A poll can observe the resource retired above before this task update.
            # Keep that terminal state, but never swallow a different task outcome.
            task = self.tasks.get_task(task_id, user_subject=user_subject)
            if task["status"] != "superseded" or task.get("current_interaction_id") != interaction_id:
                raise
        return {"status": "succeeded", "task": task_response(task), "businessWriteOccurred": False}

    def _submitted_atomic_task_action(self, *, task_id: str, user_subject: str, interaction_id: str) -> bool:
        """Classify a rejection without expiring, observing or retiring a card.

        A committed decision can already have moved its task back to active.
        The original resource, rather than a stale waiting projection, explains
        why that action can no longer be canceled as unsubmitted.
        """
        with self.tasks._connect() as connection:
            connection.execute("BEGIN")
            record = connection.execute(
                "SELECT i.interaction_type,i.resource_id,i.system_id,i.session_id,i.resume_json "
                "FROM agent_tasks t JOIN task_interactions l ON l.task_id=t.task_id "
                "AND l.interaction_id=t.current_interaction_id JOIN interactions i ON i.interaction_id=l.interaction_id "
                "WHERE t.task_id=? AND t.user_subject=? AND t.status='active' AND i.interaction_id=? "
                "AND l.user_subject=? AND i.user_subject=?",
                (task_id, user_subject, interaction_id, user_subject, user_subject),
            ).fetchone()
            if not record:
                return False
            try:
                resume = json.loads(record["resume_json"])
            except (ValueError, TypeError):
                return False
            if not isinstance(resume, dict) or (resume.get("taskId") is not None and resume.get("taskId") != task_id):
                return False
            contracts = {
                "business_input": ("field_submissions", "submission_id", {"submitted", "consumed"}),
                "execution_authorization": ("write_authorizations", "authorization_id", {"approved", "consumed"}),
            }
            contract = contracts.get(record["interaction_type"])
            if contract is None:
                return False
            table, primary_key, started_states = contract
            resource = connection.execute(
                f"SELECT state FROM {table} WHERE {primary_key}=? AND user_subject=? AND system_id=? AND session_id=?",
                (record["resource_id"], user_subject, record["system_id"], record["session_id"]),
            ).fetchone()
            return resource is not None and resource["state"] in started_states

    def cancel_task_plan(
        self,
        *,
        user_subject: str,
        plan_id: str,
        reason: str = "user_requested",
    ) -> dict:
        return self.task_plan_runtime.cancel(
            plan_id,
            user_subject=user_subject,
            reason=reason,
        )

    def recover_task_plans(self, *, limit: int = 100) -> dict:
        return self.task_plan_runtime.recover(limit=limit)

    def adapter_for_system(self, system_id: str) -> object:
        runtime = self._runtime_for_system(system_id)
        if runtime is None:
            raise KeyError(f"central runtime is not configured for {system_id}")
        return runtime[0]

    def _runtime_for_system(
        self,
        system_id: str,
    ) -> tuple[object, WorkerFactory] | None:
        adapter = self._adapters_by_system.get(system_id)
        worker_factory = self._worker_factories_by_system.get(system_id)
        if adapter is None or worker_factory is None:
            return None
        return adapter, worker_factory

    @staticmethod
    def _raise_system_not_configured(system_id: str) -> dict:
        raise CapabilityRejected(
            "SYSTEM_NOT_CONFIGURED",
            f"The central runtime is not configured for {system_id}.",
        )

    @_serialize_host_task_calls
    def invoke(
        self,
        *,
        user_subject: str,
        capability_name: str,
        arguments: dict,
        idempotency_key: str | None = None,
        request_id: str | None = None,
        task_id: str | None = None,
        host_type: str = "unknown",
        host_instance_id: str | None = None,
        host_run_id: str | None = None,
        origin_endpoint_id: str | None = None,
    ) -> dict:
        if capability_name.startswith('taihua.analytics.'):
            return {'status':'rejected','result':None,'error':{'code':'CAPABILITY_RETIRED','message':'旧数据库分析已退役，请使用 database_capabilities/database_execute。'}}

        self.validate_skill_task(user_subject, task_id, capability=capability_name)
        self.user_grants.require_capability(user_subject, capability_name, arguments)
        if host_type == "pi" and task_id:
            pi_task = self.tasks.get_task(task_id, user_subject=user_subject)
            report_plan = (pi_task.get("summary") or {}).get("piReportPlan")
            if report_plan and capability_name != "oa.workflow.history.next":
                raise PermissionError("A Pi plan report task can only read the original saved pages")
        history_call = capability_name in {"oa.workflow.history.query", "oa.workflow.history.next"}
        task = (self.tasks.get_task(task_id, user_subject=user_subject)
                if history_call and task_id and host_type in {"workspace", "pi"} else None)
        if history_call and (host_type == "pi" or task and task["agent_host"] == "pi"):
            from agentbridge.core.task_state_rules import TERMINAL_TASK_STATUSES
            if not task or task["agent_host"] != "pi" or task["status"] in TERMINAL_TASK_STATUSES:
                raise PermissionError("历史查询需要本人进行中的原 Pi 任务。")
            if host_type == "workspace":
                if origin_endpoint_id != task["origin_endpoint_id"]:
                    raise PermissionError("历史查询需要本任务的原端点。")
                self._require_pi_origin(user_subject, {"agentHost": "pi", "hostInstanceId": host_instance_id},
                                        origin_endpoint_id)
            prior_id = task["current_operation_id"]
            prior = self.operations.get(prior_id) if prior_id else None
            page = ((prior.get("result") or {}) if prior and prior["capability_name"] in {
                "oa.workflow.history.query", "oa.workflow.history.next"} else {})
            if capability_name == "oa.workflow.history.next":
                expected = page.get("next_cursor") if page.get("has_more") is True else None
                if host_type == "pi" and report_plan:
                    _, initial = self._pi_report_origin(user_subject, report_plan, task["origin_endpoint_id"],
                                                        task["active_conversation_ref"])
                    if prior is None:
                        expected = initial
                if not expected or expected != arguments.get("cursor"):
                    raise PermissionError("请使用原任务当前页签发的历史游标。")
            elif page.get("has_more") is True:
                raise PermissionError("原任务仍有历史结果待取，请沿原游标继续。")
        from agentbridge.core.business_draft_profiles import BY_PREPARE
        if capability_name in BY_PREPARE and arguments.get("input_submission_id"):
            from agentbridge.core.business_drafts import BusinessDraftService
            continued = BusinessDraftService(self).prepare_successor(str(arguments["input_submission_id"]), user_subject, task_id,
                capability_name=capability_name, arguments=arguments)
            if continued is not None:
                return continued
        grant_before = self.user_grants.get(user_subject)

        engine = CapabilityEngine(registry=self.registry, operation_store=self.operations)
        spec = self.registry.get(capability_name)
        planning_control = self.planning_gate_for_call(
            user_subject=user_subject,
            task_id=task_id,
            capability_name=capability_name,
            host_type=host_type,
        )
        system_id = self._adapter_systems.get(spec.adapter, spec.system)
        effective_request_id = request_id or str(uuid4())
        trace, _trace_reused = self.runtime_governance.ensure_trace(
            user_subject=user_subject,
            request_id=effective_request_id,
            task_id=task_id,
            origin_endpoint_id=origin_endpoint_id,
            host_type=host_type,
            host_instance_id=host_instance_id,
            host_run_id=host_run_id,
            request_kind="read" if spec.effect == "read" else "write",
            system_id=system_id,
            capability_name=capability_name,
        )
        runtime = self._runtime_for_system(system_id)
        if planning_control is not None:
            engine.register_handler(
                capability_name,
                lambda _context, _inputs: (_ for _ in ()).throw(
                    CapabilityRejected(
                        "PLAN_REQUIRED",
                        planning_control["error"]["message"],
                    )
                ),
            )
        elif runtime is None:
            engine.register_handler(
                capability_name,
                lambda _context, _inputs: self._raise_system_not_configured(system_id),
            )
        else:
            adapter, selected_worker_factory = runtime
            if capability_name not in {DOCUMENT_CERTIFICATE_SEARCH_CAPABILITY, 'oa.workflow.state.get'}:
                self._record_user_activity(
                    user_subject=user_subject,
                    system_id=system_id,
                    trace_id=trace["trace_id"],
                )
            engine.register_handler(
                capability_name,
                lambda context, inputs: self.business_watch.state(user_subject,inputs['target_ref'],context=context)
                if capability_name == 'oa.workflow.state.get' else self._invoke_adapter(
                    context=context,
                    user_subject=user_subject,
                    system_id=system_id,
                    adapter=adapter,
                    worker_factory=selected_worker_factory,
                    capability_name=capability_name,
                    arguments=inputs,
                    task_id=task_id,
                ),
            )
        try:
            response = engine.invoke(
                user_subject=user_subject,
                capability_name=capability_name,
                arguments=arguments,
                idempotency_key=idempotency_key,
                request_id=effective_request_id,
                trace_id=trace["trace_id"],
                task_id=task_id,
            )
        except Exception as exc:
            failure = classify_runtime_error(exc)
            self.runtime_governance.record_stage_once(
                trace_id=trace["trace_id"],
                stage="capability.invoke",
                status="failed",
                capability_name=capability_name,
                system_id=system_id,
                error_code=failure["code"],
            )
            self.runtime_governance.update_trace(
                trace["trace_id"],
                status="failed",
                finished=True,
            )
            raise
        operation = self.operations.get(response["operationId"])
        if operation["status"] == "succeeded" and capability_name in _TRUSTED_WRITE_COMMITS:
            # A local cleanup failure cannot turn an already verified write into
            # unknown, failed, or permission to retry the downstream submission.
            try:
                from agentbridge.core.oa_pending_reconciliation import reconcile_completed_pending_intents
                reconcile_completed_pending_intents(self, operation, task_id=task_id)
            except Exception:
                try:
                    self.runtime_governance.record_stage_once(
                        trace_id=trace["trace_id"], stage="oa.pending.reconciliation", status="failed",
                        operation_id=operation["operation_id"], error_code="PENDING_INTENT_RECONCILIATION_FAILED",
                    )
                except Exception:
                    pass
        grant_after = self.user_grants.get(user_subject)
        if grant_before != grant_after and spec.effect == "read":
            return {
                **response,
                "status": "rejected", "result": None,
                "error": {"code": "AUTHORIZATION_CHANGED", "message": "User permissions changed during this read."},
                "evidenceRefs": [], "nextAction": None, "interaction": None,
            }
        self.runtime_governance.observe_operation(
            trace_id=trace["trace_id"],
            operation=operation,
            capability_effect=spec.effect,
            commit_capability=capability_name in _TRUSTED_WRITE_COMMITS,
        )
        interaction = response.get("interaction")
        if isinstance(interaction, dict) and interaction.get("interactionId"):
            self.runtime_governance.observe_interaction(
                trace_id=trace["trace_id"],
                interaction_id=interaction["interactionId"],
                interaction_type=str(interaction.get("type") or "unknown"),
                state=str(interaction.get("state") or "pending"),
                system_id=system_id,
            )
        observed_response = {**response, "runtimeTraceId": trace["trace_id"]}
        if (
            planning_control is not None
            and (response.get("error") or {}).get("code") == "PLAN_REQUIRED"
        ):
            observed_response = {
                **observed_response,
                **planning_control,
                "operationId": response.get("operationId"),
                "runtimeTraceId": trace["trace_id"],
            }
        if task_id:
            observed_response = self._apply_batch_operation_response(
                user_subject=user_subject,
                task_id=task_id,
                capability_name=capability_name,
                response=observed_response,
            )
        if task_id and host_type not in {
            "task_plan",
            "batch_coordinator",
            "interaction_resume",
        }:
            linked_interaction = observed_response.get("interaction")
            observation = self.observe_host_task(
                user_subject=user_subject,
                task_id=task_id,
                operation_ids=[operation["operation_id"]],
                interaction_ids=(
                    [linked_interaction["interactionId"]]
                    if isinstance(linked_interaction, dict)
                    and linked_interaction.get("interactionId")
                    else []
                ),
            )
            observed_response["taskObservation"] = {
                "schemaVersion": "agentbridge.task-observation.v1",
                "taskId": task_id,
                "operationIds": observation["linked"]["operationIds"],
                "interactionIds": observation["linked"]["interactionIds"],
                "taskVersion": observation["task"]["version"],
                "taskStatus": observation["task"]["status"],
            }
        return observed_response

    def _apply_batch_operation_response(
        self,
        *,
        user_subject: str,
        task_id: str,
        capability_name: str,
        response: dict,
    ) -> dict:
        batch = self.tasks.get_batch_for_task(
            parent_task_id=task_id,
            user_subject=user_subject,
            include_resource_refs=True,
        )
        if batch is None:
            return response
        if (response.get("error") or {}).get("code") in {
            "BATCH_CONTEXT_MISMATCH", "BATCH_TARGET_MISMATCH", "BATCH_CONTEXT_MISSING",
            "BATCH_NOT_ACTIVE", "BATCH_SELECTION_MISMATCH",
        }:
            return {**response, "batch": batch_response(batch)}
        generic = batch["capability_name"] == PENDING_BATCH_PREPARE_CAPABILITY
        current = batch["items"][int(batch["current_ordinal"]) - 1]
        prior_completed = next((item for item in batch["items"]
                                if item.get("operation_id") == response.get("operationId")
                                and item["state"] == "succeeded"), None)
        if prior_completed is not None:
            if batch["state"] == "succeeded":
                return {**response, "batch": batch_response(batch)}
            if batch["state"] in {"running", "waiting_user"}:
                if current.get("operation_id"):
                    latest = self.operations.get(current["operation_id"])
                    return {**operation_response(latest), "reused": True, "batch": batch_response(batch)}
                return self.invoke(
                    user_subject=user_subject, capability_name=batch["capability_name"],
                    arguments={"batch_id": batch["batch_id"], "affair_id": current["resource_ref"],
                               **({} if generic else _batch_item_card_context(batch, current))},
                    idempotency_key=f"batch:{batch['batch_id']}:item:{current['ordinal']}:prepare",
                    task_id=task_id, host_type="batch_coordinator", host_run_id=f"batch:{batch['batch_id']}",
                )
            return {**response, "batch": batch_response(batch)}
        commit_capability = (
            current["display_summary"]["commit_capability"]
            if generic else MISSED_PUNCH_APPROVE_CAPABILITY
        )
        if capability_name not in {batch["capability_name"], commit_capability}:
            return response
        operation_id = str(response.get("operationId") or "").strip() or None
        interaction = response.get("interaction")
        interaction_id = (
            str(interaction.get("interactionId") or "").strip() or None
            if isinstance(interaction, dict)
            else None
        )
        batch = self.tasks.record_batch_item_activity(
            parent_task_id=task_id,
            user_subject=user_subject,
            operation_id=operation_id,
            interaction_id=interaction_id,
        ) or batch
        self.observe_host_task(
            user_subject=user_subject,
            task_id=task_id,
            operation_ids=[operation_id] if operation_id else [],
            interaction_ids=[interaction_id] if interaction_id else [],
        )
        status = str(response.get("status") or "")
        governed_batch_step = capability_name in {batch["capability_name"], commit_capability}
        if governed_batch_step and status in {"failed", "unknown"}:
            error_code = str(
                (response.get("error") or {}).get("code")
                or ("RESULT_UNKNOWN" if status == "unknown" else "BATCH_ITEM_FAILED")
            )
            batch = self.tasks.fail_current_batch_item(
                parent_task_id=task_id,
                user_subject=user_subject,
                operation_id=operation_id,
                expected_ordinal=int(batch["current_ordinal"]),
                item_state="outcome_unknown" if status == "unknown" else "failed",
                error_code=error_code,
            )
            return {**response, "batch": batch_response(batch)}
        if (
            capability_name != commit_capability
            or status != "succeeded"
        ):
            return {**response, "batch": batch_response(batch)}

        completed_ordinal = int(batch["current_ordinal"])
        completion = self.tasks.complete_current_batch_item(
            parent_task_id=task_id,
            user_subject=user_subject,
            operation_id=operation_id or "batch-item-completed",
            expected_ordinal=completed_ordinal,
            result_summary={
                "workflowApproved": bool(
                    (response.get("result") or {}).get("workflow_approved")
                ),
                "verification": (
                    (response.get("result") or {}).get("verification") or {}
                ),
            },
        )
        batch = completion["batch"]
        next_item = completion.get("nextItem")
        if next_item is None:
            result = dict(response.get("result") or {})
            result["batch"] = batch_response(batch)
            return {
                **response,
                "result": result,
                "batch": batch_response(batch),
                "completedBatchItemOrdinal": completed_ordinal,
            }

        next_arguments = {
            "batch_id": batch["batch_id"],
            "affair_id": next_item["resource_ref"],
            **({} if generic else _batch_item_card_context(batch, next_item)),
        }
        next_response = self.invoke(
            user_subject=user_subject,
            capability_name=batch["capability_name"],
            arguments=next_arguments,
            idempotency_key=(
                f"batch:{batch['batch_id']}:item:{next_item['ordinal']}:prepare"
            ),
            task_id=task_id,
            host_type="batch_coordinator",
            host_run_id=f"batch:{batch['batch_id']}",
        )
        return {
            **next_response,
            "batch": next_response.get("batch") or batch_response(batch),
            "completedBatchItemOrdinal": completed_ordinal,
            "previousOperationId": operation_id,
        }

    def session_status(self, *, user_subject: str, system_id: str = "oa") -> dict:
        session = self.sessions.find(user_subject=user_subject, system_id=system_id)
        if session is None:
            return {
                "protocolVersion": "0.1",
                "status": "not_found",
                "systemId": system_id,
                "userSubject": user_subject,
                "statusSource": "registry",
                "checkedAt": None,
            }
        if session["state"] != "active":
            return {
                **self._session_response(session),
                "statusSource": "registry",
                "checkedAt": None,
            }

        live_check = self._reuse_active_session(
            user_subject=user_subject,
            session=session,
            record_verification=False,
            record_activity=True,
            transition_source="session_status",
        )
        checked_at = _utc_now()
        if live_check is None:
            return {
                **self._session_response(self.sessions.get(session["session_id"])),
                "statusSource": "live",
                "checkedAt": checked_at,
            }
        if live_check.get("status") == "succeeded":
            return {
                **live_check["session"],
                "statusSource": "live",
                "checkedAt": checked_at,
            }
        return {
            **live_check,
            "session": self._session_response(self.sessions.get(session["session_id"])),
            "statusSource": "live",
            "checkedAt": checked_at,
        }

    def inspect_session(self, *, user_subject: str, system_id: str) -> dict:
        """Run a live session check without extending the user's activity lease."""
        session = self.sessions.find(user_subject=user_subject, system_id=system_id)
        if session is None:
            return {
                "protocolVersion": "0.1",
                "status": "not_found",
                "systemId": system_id,
                "userSubject": user_subject,
                "statusSource": "registry",
                "checkedAt": None,
            }
        if session["state"] != "active":
            return {
                **self._session_response(session),
                "statusSource": "registry",
                "checkedAt": None,
            }
        live_check = self._reuse_active_session(
            user_subject=user_subject,
            session=session,
            record_verification=False,
            record_activity=False,
            transition_source="admin_live_check",
        )
        checked_at = _utc_now()
        if live_check is None:
            return {
                **self._session_response(self.sessions.get(session["session_id"])),
                "statusSource": "live",
                "checkedAt": checked_at,
            }
        if live_check.get("status") == "succeeded":
            return {
                **live_check["session"],
                "statusSource": "live",
                "checkedAt": checked_at,
            }
        return {
            **live_check,
            "session": self._session_response(self.sessions.get(session["session_id"])),
            "statusSource": "live",
            "checkedAt": checked_at,
        }
    def start_login(
        self,
        *,
        user_subject: str,
        expected_principal_ref: str | None,
        card_base_url: str,
        ttl_seconds: int = 300,
        system_id: str = "oa",
        task_id: str | None = None,
        continue_after_login: bool = False,
        workspace_login: dict | None = None,
    ) -> dict:
        if task_id:
            self.tasks.get_task(task_id, user_subject=user_subject)
        runtime = self._runtime_for_system(system_id)
        if runtime is None:
            raise ValueError(f"central login is not configured for {system_id}")
        session = self.sessions.find(user_subject=user_subject, system_id=system_id)
        if session is None:
            if not expected_principal_ref:
                raise ValueError(
                    "expected downstream principal is required for a new session"
                )
            session = self.sessions.get_or_create(
                user_subject=user_subject,
                system_id=system_id,
                expected_principal_ref=expected_principal_ref,
            )
        elif expected_principal_ref:
            session = self.sessions.get_or_create(
                user_subject=user_subject,
                system_id=system_id,
                expected_principal_ref=expected_principal_ref,
            )
        expected = str(session.get("expected_principal_ref") or "").strip()
        if not expected:
            raise ValueError("expected downstream principal is not configured")

        if session["state"] == "active":
            reuse_response = self._reuse_active_session(
                user_subject=user_subject,
                session=session,
                transition_source="login_reuse",
            )
            if reuse_response is not None:
                return reuse_response
            session = self.sessions.get(session["session_id"])

        return self._create_login_challenge(
            session=session,
            expected_principal_ref=expected,
            card_base_url=card_base_url,
            ttl_seconds=ttl_seconds,
            task_id=task_id,
            continue_after_login=continue_after_login,
            workspace_login=workspace_login,
        )

    def _reuse_active_session(
        self,
        *,
        user_subject: str,
        session: dict,
        record_verification: bool = True,
        record_activity: bool = True,
        record_keepalive: bool = False,
        transition_source: str = "session_reuse",
    ) -> dict | None:
        runtime = self._runtime_for_system(session["system_id"])
        if runtime is None:
            return _session_check_unavailable_response(
                user_subject,
                session,
                diagnostics=f"system is not configured: {session['system_id']}",
            )
        adapter, selected_worker_factory = runtime
        with self._session_lock(session["session_id"]):
            session = self.sessions.get(session["session_id"])
            if session["state"] != "active":
                return None
            try:
                state = self.session_states.load(session["session_id"])
            except SessionStateAccessDenied:
                return _session_runtime_mismatch_response(user_subject, session)
            except SessionSecretError:
                return _session_state_unavailable_response(user_subject, session)
            if state is None:
                self.sessions.mark_expired(
                    session["session_id"],
                    "Encrypted session state is missing.",
                    source=transition_source,
                )
                return None

            try:
                probe_session = adapter.probe_session
                if record_keepalive:
                    probe_session = getattr(adapter, "keepalive_session", probe_session)
                    if (session["system_id"] == "oa" and
                            _oa_deferred(session, self.sessions.latest_event(session["session_id"]))):
                        probe_session = getattr(adapter, "recheck_keepalive_session", probe_session)
                request_only = self._oa_request_compatible(session, selected_worker_factory, state)
                # Only a confirmed login failure in the original profile may
                # expire an active session. A transient failure stays deferred.
                for direct in ((True, False) if request_only else (False,)):
                    factory = partial(selected_worker_factory, request_only=True) if direct else selected_worker_factory
                    with factory(session, adapter) as worker:
                        worker.restore_session_state(state)
                        try:
                            probe = probe_session(worker)
                        except AdapterLoginRequired:
                            if direct:
                                continue
                            raise
                        self.session_states.save(session["session_id"], worker.capture_session_state())
                        break
            except AdapterLoginRequired as exc:
                self.sessions.mark_expired(
                    session["session_id"],
                    str(exc),
                    source=transition_source,
                )
                self.session_states.delete(session["session_id"])
                return None
            except AdapterSessionCheckUnavailable as exc:
                self.sessions.record_event(
                    session["session_id"],
                    event_type="check_deferred",
                    source=transition_source,
                    reason=str(exc),
                )
                if record_activity:
                    session = self.sessions.touch_activity(session["session_id"])
                return _session_check_unavailable_response(
                    user_subject,
                    session,
                    diagnostics=str(exc),
                )
            except SessionStateAccessDenied:
                return _session_runtime_mismatch_response(user_subject, session)
            except SessionSecretError:
                return _session_state_unavailable_response(user_subject, session)
            except Exception as exc:
                self.sessions.record_event(
                    session["session_id"],
                    event_type="check_deferred",
                    source=transition_source,
                    reason=f"{exc.__class__.__name__}: {exc}",
                )
                if record_activity:
                    session = self.sessions.touch_activity(session["session_id"])
                return _session_check_unavailable_response(
                    user_subject,
                    session,
                    diagnostics=f"{exc.__class__.__name__}: {exc}",
                )

            if probe.get("session_recovery"):
                self.sessions.record_event(
                    session["session_id"],
                    event_type="session_recovered",
                    source=transition_source,
                    reason=(
                        "Downstream application session was renewed through the "
                        f"existing {probe['session_recovery']} identity session."
                    ),
                )
            if record_verification:
                session = self.sessions.activate(
                    session["session_id"],
                    observed_principal_ref=session.get("downstream_principal_ref"),
                    source=transition_source,
                )
            elif record_activity:
                session = self.sessions.touch_activity(session["session_id"])
            elif record_keepalive:
                session = self.sessions.record_keepalive(session["session_id"])
            else:
                session = self.sessions.get(session["session_id"])
            return {
                "protocolVersion": "0.1",
                "status": "succeeded",
                "sessionId": session["session_id"],
                "session": self._session_response(session),
                "result": {
                    "authenticated": True,
                    "templateCount": probe.get("template_count"),
                    "transport": probe["transport"],
                },
                "nextAction": None,
                "reused": True,
            }

    def run_session_keepalive_cycle(
        self,
        *,
        activity_lease_seconds: float,
        now: datetime | None = None,
    ) -> dict:
        if activity_lease_seconds <= 0:
            raise ValueError("activity lease must be positive")
        checked_at = _as_utc(now or datetime.now(timezone.utc))
        active_sessions = self.sessions.list_active()
        from . import conversation_media
        from .store_transactions import store_transaction
        with store_transaction(self.workspace) as db:
            conversation_media.sweep(db, checked_at.timestamp())
        summary = {
            "checkedAt": checked_at.isoformat(),
            "activeSessions": len(active_sessions),
            "eligibleSessions": 0,
            "keptAlive": 0,
            "expired": 0,
            "deferred": 0,
            "outsideLease": 0,
            "inactive": 0,
            "issues": [],
            "expiredTimelineAttachments": self.timeline_attachments.prune_expired(
                now=checked_at
            ),
        }
        lease = timedelta(seconds=activity_lease_seconds)
        for session in active_sessions:
            if self._runtime_for_system(session["system_id"]) is None:
                summary["inactive"] += 1
                continue
            last_activity = _parse_utc(session.get("last_user_activity_at"))
            if last_activity is None or checked_at - last_activity > lease:
                summary["outsideLease"] += 1
                continue
            summary["eligibleSessions"] += 1
            response = self._reuse_active_session(
                user_subject=session["user_subject"],
                session=session,
                record_verification=False,
                record_activity=False,
                record_keepalive=True,
                transition_source="keepalive",
            )
            if response is None:
                current = self.sessions.get(session["session_id"])
                if current["state"] == "expired":
                    summary["expired"] += 1
                    summary["issues"].append(
                        {
                            "userSubject": session["user_subject"],
                            "systemId": session["system_id"],
                            "outcome": "expired",
                            "diagnostics": current.get("last_error"),
                        }
                    )
                else:
                    summary["inactive"] += 1
                    summary["issues"].append(
                        {
                            "userSubject": session["user_subject"],
                            "systemId": session["system_id"],
                            "outcome": "inactive",
                            "diagnostics": current.get("last_error"),
                        }
                    )
            elif response.get("status") == "succeeded":
                summary["keptAlive"] += 1
            else:
                summary["deferred"] += 1
                error = response.get("error")
                result = response.get("result")
                summary["issues"].append(
                    {
                        "userSubject": session["user_subject"],
                        "systemId": session["system_id"],
                        "outcome": "deferred",
                        "errorCode": (
                            error.get("code") if isinstance(error, dict) else None
                        ),
                        "diagnostics": (
                            result.get("diagnostics")
                            if isinstance(result, dict)
                            else (
                                error.get("message")
                                if isinstance(error, dict)
                                else None
                            )
                        ),
                    }
                )
        signal_status = (
            "failed"
            if summary["eligibleSessions"] and not summary["keptAlive"] and summary["expired"]
            else "degraded"
            if summary["expired"] or summary["deferred"] or summary["issues"]
            else "succeeded"
        )
        self.runtime_governance.record_signal(
            signal_type="session.keepalive.cycle",
            source="central_service",
            status=signal_status,
            value={
                key: value
                for key, value in summary.items()
                if key not in {"issues"}
            },
            observed_at=summary["checkedAt"],
        )
        for issue in summary["issues"]:
            self.runtime_governance.record_signal(
                signal_type="session.keepalive.issue",
                source="central_service",
                status=str(issue.get("outcome") or "degraded"),
                system_id=str(issue.get("systemId") or "") or None,
                user_subject=str(issue.get("userSubject") or "") or None,
                value={
                    "outcome": issue.get("outcome"),
                    "errorCode": issue.get("errorCode"),
                    "diagnostics": issue.get("diagnostics"),
                },
                observed_at=summary["checkedAt"],
            )
        return summary

    def _create_login_challenge(
        self,
        *,
        session: dict,
        expected_principal_ref: str,
        card_base_url: str,
        ttl_seconds: int,
        task_id: str | None = None,
        continue_after_login: bool = False,
        workspace_login: dict | None = None,
    ) -> dict:
        adapter = self.adapter_for_system(session["system_id"])
        contract = adapter.authentication_contract()
        challenge, reused = self.challenges.create_or_reuse(
            user_subject=session["user_subject"],
            system_id=session["system_id"],
            system_name=contract["system_name"],
            session_id=session["session_id"],
            expected_principal_ref=expected_principal_ref,
            origin=contract["origin"],
            page_fingerprint=contract["page_fingerprint"],
            nonce=None,
            fields=contract["fields"],
            card_base_url=card_base_url,
            ttl_seconds=ttl_seconds,
            challenge_type=(
                "interactive_browser_login"
                if contract.get("authentication_mode") == "interactive_browser"
                else "legacy_form_login"
            ),
        )
        interaction = self._credential_interaction(
            challenge, task_id=task_id, continue_after_login=continue_after_login, workspace_login=workspace_login,
        )
        return {
            "protocolVersion": "0.1",
            "status": "requires_user_action",
            "sessionId": session["session_id"],
            "challenge": challenge_response(challenge),
            "nextAction": {
                "type": "open_authentication_card",
                "interactionId": interaction["interactionId"],
                "challengeId": challenge["challenge_id"],
                "cardUrl": challenge["card_url"],
                "interaction": interaction,
            },
            "interaction": interaction,
            "reused": reused,
        }

    def get_operation(self, *, user_subject: str, operation_id: str) -> dict:
        operation = self.operations.get(operation_id)
        if operation["user_subject"] != user_subject:
            raise KeyError(f"operation not found: {operation_id}")
        self.user_grants.require_capability(user_subject, operation["capability_name"], operation.get("input_summary"))
        if operation["capability_name"] == "oa.template.list" and isinstance(operation.get("result"), dict):
            operation = {**operation, "result": self.user_grants.filter_templates(user_subject, operation["result"])}
        task_id = self.tasks.task_id_for_operation(
            operation_id,
            user_subject=user_subject,
        )
        return {
            "protocolVersion": "0.1",
            "operation": {
                **operation_response(operation),
                "taskId": task_id,
            },
        }

    def list_operations(self, *, user_subject: str, limit: int = 100) -> dict:
        operations = self.operations.list(user_subject=user_subject, limit=limit)
        visible = []
        for operation in operations:
            try:
                self.user_grants.require_capability(user_subject, operation["capability_name"], operation.get("input_summary"))
                if operation["capability_name"] == "oa.template.list" and isinstance(operation.get("result"), dict):
                    operation = {**operation, "result": self.user_grants.filter_templates(user_subject, operation["result"])}
            except PermissionError:
                continue
            visible.append(operation)
        operations = visible
        return {
            "protocolVersion": "0.1",
            "count": len(operations),
            "operations": [
                {
                    **operation_response(operation),
                    "taskId": self.tasks.task_id_for_operation(
                        operation["operation_id"],
                        user_subject=user_subject,
                    ),
                }
                for operation in operations
            ],
        }

    def _observe_task_interaction_trace(
        self,
        *,
        task_id: str,
        user_subject: str,
        record: dict,
        interaction: dict,
    ) -> None:
        governance = getattr(self, "runtime_governance", None)
        if governance is None:
            return
        trace = governance.trace_for_task(
            task_id,
            user_subject=user_subject,
        )
        if trace is not None:
            governance.observe_interaction(
                trace_id=trace["trace_id"],
                interaction_id=str(interaction["interactionId"]),
                interaction_type=str(interaction.get("type") or "unknown"),
                state=str(interaction.get("state") or "pending"),
                system_id=record.get("system_id"),
            )

    def get_interaction(self, *, user_subject: str, interaction_id: str) -> dict:
        record, _resource, interaction = self._load_interaction(
            user_subject=user_subject,
            interaction_id=interaction_id,
        )
        if record.get("operation_id"):
            operation = self.operations.get(record["operation_id"])
            self.user_grants.require_capability(user_subject, operation["capability_name"], operation.get("input_summary"))
        task_id = self.tasks.task_id_for_interaction(
            interaction_id,
            user_subject=user_subject,
        )
        if task_id:
            self.tasks.link_interaction(
                task_id=task_id,
                user_subject=user_subject,
                interaction_record=record,
                interaction=interaction,
            )
            if interaction["state"] in {
                "completed",
                "declined",
                "expired",
                "failed",
                "superseded",
            }:
                CentralCapabilityService._observe_task_interaction_trace(
                    self,
                    task_id=task_id,
                    user_subject=user_subject,
                    record=record,
                    interaction=interaction,
                )
            if interaction["state"] in {
                "declined",
                "expired",
                "failed",
                "superseded",
            }:
                self.task_plan_runtime.handle_terminal_interaction(
                    user_subject=user_subject,
                    interaction_id=interaction_id,
                    interaction_state=interaction["state"],
                )
                batch = self.tasks.get_batch_for_task(
                    parent_task_id=task_id,
                    user_subject=user_subject,
                )
                if batch is not None and batch["state"] in {
                    "running",
                    "waiting_user",
                    "paused",
                }:
                    current_ordinal = int(batch["current_ordinal"])
                    current_item = next(
                        (
                            item
                            for item in batch.get("items") or []
                            if int(item["ordinal"]) == current_ordinal
                        ),
                        None,
                    )
                    if (
                        current_item is not None
                        and current_item.get("interaction_id") == interaction_id
                    ):
                        self.tasks.fail_current_batch_item(
                            parent_task_id=task_id,
                            user_subject=user_subject,
                            operation_id=record.get("operation_id"),
                            expected_ordinal=current_ordinal,
                            expected_interaction_id=interaction_id,
                            item_state=(
                                "canceled"
                                if interaction["state"] == "declined"
                                else interaction["state"]
                            ),
                            error_code=f"INTERACTION_{interaction['state'].upper()}",
                        )
        return {
            "protocolVersion": "0.1",
            "interaction": {
                **interaction,
                "taskId": task_id,
            },
        }

    def present_interaction(
        self,
        *,
        user_subject: str,
        agent_host: str,
        endpoint_key: str,
        interaction_id: str,
        continuous_flow: bool = False,
        host_instance_id: str | None = None,
        token_id: str | None = None,
        pairing_protocol: Any = None,
    ) -> dict:
        endpoint = self.tasks.endpoint_for_key(
            user_subject=user_subject,
            agent_host=agent_host,
            endpoint_key=endpoint_key,
        )
        grant = None
        if agent_host in PRIVATE_BOT_HOSTS and endpoint["client_type"] == "telegram" and host_instance_id:
            if endpoint["state"] != "active" or (token_id and endpoint["token_id"] != token_id):
                raise PermissionError("An active original private Telegram endpoint is required")
            from agentbridge.core.endpoint_instances import endpoint_instances, instance_key
            from agentbridge.workspace.telegram_pair_migration import grant_generation, private_telegram_allowed
            with self.tasks._connect() as db:
                owner = endpoint_instances(db, user_subject).get(endpoint["endpoint_id"])
                if owner != instance_key(agent_host, host_instance_id):
                    raise PermissionError("The original host registration and endpoint must still match")
                if not private_telegram_allowed(
                    db, agent_host, user_subject, host_instance_id,
                    endpoint, token_id or endpoint["token_id"], pairing_protocol,
                ):
                    raise PermissionError("Current private Telegram pairing and protocol required")
                if agent_host == "nanobot":
                    grant = grant_generation(
                        db, user_subject, host_instance_id,
                        endpoint["account_id"], endpoint["external_subject"],
                    )
        record, resource, interaction = self._load_interaction(
            user_subject=user_subject,
            interaction_id=interaction_id,
        )
        if record.get("operation_id"):
            operation = self.operations.get(record["operation_id"])
            self.user_grants.require_capability(user_subject, operation["capability_name"], operation.get("input_summary"))
        task_id = self.tasks.task_id_for_interaction(
            interaction_id,
            user_subject=user_subject,
        )
        if grant is not None:
            from agentbridge.core.actionable_results import _date
            if task_id:
                task = self.tasks.get_task(task_id, user_subject=user_subject)
                if _date(task["created_at"]).timestamp() <= grant["confirmed_at"]:
                    raise PermissionError("The interaction belongs to an earlier pairing generation")
            elif _date(record["created_at"]).timestamp() <= grant["confirmed_at"]:
                raise PermissionError("The interaction belongs to an earlier pairing generation")
        return {
            "protocolVersion": "0.1",
            "status": "succeeded",
            "interaction": {
                **self._present_interaction_for_endpoint(
                    record=record,
                    resource=resource,
                    interaction=interaction,
                    endpoint=endpoint,
                    continuous_flow=continuous_flow,
                ),
                "taskId": task_id,
            },
            "endpoint": endpoint_response(endpoint),
        }

    def _audit_quiet_claim(self, connection, delivery, endpoint):
        """The quiet ACK cannot be claimed again after commit. Record its evidence in the same transaction."""
        trace = self.runtime_governance.trace_for_task(delivery["task_id"], user_subject=delivery["user_subject"],
                                                       connection=connection)
        if trace is None:
            return
        metadata = {"endpointId": endpoint["endpoint_id"], "clientType": endpoint["client_type"],
                    "attemptCount": delivery["attempt_count"]}
        for stage, details in (("delivery.claimed", {"payloadType": delivery["payload_type"]}),
                               ("delivery.result", {"deliveryState": "acknowledged"})):
            self.runtime_governance.record_stage_once(trace_id=trace["trace_id"], stage=stage, status="succeeded",
                delivery_id=delivery["delivery_id"], delivery_attempt=delivery["attempt_count"], connection=connection,
                side_effect_boundary=trace["side_effect_boundary"], metadata={**metadata, **details})

    def claim_host_notifications(
        self,
        *,
        user_subject: str,
        agent_host: str,
        endpoint_key: str,
        limit: int = 10,
        lease_seconds: int = 30,
        host_instance_id: str | None = None,
        include_workspace_chat: bool = False,
        include_business_watch: bool = False,
        include_task_files: bool = False,
        include_oa_digest: bool = False,
        include_workspace_result_views: bool = False,
        query_token_id: str | None = None,
        notification_token_id: str | None = None,
        media_token_id: str | None = None,
        pairing_token_id: str | None = None,
        pairing_protocol: int | None = None,
        quiet_pairing_ref: str | None = None,
        quiet_token_id: str | None = None,
    ) -> dict:
        endpoint = self.tasks.endpoint_for_key(
            user_subject=user_subject,
            agent_host=agent_host,
            endpoint_key=endpoint_key,
        )
        if notification_token_id and host_instance_id:
            from . import telegram_notification_delivery
            telegram_notification_delivery.activate(self,user_subject,agent_host,host_instance_id,endpoint_key,notification_token_id, pairing_protocol=pairing_protocol)
        media_items = []
        if media_token_id and host_instance_id:
            from . import workspace_media_delivery
            media_items = workspace_media_delivery.claim(self, user_subject, agent_host, host_instance_id,
                endpoint_key, media_token_id, min(limit, 4), lease_seconds, pairing_protocol=pairing_protocol)
        deliveries = self.tasks.claim_outbox(
            user_subject=user_subject,
            endpoint_id=endpoint["endpoint_id"],
            limit=limit-len(media_items),
            lease_seconds=lease_seconds,
            host_instance_id=host_instance_id,
            include_workspace_chat=include_workspace_chat,
            **({"pairing_token_id": pairing_token_id, "pairing_protocol": pairing_protocol} if pairing_token_id else {}),
            **({"include_business_watch": True} if include_business_watch else {}),
            **({"include_task_files": True} if include_task_files else {}),
            **({"include_oa_digest": True} if include_oa_digest else {}),
            **({"include_workspace_result_views": True} if include_workspace_result_views else {}),
            **({"quiet_pairing_ref": quiet_pairing_ref, "quiet_token_id": quiet_token_id, "audit_quiet": self._audit_quiet_claim}
               if quiet_pairing_ref is not None else {}),
        ) if len(media_items) < limit else []
        notifications = list(media_items)
        quiet_count = 0
        for delivery in deliveries:
            if quiet_pairing_ref is not None and delivery["state"] == "acknowledged":
                quiet_count += 1
                continue
            if delivery["payload_type"] == "workspace_result_view":
                notifications.append({"deliveryMode": "workspace_result_view", "sourceTaskId": delivery["task_id"],
                    "deliveryId": delivery["delivery_id"], "attemptCount": delivery["attempt_count"]})
                continue
            trace = (
                self.runtime_governance.trace_for_task(
                    delivery["task_id"], user_subject=user_subject
                )
                if delivery.get("task_id")
                else None
            )
            if trace is not None:
                self.runtime_governance.record_stage_once(
                    trace_id=trace["trace_id"],
                    stage="delivery.claimed",
                    status="succeeded",
                    delivery_id=delivery["delivery_id"],
                    side_effect_boundary=trace["side_effect_boundary"],
                    metadata={
                        "endpointId": endpoint["endpoint_id"],
                        "clientType": endpoint.get("client_type"),
                        "attemptCount": delivery["attempt_count"],
                        "payloadType": delivery.get("payload_type"),
                    },
                )
            event = delivery["payload"]
            from agentbridge.core.business_watch_notifications import WATCH_EVENT_TYPES, validate_watch_delivery
            if event.get('eventType') in WATCH_EVENT_TYPES:
                validated=validate_watch_delivery(self,delivery)
                if validated is None:
                    self.tasks.acknowledge_outbox(user_subject=user_subject,endpoint_id=endpoint['endpoint_id'],
                        delivery_id=delivery['delivery_id'],succeeded=False,terminal_failure=True,
                        expected_attempt_count=delivery['attempt_count'])
                    continue
                event = {**{k:event[k] for k in ('eventId','taskId','eventType')},
                         'payload':{k:event['payload'][k] for k in ('watchId','sequence')}}
                notifications.append({'deliveryId':delivery['delivery_id'],'attemptCount':delivery['attempt_count'],
                    'task':task_response(self.tasks.get_task(delivery['task_id'],user_subject=user_subject)),
                    'event':event,'deliveryMode':'business_watch','interaction':None,'artifact':None,
                    'message':None,'watchId':validated['watchId']})
                continue
            if delivery["payload_type"] == "timeline_message":
                if agent_host in PRIVATE_BOT_HOSTS:
                    event = {key: value for key, value in event.items() if key != "pairProof"}
                scheduled = "targetEndpointBinding" in event
                if scheduled:
                    from agentbridge.core.oa_daily_digest import is_current_digest_destination

                    if not is_current_digest_destination(self, delivery):
                        self.tasks.acknowledge_outbox(
                            user_subject=user_subject, endpoint_id=endpoint["endpoint_id"],
                            delivery_id=delivery["delivery_id"], succeeded=False,
                            retry_after_seconds=300, expected_attempt_count=delivery["attempt_count"],
                            terminal_failure=(delivery["attempt_count"] > 1
                                              or str(event["targetEndpointBinding"]).startswith("taihua-log:")),
                        )
                        continue
                    event = {key: value for key, value in event.items() if key != "targetEndpointBinding"}
                notifications.append(
                    {
                        "deliveryId": delivery["delivery_id"],
                        "attemptCount": delivery["attempt_count"],
                        "task": None,
                        "event": None,
                        "deliveryMode": "timeline_message",
                        "interaction": None,
                        # These validated publications already start with a business title.
                        **({"scheduled": True} if scheduled else {}),
                        "message": event["text"] if scheduled else _timeline_notification_message(event),
                        "timeline": event,
                        "attachments": list(event.get("attachments") or []),
                    }
                )
                continue
            task = self.tasks.get_task(
                delivery["task_id"],
                user_subject=user_subject,
            )
            item = {
                "deliveryId": delivery["delivery_id"],
                "attemptCount": delivery["attempt_count"],
                "task": task_response(task),
                "event": event,
                "deliveryMode": "no_op",
                "interaction": None,
                "artifact": None,
                "message": None,
            }
            command = (task.get("summary") or {}).get("command") or {}
            if (event.get("eventType") == "task.prepare.requested" and command.get("originKind") == "telegram"
                    and task["origin_endpoint_id"] == endpoint["endpoint_id"]
                    and command.get("commandKey") == (event.get("payload") or {}).get("commandKey")):
                item["deliveryMode"] = "prepared_command"
                item["event"] = {**event, "payload": {"commandKey": command["commandKey"]}}
            elif (agent_host in PRIVATE_BOT_HOSTS and endpoint["client_type"] == "telegram"
                  and endpoint["endpoint_id"] == task["origin_endpoint_id"] and event.get("artifactPairProof")
                  and event.get("eventType") == "task.artifact.ready"):
                # A claim is a hint. File bytes require a fresh, fenced validation.
                item["deliveryMode"] = "artifact"
                item["event"] = {"eventType": "task.artifact.ready"}
                item["artifact"] = {"artifactId": event["payload"]["artifactId"]}
            elif task["origin_endpoint_id"] == endpoint["endpoint_id"]:
                item["deliveryMode"] = "origin_handled"
            elif event.get("eventType") == "task.artifact.ready":
                # Protected CSV URLs require a Workspace session. Companion
                # notifications cannot fetch them as anonymous media or send
                # them through the generic certificate-link fallback.
                if (event.get("payload") or {}).get("artifactType") not in {"taihua_personal_csv", "database_csv"}:
                    item["deliveryMode"] = "artifact"
                    item["artifact"] = _artifact_notification(event)
            elif event.get("eventType") == "task.interaction.waiting":
                interaction_id = (event.get("payload") or {}).get(
                    "interactionId"
                )
                if interaction_id:
                    try:
                        record, resource, interaction = self._load_interaction(
                            user_subject=user_subject,
                            interaction_id=interaction_id,
                        )
                    except (KeyError, InteractionIntegrityError):
                        interaction = None
                    can_open_interaction = (
                        "trusted_interaction"
                        in set(endpoint.get("capabilities") or [])
                    )
                    if (
                        can_open_interaction
                        and interaction is not None
                        and interaction["state"] in {"pending", "processing"}
                    ):
                        item["deliveryMode"] = "trusted_interaction"
                        item["interaction"] = (
                            self._present_interaction_for_endpoint(
                                record=record,
                                resource=resource,
                                interaction=interaction,
                                endpoint=endpoint,
                            )
                        )
                    else:
                        item["deliveryMode"] = "status"
                        item["message"] = _task_notification_message(
                            task,
                            event,
                        )
            elif event.get("eventType") == "plan.result.ready":
                plan = self.task_plans.get_for_task(
                    parent_task_id=task["task_id"],
                    user_subject=user_subject,
                )
                projection = plan.get("result_projection") if plan else None
                if isinstance(projection, dict):
                    item["deliveryMode"] = "plan_result"
                    item["planResult"] = projection
                    item["message"] = _plan_result_notification_message(
                        task,
                        projection,
                    )
                else:
                    item["deliveryMode"] = "status"
                    item["message"] = _task_notification_message(task, event)
            elif event.get("eventType") in {
                "task.created",
                "task.operation.linked",
                "task.operation.running",
                "task.interaction.completed",
                "task.interaction.expired",
                "task.interaction.failed",
                "task.interaction.superseded",
                "task.canceled",
                "task.completed",
                "task.operation.succeeded",
                "task.operation.failed",
                "task.operation.outcome_unknown",
            }:
                item["deliveryMode"] = "status"
                item["message"] = _task_notification_message(task, event)
            elif str(event.get("eventType") or "").startswith("plan."):
                item["deliveryMode"] = "status"
                item["message"] = _task_notification_message(task, event)
            notifications.append(item)
        if notification_token_id and host_instance_id and len(notifications) < limit:
            notifications.extend(telegram_notification_delivery.claim(self,user_subject,agent_host,host_instance_id,
                endpoint_key,notification_token_id,limit-len(notifications),lease_seconds, pairing_protocol=pairing_protocol))
        if query_token_id and host_instance_id and len(notifications) < limit:
            from . import workspace_query_delivery, workspace_text_delivery
            space = limit - len(notifications)
            text_items = workspace_text_delivery.claim(self, user_subject, agent_host, host_instance_id,
                                                      endpoint_key, query_token_id, space, lease_seconds, pairing_protocol=pairing_protocol)
            notifications.extend(text_items)
            if space > len(text_items):
                notifications.extend(workspace_query_delivery.claim(self, user_subject, agent_host, host_instance_id,
                    endpoint_key, query_token_id, space - len(text_items), lease_seconds, pairing_protocol=pairing_protocol))
        return {
            "protocolVersion": "0.1",
            "status": "succeeded",
            "count": len(notifications),
            **({"quietAcknowledged": quiet_count} if quiet_pairing_ref is not None else {}),
            "endpoint": endpoint_response(endpoint),
            "notifications": [{**item, "requiresRouteCheck": True} for item in notifications],
        }

    def validate_host_notification(self,*,user_subject,agent_host,endpoint_key,delivery_id,attempt_count,host_instance_id=None,
                                   include_artifact=False,lookup_acknowledged_task=False,token_id=None,pairing_protocol=None):
        endpoint=self.tasks.endpoint_for_key(user_subject=user_subject,agent_host=agent_host,endpoint_key=endpoint_key)
        delivery=self.tasks.get_delivery(delivery_id)
        if delivery['user_subject']!=user_subject or delivery['endpoint_id']!=endpoint['endpoint_id']:
            raise PermissionError('Notification does not belong to this endpoint')
        if lookup_acknowledged_task:
            from agentbridge.workspace.telegram_pilot_identity import historical_private_binding, historical_task_matches

            # Historical lookup never authorizes a send or exposes the old notification payload.
            denied = {"allowed": False}
            if (include_artifact or agent_host not in PRIVATE_BOT_HOSTS or endpoint["client_type"] != "telegram"
                    or not host_instance_id or type(attempt_count) is not int or not 1 <= attempt_count <= 5
                    or delivery["attempt_count"] != attempt_count or delivery["state"] != "acknowledged"
                    or not delivery.get("acknowledged_at") or delivery["payload_type"] != "task_event"
                    or delivery["payload"].get("eventType") not in {
                        "task.completed", "task.operation.succeeded", "task.failed", "task.operation.failed",
                        "task.canceled", "task.operation.outcome_unknown", "task.interaction.expired",
                        "task.interaction.superseded", "task.interaction.failed", "plan.completed",
                        "plan.canceled", "plan.step.failed", "plan.outcome_unknown",
                    } or not self.tasks.notification_route_allowed(user_subject=user_subject,
                            endpoint_id=endpoint["endpoint_id"], delivery_id=delivery_id, host_instance_id=host_instance_id)):
                return denied
            task = self.tasks.get_task(delivery["task_id"], user_subject=user_subject)
            scope = historical_private_binding(self, endpoint, host_instance_id)
            if not historical_task_matches(task, endpoint, scope, exact_receipt=True):
                return denied
            return {**denied, "acknowledgedTaskId": task["task_id"]}
        if (type(attempt_count) is not int or delivery['state']!='delivering'
            or delivery['attempt_count']!=attempt_count
            or datetime.fromisoformat(delivery['next_attempt_at'])<=datetime.now(timezone.utc)):
            return {'allowed':False,'stale':True}
        if not self.tasks.notification_route_allowed(user_subject=user_subject,endpoint_id=endpoint["endpoint_id"],
                                                    delivery_id=delivery_id,host_instance_id=host_instance_id):
            return {"allowed":False,"stale":True}
        if agent_host in PRIVATE_BOT_HOSTS and endpoint["client_type"] == "telegram" and host_instance_id:
            from agentbridge.workspace.telegram_pair_migration import private_telegram_allowed
            with self.tasks._connect() as db:
                if not private_telegram_allowed(
                    db, agent_host, user_subject, host_instance_id,
                    endpoint, token_id or endpoint["token_id"], pairing_protocol,
                ):
                    return {"allowed": False, "stale": True}
        if delivery["payload_type"] == "workspace_result_view":
            return {"allowed": False}
        if delivery["payload"].get("artifactPairProof"):
            from agentbridge.core.telegram_artifacts import authorized_artifact
            return authorized_artifact(self, delivery, endpoint, host_instance_id, with_body=include_artifact)
        if include_artifact:
            return {"allowed": False}
        if delivery["payload_type"] == "timeline_message" and "targetEndpointBinding" in delivery["payload"]:
            from agentbridge.core.oa_daily_digest import is_current_digest_destination
            return {"allowed": is_current_digest_destination(self, delivery)}
        from agentbridge.core.business_watch_notifications import validate_watch_delivery, WATCH_EVENT_TYPES
        if delivery['payload'].get('eventType') not in WATCH_EVENT_TYPES:
            return {"allowed": True}
        value=validate_watch_delivery(self,delivery,issue=True)
        return {'allowed':False} if value is None else {'allowed':True,**value}

    def acknowledge_host_notification(
        self,
        *,
        user_subject: str,
        agent_host: str,
        endpoint_key: str,
        delivery_id: str,
        succeeded: bool,
        retry_after_seconds: int = 5,
        defer_until_activity: bool = False,
        attempt_count: int | None = None,
        host_instance_id: str | None = None,
        artifact_outcome: str | None = None,
        watch_outcome: str | None = None,
        telegram_message_id: int | None = None,
    ) -> dict:
        endpoint = self.tasks.endpoint_for_key(
            user_subject=user_subject,
            agent_host=agent_host,
            endpoint_key=endpoint_key,
        )
        if (
            defer_until_activity
            and str(endpoint.get("client_type") or "").lower()
            not in ACTIVITY_GATED_CLIENT_TYPES
        ):
            raise ValueError(
                "endpoint does not support activity-gated notification delivery"
            )
        pending=self.tasks.get_delivery(delivery_id)
        if pending['user_subject']!=user_subject or pending['endpoint_id']!=endpoint['endpoint_id']:
            raise PermissionError('Notification does not belong to this endpoint')
        if host_instance_id and not self.tasks.notification_route_allowed(
                user_subject=user_subject, endpoint_id=endpoint["endpoint_id"], delivery_id=delivery_id,
                host_instance_id=host_instance_id):
            raise PermissionError("Notification does not belong to this host instance")
        if pending["payload_type"] == "workspace_result_view":
            raise PermissionError("A Workspace result card requires its dedicated paired endpoint receipt")
        if pending["payload"].get("artifactPairProof") and succeeded and artifact_outcome is None:
            raise ValueError("Task file requires a confirmed Telegram receipt")
        if artifact_outcome is not None:
            if (artifact_outcome not in {"attachment_sent", "delivery_unknown"} or not host_instance_id
                    or succeeded != (artifact_outcome == "attachment_sent") or pending["state"] != "delivering"
                    or attempt_count != pending["attempt_count"]
                    or datetime.fromisoformat(pending["next_attempt_at"]) <= datetime.now(timezone.utc)):
                raise ValueError("Invalid task file receipt")
            if agent_host in PRIVATE_BOT_HOSTS:
                if not pending["payload"].get("artifactPairProof") or endpoint["client_type"] != "telegram":
                    raise ValueError("Invalid task file receipt")
                self.report_host_artifact_delivery(user_subject=user_subject, agent_host=agent_host, task_id=pending["task_id"],
                    delivery_ref=delivery_id, channel="telegram", files=[{"artifact_id": pending["payload"]["payload"]["artifactId"],
                        "state": "attachment_sent" if succeeded else "failed", "attempt_count": 1,
                        "error_code": None if succeeded else "TELEGRAM_DELIVERY_UNKNOWN"}])
            elif agent_host == "openclaw":
                if pending["payload_type"] != "task_event" or pending["payload"].get("eventType") != "task.artifact.ready":
                    raise ValueError("Invalid task file receipt")
            else:
                raise ValueError("Invalid task file receipt")
        from agentbridge.core.business_watch_notifications import WATCH_EVENT_TYPES, validate_watch_delivery
        watch_delivery=pending['payload'].get('eventType') in WATCH_EVENT_TYPES
        if watch_outcome is not None and (not watch_delivery or succeeded
                or watch_outcome not in ("not_sent", "delivery_unknown")
                or watch_outcome == "delivery_unknown" and defer_until_activity):
            raise ValueError("Invalid watch notification outcome")
        if watch_delivery:
            if type(attempt_count) is not int or not 1<=attempt_count<=5:
                raise ValueError('Watch notification acknowledgement requires its current attempt count')
            if not succeeded and validate_watch_delivery(self,pending) is None:
                watch_outcome, defer_until_activity = "revoked", False
        scheduled = (pending["payload_type"] == "timeline_message" and
                     "targetEndpointBinding" in pending["payload"])
        if telegram_message_id is not None:
            if (not scheduled or not succeeded or not host_instance_id or endpoint["client_type"] != "telegram"
                    or type(telegram_message_id) is not int or not 0 < telegram_message_id < 2**53
                    or type(attempt_count) is not int or attempt_count != 1):
                raise ValueError("Invalid scheduled Telegram receipt")
        delivery = self.tasks.acknowledge_outbox(
            user_subject=user_subject,
            endpoint_id=endpoint["endpoint_id"],
            delivery_id=delivery_id,
            succeeded=succeeded,
            retry_after_seconds=retry_after_seconds,
            defer_until_activity=defer_until_activity,
            expected_attempt_count=attempt_count if (
                watch_delivery or scheduled or artifact_outcome is not None or agent_host in PRIVATE_BOT_HOSTS) else None,
            **({"service_message_id": telegram_message_id} if telegram_message_id is not None else {}),
            **({"watch_ack": watch_outcome or "legacy"} if watch_delivery else {}),
            terminal_failure=artifact_outcome == "delivery_unknown",
        )
        if delivery.get("task_id"):
            trace = self.runtime_governance.trace_for_task(
                delivery["task_id"], user_subject=user_subject
            )
            if trace is not None:
                delivery_state = str(delivery.get("state") or "failed")
                span_status = (
                    "succeeded"
                    if delivery_state == "acknowledged"
                    else "waiting"
                    if delivery_state in {"deferred", "pending"}
                    else "failed"
                )
                self.runtime_governance.record_stage_once(
                    trace_id=trace["trace_id"],
                    stage="delivery.result",
                    status=span_status,
                    delivery_id=delivery["delivery_id"],
                    error_code=None if succeeded else "DELIVERY_FAILED",
                    side_effect_boundary=trace["side_effect_boundary"],
                    metadata={
                        "endpointId": endpoint["endpoint_id"],
                        "clientType": endpoint.get("client_type"),
                        "deliveryState": delivery_state,
                        "attemptCount": delivery.get("attempt_count"),
                    },
                )
                if span_status == "failed":
                    self.runtime_governance.record_signal(
                        signal_type="delivery.failure",
                        source="task_hub",
                        status="failed",
                        user_subject=user_subject,
                        host_type=agent_host,
                        trace_id=trace["trace_id"],
                        value={
                            "deliveryId": delivery["delivery_id"],
                            "endpointId": endpoint["endpoint_id"],
                            "attemptCount": delivery.get("attempt_count"),
                        },
                    )
        return {
            "protocolVersion": "0.1",
            "status": "succeeded",
            "delivery": {
                "deliveryId": delivery["delivery_id"],
                "state": delivery["state"],
                "attemptCount": delivery["attempt_count"],
                "nextAttemptAt": delivery["next_attempt_at"],
                "acknowledgedAt": delivery.get("acknowledged_at"),
            },
        }

    def report_host_artifact_delivery(
        self,
        *,
        user_subject: str,
        agent_host: str,
        task_id: str,
        delivery_ref: str,
        channel: str,
        files: list[dict],
        receipt_context: dict | None = None,
    ) -> dict:
        task, event, reused = self.tasks.record_artifact_delivery(
            task_id=task_id,
            user_subject=user_subject,
            agent_host=agent_host,
            delivery_ref=delivery_ref,
            channel=channel,
            files=files,
            **({'receipt_context':receipt_context} if receipt_context is not None else {}),
        )
        trace = self.runtime_governance.trace_for_task(
            task_id, user_subject=user_subject
        )
        if trace is not None:
            states = [str(item.get("state") or "") for item in files]
            succeeded = bool(states) and all(
                state in {"attachment_sent", "fallback_link_sent", "delivered", "succeeded", "acknowledged"}
                for state in states
            )
            self.runtime_governance.record_stage_once(
                trace_id=trace["trace_id"],
                stage="artifact.delivery",
                status="succeeded" if succeeded else "failed",
                delivery_id=delivery_ref,
                artifact_id=(
                    str(files[0].get("artifact_id") or "") or None
                    if files
                    else None
                ),
                error_code=None if succeeded else "ARTIFACT_DELIVERY_FAILED",
                side_effect_boundary=trace["side_effect_boundary"],
                metadata={
                    "channel": channel,
                    "fileCount": len(files),
                    "states": states,
                    "reused": reused,
                },
            )
        return {
            "protocolVersion": "0.1",
            "schemaVersion": "agentbridge.host-artifact-delivery.v1",
            "status": "succeeded",
            "task": task_response(task),
            "delivery": event.get("payload") or {},
            "eventId": event["event_id"],
            "reused": reused,
        }

    def historical_host_artifact_delivery(self, **kwargs) -> dict | None:
        from .artifact_report_receipts import historical
        return historical(self, **kwargs)

    def ensure_host_task(
        self,
        *,
        user_subject: str,
        token_id: str,
        agent_host: str,
        host_task_key: str,
        endpoint_key: str,
        client_type: str,
        external_subject: str,
        conversation_ref: str,
        title: str,
        account_id: str | None = None,
        label: str | None = None,
        route: dict | None = None,
        capabilities: list[str] | None = None,
        task_scope: str = "host_run",
        tool_name: str | None = None,
        planning_task_key: str | None = None,
        planning_repair_source_task_id: str | None = None,
        planning_report_plan_id: str | None = None,
        host_instance_id: str | None = None,
        host_version: str | None = None,
        pairing_protocol: Any = None,
    ) -> dict:
        task_scope = str(task_scope or "host_run").strip()
        if task_scope not in {"host_run", "user_turn", "independent"}:
            raise ValueError("task_scope is invalid")
        if planning_repair_source_task_id and (tool_name != "agentbridge_task_plan_prepare" or task_scope != "independent"):
            raise TaskIntegrityError("planning repair source requires an independent plan preparation")
        private_pending = agent_host == "openclaw" and "|telegram-pending:" in host_task_key
        if private_pending:
            # This host-native shortcut is for an existing private endpoint.
            # Ordinary ensure_endpoint can register or reactivate an endpoint.
            from .telegram_timeline_projection import _source
            if (tool_name != "oa_workflow_pending_list" or client_type != "telegram"
                    or not re.fullmatch(re.escape(conversation_ref) + r"\|telegram-pending:[0-9a-f]{64}", host_task_key)):
                raise TaskIntegrityError("Invalid Telegram pending query source")
            self.user_grants.require_capability(user_subject, "oa.workflow.pending.list")
            endpoint = self.tasks.endpoint_for_key(user_subject=user_subject, agent_host=agent_host, endpoint_key=endpoint_key)
            endpoint_reused = True
        elif agent_host in PRIVATE_BOT_HOSTS and (client_type == "telegram" or endpoint_key.startswith("telegram:")):
            from agentbridge.workspace.telegram_pilot_links import TelegramPilotLinks
            parts = endpoint_key.split(":")
            if (len(parts) != 3 or parts[0] != "telegram" or client_type != "telegram"
                    or parts[1] != account_id or parts[2] != external_subject or not host_instance_id):
                raise TaskIntegrityError("Telegram task requires the original private endpoint")
            paired = TelegramPilotLinks(self).ensure_endpoint(
                user_subject,
                token_id,
                host_instance_id,
                parts[1],
                parts[2],
                protocol=pairing_protocol,
            )
            if paired["conversationRef"] != conversation_ref:
                raise TaskIntegrityError("Telegram task conversation has changed")
            endpoint = self.tasks.get_endpoint(paired["endpointId"],user_subject=user_subject)
            if endpoint["agent_host"] != agent_host:
                raise TaskIntegrityError("Telegram endpoint belongs to another host")
            endpoint_reused = True
        else:
            if agent_host == "pi":
                endpoint = self.tasks.endpoint_for_key(user_subject=user_subject, agent_host=agent_host, endpoint_key=endpoint_key)
                self._require_pi_origin(user_subject, {"agentHost": agent_host, "hostInstanceId": host_instance_id},
                                        endpoint["endpoint_id"])
                if (client_type != "web" or endpoint["client_type"] != client_type
                        or endpoint["external_subject"] != external_subject
                        or account_id not in (None, endpoint["account_id"])):
                    raise TaskIntegrityError("Pi tasks require their assigned Workspace endpoint")
            try:
                endpoint = self.tasks.endpoint_for_key(
                    user_subject=user_subject,
                    agent_host=agent_host,
                    endpoint_key=endpoint_key,
                )
            except TaskNotFound:
                endpoint, endpoint_reused = self.tasks.ensure_endpoint(
                    user_subject=user_subject,
                    token_id=token_id,
                    agent_host=agent_host,
                    endpoint_key=endpoint_key,
                    client_type=client_type,
                    external_subject=external_subject,
                    account_id=account_id,
                    conversation_ref=conversation_ref,
                    label=label,
                    route=route,
                    capabilities=capabilities,
                )
            else:
                endpoint_reused = True
                if endpoint["client_type"] == "web":
                    if (
                        client_type != "web"
                        or endpoint["conversation_ref"] != conversation_ref
                    ):
                        raise TaskIntegrityError(
                            "workspace task context does not match its registered endpoint"
                        )
                else:
                    endpoint, endpoint_reused = self.tasks.ensure_endpoint(
                        user_subject=user_subject,
                        token_id=token_id,
                        agent_host=agent_host,
                        endpoint_key=endpoint_key,
                        client_type=client_type,
                        external_subject=external_subject,
                        account_id=account_id,
                        conversation_ref=conversation_ref,
                        label=label,
                        route=route,
                        capabilities=capabilities,
                    )
        workspace_query_group = None
        if endpoint["client_type"] == "web":
            turn = self.workspace.resolve_gateway_turn(
                user_subject=user_subject,
                endpoint_key=endpoint_key,
                session_key=conversation_ref,
            )
            if turn is not None:
                canonical_key = (
                    f"{conversation_ref}|workspace:{turn['turn_ref']}"
                )
                if len(canonical_key) > 1024:
                    canonical_key = (
                        "workspace:"
                        + hashlib.sha256(canonical_key.encode("utf-8")).hexdigest()
                    )
                planning_task_key = canonical_key
                if tool_name in {"database_capabilities", "database_execute"}:
                    workspace_query_group = {
                        "turnRef": turn["turn_ref"],
                        "toolName": tool_name,
                    }
                if task_scope == "user_turn":
                    host_task_key = canonical_key
        capability_name = planning_capability_for_tool(tool_name)
        plan_upgrade = tool_name == "agentbridge_task_plan_prepare" and task_scope != "independent"
        if capability_name or plan_upgrade:
            source_task = self.tasks.find_host_task(
                user_subject=user_subject, agent_host=agent_host,
                host_task_key=planning_task_key or host_task_key,
            )
            control = self.planning_gate_for_call(
                user_subject=user_subject,
                task_id=source_task["task_id"] if source_task else None,
                capability_name=capability_name, host_type=agent_host,
            ) if capability_name else None
            if (plan_upgrade and source_task and self._task_has_business_source(
                    user_subject=user_subject, task_id=source_task["task_id"])):
                control = self._planning_control("本轮已完成业务读取，请使用独立修复计划继续，不能复用已终结的原子任务。")
            if control:
                return {"protocolVersion": "0.1", "taskId": source_task["task_id"], **control}
        plan_repair = None
        if planning_report_plan_id:
            if agent_host != "pi" or task_scope != "independent" or tool_name != "oa_workflow_history_next" or planning_repair_source_task_id:
                raise TaskIntegrityError("A plan report needs its dedicated Pi read task")
            original_key, _ = self._pi_report_origin(user_subject, planning_report_plan_id,
                                                      endpoint["endpoint_id"], conversation_ref)
            if host_task_key != original_key + ":plan-report":
                raise TaskIntegrityError("Pi plan report does not belong to this accepted run")
        if planning_repair_source_task_id:
            original = self.tasks.get_task(planning_repair_source_task_id, user_subject=user_subject)
            original_for_turn = self.tasks.find_host_task(user_subject=user_subject, agent_host=agent_host,
                host_task_key=planning_task_key or "")
            if (original["agent_host"] != agent_host or original["origin_endpoint_id"] != endpoint["endpoint_id"]
                    or original["active_conversation_ref"] != conversation_ref
                    or original_for_turn is None or original_for_turn["task_id"] != original["task_id"]
                    or original["host_task_key"] == host_task_key
                    or not self._task_has_business_source(user_subject=user_subject, task_id=original["task_id"])):
                raise TaskIntegrityError("planning repair source does not match this endpoint and accepted turn")
            plan_repair = {"sourceTaskId": original["task_id"], "originalAcceptedAt": original["created_at"]}
        coordinator_lease = None
        if host_instance_id and host_version:
            self.host_contract.require_registration(
                user_subject=user_subject,
                agent_host=agent_host,
                host_instance_id=host_instance_id,
                host_version=host_version,
                minimum_level="L3",
            )
        with store_transaction(self.tasks) as connection:
            if private_pending:
                from .task_projections import _endpoint_from_row
                current, _ = _source(connection, user_subject, agent_host, host_instance_id, token_id,
                                     endpoint_key, external_subject, account_id, conversation_ref, route)
                if current["endpoint_id"] != endpoint["endpoint_id"]:
                    raise TaskIntegrityError("Telegram endpoint changed before pending query")
                endpoint = _endpoint_from_row(current)
            task, task_reused = self.tasks.ensure_task(
                user_subject=user_subject,
                agent_host=agent_host,
                host_task_key=host_task_key,
                origin_endpoint_id=endpoint["endpoint_id"],
                active_conversation_ref=conversation_ref,
                title=title,
                summary={**({"workspaceQueryGroup": workspace_query_group} if workspace_query_group else {}),
                    **({"telegramPendingQuery": True} if private_pending else {}),
                    **({"planRepair": plan_repair} if plan_repair else {}),
                    **({"piReportPlan": planning_report_plan_id} if planning_report_plan_id else {})} or None,
                connection=connection,
            )
            if plan_repair and task.get("summary", {}).get("planRepair") != plan_repair:
                raise TaskIntegrityError("planning repair task is bound to a different source")
            if planning_report_plan_id and task.get("summary", {}).get("piReportPlan") != planning_report_plan_id:
                raise TaskIntegrityError("Pi report task is bound to a different plan")
            if task_reused:
                self.tasks.require_private_coordinator(user_subject, task["task_id"], connection=connection)
            if host_instance_id and host_version:
                coordinator_lease = self.host_contract.acquire_coordinator_lease(
                    task_id=task["task_id"],
                    user_subject=user_subject,
                    host_instance_id=host_instance_id,
                    agent_host=agent_host,
                    lease_seconds=600,
                    connection=connection,
                )
        trace, _trace_reused = self.runtime_governance.ensure_trace(
            user_subject=user_subject,
            task_id=task["task_id"],
            origin_endpoint_id=endpoint["endpoint_id"],
            host_type=agent_host,
            host_instance_id=host_instance_id or f"{agent_host}:default",
            host_run_id=host_task_key,
            request_kind="interaction",
        )
        self.runtime_governance.record_stage_once(
            trace_id=trace["trace_id"],
            stage="host.accepted",
            side_effect_boundary="B0_NO_EFFECT",
            metadata={
                "clientType": client_type,
                "taskScope": task_scope,
                "reused": task_reused,
            },
        )
        return {
            "protocolVersion": "0.1",
            "status": "succeeded",
            "task": task_response(task),
            "endpoint": endpoint_response(endpoint),
            "reused": {
                "task": task_reused,
                "endpoint": endpoint_reused,
            },
            "coordinatorLease": coordinator_lease,
        }

    def _pi_deployment(self, subject, host_context):
        """Read the authenticated route owner and the reviewed ceiling of one Pi deployment."""
        from agentbridge.workspace.nanobot_gateway import load_pi_route_specs

        instance = host_context["hostInstanceId"]
        if host_context["agentHost"] != "pi":
            raise PermissionError("Pi credentials belong only to their registered Pi instance")
        with self.workspace._connect() as db:
            deployed = db.execute(
                """SELECT h.route_ref, h.adapter_version FROM workspace_host_instances h
                JOIN workspace_host_visibility v ON v.instance_id=h.instance_id
                WHERE h.host_type='pi' AND h.instance_id=? AND h.all_subjects=0
                AND h.state IN ('enabled','draining') AND v.user_subject=?""",
                (instance, subject),
            ).fetchone()
        if not deployed or deployed["adapter_version"] != host_context["hostVersion"]:
            raise PermissionError("Pi deployment is not assigned to this identity and version")
        try:
            route = load_pi_route_specs().get(deployed["route_ref"], {})
            credentials = route["subjects"]
            reference = credentials[subject]
            if (route["instanceId"] != instance or route["adapterVersion"] != host_context["hostVersion"]
                    or not isinstance(reference, str) or not reference
                    or len(set(credentials.values())) != len(credentials)
                    or route.get("requiredLevel","L1") not in {"L1","L2","L3"}):
                raise ValueError("Route mismatch")
        except (TypeError, KeyError, OSError, ValueError):
            raise PermissionError("Pi deployment credential does not match its configured subject") from None

        return f"workspace-pi:{instance}:{reference}", route.get("requiredLevel","L1")

    def require_pi_identity(self, identity, host_context):
        label, _ = self._pi_deployment(identity["user_subject"], host_context)
        if identity.get("label") != label:
            raise PermissionError("Pi deployment credential does not match its configured subject")

    def negotiate_host(
        self,
        *,
        user_subject: str,
        token_id: str,
        profile: dict,
    ) -> dict:
        options = {}
        implementation = profile.get("implementation") if isinstance(profile, dict) else None
        if isinstance(implementation, dict) and implementation.get("name") == "pi":
            _, options["maximum_level"] = self._pi_deployment(user_subject, {
                "agentHost":"pi","hostInstanceId":profile.get("hostInstanceId"),"hostVersion":implementation.get("version"),
            })
        negotiation, changed = self.host_contract.negotiate_with_change(
            user_subject=user_subject,
            token_id=token_id,
            profile=profile,
            **options,
        )
        if changed:
            self.runtime_governance.record_signal(
                signal_type="host.contract.negotiated",
                source="agent_host_contract",
                status=(
                    "healthy"
                    if negotiation["compatibilityStatus"] == "approved"
                    else "degraded"
                ),
                user_subject=user_subject,
                host_type=negotiation["implementation"]["name"],
                value={
                    "hostInstanceId": negotiation["hostInstanceId"],
                    "hostVersion": negotiation["implementation"]["version"],
                    "acceptedLevel": negotiation["acceptedLevel"],
                    "compatibilityStatus": negotiation["compatibilityStatus"],
                },
            )
        return negotiation

    def require_host_registration(
        self,
        *,
        user_subject: str,
        agent_host: str,
        host_instance_id: str,
        host_version: str,
        minimum_level: str = "L1",
        touch_last_seen: bool = True,
    ) -> dict:
        registration = self.host_contract.require_registration(
            user_subject=user_subject,
            agent_host=agent_host,
            host_instance_id=host_instance_id,
            host_version=host_version,
            minimum_level=minimum_level,
            touch_last_seen=touch_last_seen,
        )
        if agent_host == "pi":
            _, ceiling = self._pi_deployment(user_subject, {"agentHost":agent_host,"hostInstanceId":host_instance_id,"hostVersion":host_version})
            if registration["acceptedLevel"] > ceiling:
                raise PermissionError("Pi deployment level changed. Negotiate the current route level")
        return registration

    def record_host_runtime_snapshot(
        self,
        *,
        user_subject: str,
        registration: dict,
        snapshot: dict,
    ) -> dict:
        result = self.host_contract.record_runtime_snapshot(
            user_subject=user_subject,
            registration=registration,
            snapshot=snapshot,
        )
        self.runtime_governance.record_signal(
            signal_type="host.runtime.snapshot",
            source="agent_host_contract",
            status=str(snapshot.get("status") or "failed"),
            user_subject=user_subject,
            host_type=registration["agentHost"],
            value={
                "hostInstanceId": registration["hostInstanceId"],
                "hostVersion": registration["hostVersion"],
                "snapshotId": result["snapshotId"],
            },
        )
        if "timingEvents" in snapshot:
            result["timingEvents"] = self._record_host_timing_events(user_subject, registration, snapshot["timingEvents"])
        from agentbridge.core.actionable_results import pending_preparations
        result.update(self.skill_catalog_stamps(user_subject))
        result["pendingCommands"] = pending_preparations(self, user_subject, limit=16, registration=registration)
        return result

    def _record_host_timing_events(self, user_subject, registration, events):
        """Accept bounded diagnostic facts, never arbitrary host payloads."""
        stages = {"host.prompt_build", "host.model_call", "host.model_started", "host.llm_input",
            "host.llm_output", "host.tool_call", "host.mcp_request", "host.mcp_transport",
            "host.agent_end", "host.reply_sending", "host.before_tool_call", "host.tool_factory"}
        identifiers = ("requestId", "dispatchId", "runId", "taskId", "toolCallId", "operationId", "callId")
        labels = ("toolName", "provider", "model")
        numbers = ("timeToFirstByteMs", "requestPayloadBytes", "responseStreamBytes", "inputTokens", "outputTokens",
            "cacheReadTokens", "cacheWriteTokens", "attempt")
        counts = {"recorded": 0, "ignored": 0}
        if not isinstance(events, list):
            return {"recorded": 0, "ignored": 1}
        counts["ignored"] = max(0, len(events) - 32)
        for event in events[:32]:
            try:
                if not isinstance(event, dict) or event.get("stage") not in stages or event.get("kind") not in {"event", "span"}:
                    raise ValueError("invalid diagnostic stage")
                event_id = event.get("eventId")
                if not isinstance(event_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", event_id):
                    raise ValueError("invalid diagnostic identifier")
                observed = datetime.fromisoformat(str(event.get("observedAt") or ""))
                if observed.tzinfo is None:
                    raise ValueError("diagnostic clock must include timezone")
                duration = event.get("durationMs", 0)
                if (isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(duration)
                        or not 0 <= duration <= 86_400_000 or (event["kind"] == "event" and duration != 0)):
                    raise ValueError("invalid diagnostic duration")
                duration_clock = event.get("durationClock", "host.monotonic")
                if duration_clock not in {"host.monotonic", "host.wall"}:
                    raise ValueError("invalid diagnostic duration clock")
                metadata = {"kind": event["kind"], "clockSource": "host.wall",
                    "durationClock": duration_clock if event["kind"] == "span" else "none"}
                for name in identifiers + labels:
                    value = event.get(name)
                    if value is not None:
                        limit = 256 if name in identifiers else 160
                        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:/|@+-]{1," + str(limit) + "}", value):
                            raise ValueError("invalid diagnostic label")
                        metadata[name] = value
                for name in numbers:
                    value = event.get(name)
                    if value is not None:
                        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 10**12:
                            raise ValueError("invalid diagnostic count")
                        metadata[name] = value
                outcome = event.get("outcome", "completed")
                if outcome not in {"started", "completed", "error", "canceled"}:
                    raise ValueError("invalid diagnostic outcome")
                metadata["outcome"] = outcome
                task_id = metadata.get("taskId")
                if task_id:
                    self.tasks.get_task(task_id, user_subject=user_subject)
                operation_id = metadata.get("operationId")
                if operation_id and self.operations.get(operation_id)["user_subject"] != user_subject:
                    raise ValueError("diagnostic operation is not owned")
                request_id = metadata.get("requestId") or metadata.get("dispatchId") or metadata.get("runId")
                if not request_id and not task_id:
                    raise ValueError("diagnostic correlation is required")
                trace = (self.runtime_governance.trace_for_task(task_id, user_subject=user_subject) if task_id else None)
                if trace is None:
                    trace, _ = self.runtime_governance.ensure_trace(user_subject=user_subject, request_id=request_id,
                        task_id=task_id, host_type=registration["agentHost"], host_instance_id=registration["hostInstanceId"],
                        host_run_id=metadata.get("runId"), request_kind="interaction", lock_timeout=0.02)
                record = self.runtime_governance.record_timing(trace_id=trace["trace_id"], stage=event["stage"],
                    started_at=(observed - timedelta(milliseconds=duration)).isoformat(), finished_at=observed.isoformat(),
                    duration_ms=round(duration), operation_id=operation_id, status={"error": "failed", "canceled": "cancelled"}.get(outcome, "succeeded"),
                    metadata=metadata, dedupe_key="host:" + registration["hostInstanceId"] + ":" + event_id)
                counts["recorded" if record else "ignored"] += 1
            except Exception:
                # A malformed or late diagnostic is never a business failure.
                counts["ignored"] += 1
        return counts

    def acquire_host_coordinator_lease(
        self,
        *,
        user_subject: str,
        task_id: str,
        registration: dict,
        lease_seconds: int = 60,
        takeover: bool = False,
        expected_version: int | None = None,
    ) -> dict:
        self._check_lease_task(user_subject, task_id, registration)
        self.tasks.require_private_coordinator(user_subject, task_id)
        return self.host_contract.acquire_coordinator_lease(
            task_id=task_id,
            user_subject=user_subject,
            host_instance_id=registration["hostInstanceId"],
            agent_host=registration["agentHost"],
            lease_seconds=lease_seconds,
            takeover=takeover,
            expected_version=expected_version,
        )

    def assert_host_coordinator_lease(
        self,
        *,
        user_subject: str,
        task_id: str,
        registration: dict,
        expected_version: int | None = None,
    ) -> dict:
        self._check_lease_task(user_subject, task_id, registration)
        return self.host_contract.assert_coordinator_lease(
            task_id=task_id,
            user_subject=user_subject,
            host_instance_id=registration["hostInstanceId"],
            expected_version=expected_version,
        )

    def release_host_coordinator_lease(
        self,
        *,
        user_subject: str,
        task_id: str,
        registration: dict,
        expected_version: int | None = None,
    ) -> dict:
        self._check_lease_task(user_subject, task_id, registration)
        self.tasks.require_private_coordinator(user_subject, task_id)
        return self.host_contract.release_coordinator_lease(
            task_id=task_id,
            user_subject=user_subject,
            host_instance_id=registration["hostInstanceId"],
            expected_version=expected_version,
        )

    def get_host_coordinator_lease(
        self,
        *,
        user_subject: str,
        task_id: str,
        registration: dict | None = None,
    ) -> dict | None:
        self._check_lease_task(user_subject, task_id, registration)
        return self.host_contract.get_coordinator_lease(
            task_id=task_id,
            user_subject=user_subject,
        )

    def _check_lease_task(self, subject, task_id, registration):
        task = self.tasks.get_task(task_id, user_subject=subject)
        if task["agent_host"] == "pi" and not registration:
            raise TaskIntegrityError("Pi lease inspection requires its registered host instance")
        if registration and "pi" in (task["agent_host"], registration["agentHost"]):
            self._require_pi_origin(subject, registration, task["origin_endpoint_id"])

    def host_runtime_overview(self) -> dict:
        return self.host_contract.runtime_overview()

    def _require_pi_origin(self, subject, registration, endpoint_id):
        from agentbridge.core.endpoint_instances import endpoint_instances

        with self.tasks._connect() as db:
            scope = endpoint_instances(db, subject).get(endpoint_id)
        if registration["agentHost"] != "pi" or scope != ("pi", registration["hostInstanceId"]):
            raise TaskIntegrityError("Pi task or endpoint belongs to another host or inactive binding")

    def validate_host_call_context(
        self,
        *,
        user_subject: str,
        registration: dict,
        task_id: str | None = None,
        endpoint_id: str | None = None,
        expected_lease_version: int | None = None,
        require_coordinator_lease: bool = False,
    ) -> dict:
        endpoint = None
        task = None
        if endpoint_id:
            endpoint = self.tasks.get_endpoint(
                endpoint_id,
                user_subject=user_subject,
            )
            if registration["agentHost"] == "pi":
                self._require_pi_origin(user_subject, registration, endpoint_id)
            if endpoint["agent_host"] != registration["agentHost"]:
                raise TaskIntegrityError(
                    "host call endpoint belongs to another agent host"
                )
        if task_id:
            task = self.tasks.get_task(task_id, user_subject=user_subject)
            if registration["agentHost"] == "pi":
                self._require_pi_origin(user_subject, registration, task["origin_endpoint_id"])
            if task["agent_host"] != registration["agentHost"]:
                raise TaskIntegrityError(
                    "host call task belongs to another agent host"
                )
            if endpoint is not None:
                endpoint_ids = {
                    task.get("origin_endpoint_id"),
                    task.get("active_endpoint_id"),
                }
                if endpoint["endpoint_id"] not in endpoint_ids:
                    raise TaskIntegrityError(
                        "host call endpoint is not bound to the task"
                    )
            if require_coordinator_lease:
                self.assert_host_coordinator_lease(
                    user_subject=user_subject,
                    task_id=task_id,
                    registration=registration,
                    expected_version=expected_lease_version,
                )
        elif require_coordinator_lease:
            raise TaskIntegrityError(
                "task context is required for coordinator-owned calls"
            )
        return {
            "task": task,
            "endpoint": endpoint,
            "registration": registration,
        }

    def append_host_timeline_message(
        self,
        *,
        user_subject: str,
        token_id: str,
        agent_host: str,
        endpoint_key: str,
        client_type: str,
        external_subject: str,
        conversation_ref: str,
        message_key: str,
        role: str,
        text: str,
        account_id: str | None = None,
        label: str | None = None,
        route: dict | None = None,
        task_id: str | None = None,
        host_instance_id: str | None = None,
        projection_v2: bool = False,
        projection_receipt_only: bool = False,
        pairing_protocol: int | None = None,
        source_message_id: int | None = None,
        received_at: str | None = None,
        pairing_ref: str | None = None,
    ) -> dict:
        from agentbridge.core.endpoint_instances import endpoint_instances, instance_key
        from agentbridge.core.store_transactions import store_transaction

        if projection_v2:
            from agentbridge.core.telegram_timeline_projection import append
            if client_type != "telegram":
                raise ValueError("Private history requires a Telegram source")
            return append(self, subject=user_subject, host=agent_host, instance=host_instance_id,
                          token=token_id, endpoint_key=endpoint_key, sender=external_subject, account=account_id,
                          conversation=conversation_ref, route=route, message_key=message_key, role=role,
                          text=text, task_id=task_id, receipt_only=projection_receipt_only, pairing_protocol=pairing_protocol,
                          source_message_id=source_message_id, received_at=received_at, pairing_ref=pairing_ref)

        if projection_receipt_only:
            raise ValueError("Receipt-only requires the durable history protocol")
        with store_transaction(self.tasks) as db:
            from agentbridge.workspace.telegram_pair_migration import permits_delivery
            if not permits_delivery(db,agent_host,user_subject,host_instance_id,endpoint_key,token_id,pairing_protocol):
                raise PermissionError("Current private history protocol required")
            old = db.execute("SELECT * FROM client_endpoints WHERE agent_host=? AND endpoint_key=?",
                             (agent_host, endpoint_key)).fetchone()
            if host_instance_id:
                wanted = instance_key(agent_host, host_instance_id)
                if old and endpoint_instances(db, user_subject).get(old["endpoint_id"]) != wanted:
                    raise PermissionError("Timeline source is outside the registered host instance")
            registered_web = old and old["client_type"] in {"web", "webchat"} and db.execute(
                """SELECT 1 FROM workspace_accounts WHERE user_subject=? AND endpoint_id=?
                   UNION ALL SELECT 1 FROM workspace_host_bindings WHERE endpoint_id=? LIMIT 1""",
                (user_subject, old["endpoint_id"], old["endpoint_id"]),
            ).fetchone()
            if agent_host in PRIVATE_BOT_HOSTS and (client_type == "telegram" or (old and old["client_type"] == "telegram")):
                # The pairing service owns this endpoint's identity, route and subscription capabilities.
                # A display copy must never create, edit or reactivate a delivery target.
                if (not old or not host_instance_id or old["state"] != "active" or
                        (old["user_subject"], old["token_id"], old["client_type"], old["external_subject"],
                         old["account_id"], old["conversation_ref"], json.loads(old["route_json"])) !=
                        (user_subject, token_id, client_type, external_subject, account_id, conversation_ref, route)):
                    raise PermissionError("Timeline source differs from the paired Telegram endpoint")
                from agentbridge.core.chat_mirror import public_mirror_text
                from agentbridge.core.task_projections import _endpoint_from_row
                text = public_mirror_text(text)
                if not text:
                    raise ValueError("Private content cannot be published to the chat timeline")
                if agent_host in {"nanobot", "pi"}:
                    from agentbridge.workspace.telegram_pair_migration import reception_boundary
                    boundary = reception_boundary(db,user_subject,host_instance_id,account_id,external_subject,token_id)
                    if boundary["generationScoped"] and not db.execute("""SELECT 1 FROM user_timeline
                            WHERE user_subject=? AND source_endpoint_id=? AND dedupe_key=? AND role=? AND text=? AND task_id IS ?""",
                            (user_subject,old["endpoint_id"],f"message:{message_key}",role,text,task_id)).fetchone():
                        raise PermissionError("First history requires the durable original source protocol")
                endpoint, endpoint_reused = _endpoint_from_row(old), True
            elif registered_web:
                if (old["user_subject"] != user_subject or old["state"] != "active" or
                        (client_type, external_subject, conversation_ref) !=
                        (old["client_type"], old["external_subject"], old["conversation_ref"]) or
                        account_id not in (None, old["account_id"])):
                    raise PermissionError("Timeline source differs from the registered Workspace endpoint")
                from agentbridge.core.task_projections import _endpoint_from_row
                endpoint, endpoint_reused = _endpoint_from_row(old), True
            else:
                endpoint, endpoint_reused = self.tasks.ensure_endpoint(
                    connection=db, user_subject=user_subject,
                    token_id=token_id,
                    agent_host=agent_host,
                    endpoint_key=endpoint_key,
                    client_type=client_type,
                    external_subject=external_subject,
                    account_id=account_id,
                    conversation_ref=conversation_ref,
                    label=label,
                    route=route,
                    capabilities=(
                        ["workspace.timeline.read"]
                        if client_type in {"web", "webchat"}
                        else ["direct_status", "timeline_message"]
                    ),
                )
            if host_instance_id and endpoint_instances(db, user_subject).get(endpoint["endpoint_id"]) != wanted:
                raise PermissionError("Timeline source is outside the registered host instance")
            entry, entry_reused = self.tasks._append_timeline_message_in_connection(db,
                user_subject=user_subject,
                source_endpoint_id=endpoint["endpoint_id"],
                message_key=message_key,
                role=role,
                text=text,
                task_id=task_id,
            )
        if task_id:
            trace = self.runtime_governance.trace_for_task(
                task_id,
                user_subject=user_subject,
            )
            if trace is not None:
                stage = (
                    "host.first_progress"
                    if role == "assistant"
                    else "ingress.received"
                )
                self.runtime_governance.record_stage_once(
                    trace_id=trace["trace_id"],
                    stage=stage,
                    started_at=(trace["started_at"] if role == "assistant" else entry["created_at"]),
                    finished_at=entry["created_at"],
                    metadata={"clientType": client_type, "role": role,
                        "kind": "span" if role == "assistant" else "event",
                        "origin": "trace.started_at" if role == "assistant" else "timeline.created_at",
                        "clockSource": "central.wall", "durationClock": "central.wall"},
                )
        reactivated_deliveries = 0
        if (
            role == "user"
            and not entry_reused
            and str(endpoint.get("client_type") or "").lower()
            in ACTIVITY_GATED_CLIENT_TYPES
        ):
            reactivated_deliveries = self.tasks.reactivate_deferred_outbox(
                user_subject=user_subject,
                endpoint_id=endpoint["endpoint_id"],
                delay_seconds=5,
            )
        return {
            "protocolVersion": "0.1",
            "status": "succeeded",
            "entry": timeline_entry_response(entry),
            "endpoint": endpoint_response(endpoint),
            "reused": {
                "entry": entry_reused,
                "endpoint": endpoint_reused,
            },
            "reactivatedDeliveries": reactivated_deliveries,
        }

    def observe_host_task(
        self,
        *,
        user_subject: str,
        task_id: str,
        operation_ids: list[str] | None = None,
        interaction_ids: list[str] | None = None,
    ) -> dict:
        task = self.tasks.get_task(task_id, user_subject=user_subject)
        linked_operations: list[str] = []
        linked_interactions: list[str] = []
        for operation_id in dict.fromkeys(operation_ids or []):
            operation = self.operations.get(operation_id)
            if operation["user_subject"] != user_subject:
                raise KeyError(f"operation not found: {operation_id}")
            try:
                capability_effect = self.registry.get(
                    operation["capability_name"]
                ).effect
            except KeyError:
                capability_effect = None
            task = self.tasks.link_operation(
                task_id=task_id,
                user_subject=user_subject,
                operation={
                    **operation,
                    "capability_effect": capability_effect,
                },
            )
            linked_operations.append(operation_id)
        for interaction_id in dict.fromkeys(interaction_ids or []):
            record, _resource, interaction = self._load_interaction(
                user_subject=user_subject,
                interaction_id=interaction_id,
            )
            task = self.tasks.link_interaction(
                task_id=task_id,
                user_subject=user_subject,
                interaction_record=record,
                interaction=interaction,
            )
            linked_interactions.append(interaction_id)
            CentralCapabilityService._observe_task_interaction_trace(
                self,
                task_id=task_id,
                user_subject=user_subject,
                record=record,
                interaction=interaction,
            )
        return {
            "protocolVersion": "0.1",
            "status": "succeeded",
            "task": task_response(task),
            "linked": {
                "operationIds": linked_operations,
                "interactionIds": linked_interactions,
            },
        }

    def fail_host_task(
        self,
        *,
        user_subject: str,
        task_id: str,
        error_code: str,
        message: str,
        causation_ref: str | None = None,
    ) -> dict:
        task = self.tasks.fail_task(
            task_id=task_id,
            user_subject=user_subject,
            error_code=error_code,
            message=message,
            causation_ref=causation_ref,
        )
        return {
            "protocolVersion": "0.1",
            "status": "succeeded",
            "task": task_response(task),
        }

    def finish_host_task(
        self,
        *,
        user_subject: str,
        task_id: str,
        outcome: str,
        reason: str | None = None,
        error_code: str | None = None,
        message: str | None = None,
        causation_ref: str | None = None,
    ) -> dict:
        normalized_outcome = str(outcome or "").strip().lower()
        if normalized_outcome == "succeeded":
            task = self.tasks.complete_task(
                task_id=task_id,
                user_subject=user_subject,
                reason=reason or "host_tool_completed_without_follow_up",
                causation_ref=causation_ref,
            )
        elif normalized_outcome == "failed":
            task = self.tasks.fail_task(
                task_id=task_id,
                user_subject=user_subject,
                error_code=error_code or "HOST_TOOL_FAILED",
                message=(
                    message
                    or "The host tool failed before producing a resumable result."
                ),
                causation_ref=causation_ref,
            )
        else:
            raise ValueError("outcome must be succeeded or failed")
        return {
            "protocolVersion": "0.1",
            "status": "succeeded",
            "task": task_response(task),
        }

    def recover_host_tasks(
        self,
        *,
        user_subject: str,
        agent_host: str,
        endpoint_key: str,
        limit: int = 100,
        include_user_endpoints: bool = False,
    ) -> dict:
        endpoint = self.tasks.endpoint_for_key(
            user_subject=user_subject,
            agent_host=agent_host,
            endpoint_key=endpoint_key,
        )
        endpoints = [endpoint]
        if include_user_endpoints:
            endpoints = [
                candidate
                for candidate in self.tasks.list_endpoints(
                    user_subject=user_subject,
                    active_only=True,
                    limit=500,
                )
                if candidate.get("agent_host") == agent_host
            ]
        recoveries = []
        recovered_task_ids = set()
        for recovery_endpoint in endpoints:
            for candidate in self.tasks.recovery_candidates(
                user_subject=user_subject,
                endpoint_id=recovery_endpoint["endpoint_id"],
                limit=limit,
            ):
                task_id = candidate["task"]["task_id"]
                if task_id in recovered_task_ids:
                    continue
                try:
                    record, _resource, interaction = self._load_interaction(
                        user_subject=user_subject,
                        interaction_id=candidate["interaction_id"],
                    )
                except (KeyError, InteractionIntegrityError):
                    continue
                resumable_completed = (
                    interaction["state"] == "completed"
                    and interaction.get("resume", {}).get("ready") is True
                    and interaction.get("resume", {}).get("completed") is not True
                )
                if (
                    interaction["state"] not in {"pending", "processing"}
                    and not resumable_completed
                ):
                    if interaction["state"] in {
                        "declined",
                        "expired",
                        "failed",
                        "superseded",
                    }:
                        self.tasks.link_interaction(
                            task_id=task_id,
                            user_subject=user_subject,
                            interaction_record=record,
                            interaction=interaction,
                        )
                        CentralCapabilityService._observe_task_interaction_trace(
                            self,
                            task_id=task_id,
                            user_subject=user_subject,
                            record=record,
                            interaction=interaction,
                        )
                    continue
                recoveries.append(
                    {
                        "task": task_response(candidate["task"]),
                        "endpoint": endpoint_response(candidate["endpoint"]),
                        "interaction": {
                            **interaction,
                            "taskId": task_id,
                        },
                    }
                )
                recovered_task_ids.add(task_id)
                if len(recoveries) >= limit:
                    break
            if len(recoveries) >= limit:
                break
        return {
            "protocolVersion": "0.1",
            "status": "succeeded",
            "count": len(recoveries),
            "recoveries": recoveries,
        }

    def list_host_tasks(
        self,
        *,
        user_subject: str,
        agent_host: str,
        endpoint_key: str,
        active_only: bool = False,
        limit: int = 100,
        terminal_history: bool = False,
        history_task_id: str | None = None,
        host_instance_id: str | None = None,
    ) -> dict:
        endpoint = self.tasks.endpoint_for_key(
            user_subject=user_subject,
            agent_host=agent_host,
            endpoint_key=endpoint_key,
        )
        if terminal_history:
            from agentbridge.workspace.telegram_pilot_identity import historical_private_binding, historical_task_matches

            scope = historical_private_binding(self, endpoint, host_instance_id)
            tasks = []
            if scope:
                candidates = ([self.tasks.get_task(history_task_id, user_subject=user_subject)] if history_task_id else
                              self.tasks.list_tasks(user_subject=user_subject, endpoint_id=endpoint["endpoint_id"],
                                                    terminal_only=True, private_only=True, limit=limit))
                for task in candidates:
                    if historical_task_matches(task, endpoint, scope):
                        try:
                            self.require_task_result_access(user_subject=user_subject, task_id=task["task_id"])
                        except PermissionError:
                            continue
                        tasks.append({"taskId": task["task_id"], "title": task["title"],
                                      "status": task["status"], "createdAt": task["created_at"]})
            return {"verifiedTerminalHistory": True, "endpoint": endpoint_response(endpoint), "tasks": tasks}
        tasks = self.tasks.list_tasks(
            user_subject=user_subject,
            endpoint_id=endpoint["endpoint_id"],
            active_only=active_only,
            private_only=True,
            limit=limit,
        )
        return {
            "protocolVersion": "0.1",
            "status": "succeeded",
            "count": len(tasks),
            "endpoint": endpoint_response(endpoint),
            "tasks": [task_response(task) for task in tasks],
        }

    def require_task_result_access(self, *, user_subject: str, task_id: str) -> None:
        task=self.tasks.get_task(task_id,user_subject=user_subject)
        watch_id=(task.get('summary') or {}).get('businessWatchId')
        if watch_id:
            watch=self.business_watch._owned(user_subject,watch_id)
            self.business_watch._session(user_subject,principal=watch['principal_ref'])
        plan = self.task_plans.get_for_task(parent_task_id=task_id, user_subject=user_subject)
        transform_operations = {}
        if plan:
            # Transforms inherit access from the owned plan's business sources.
            # A name prefix alone must never exempt an operation from authorization.
            self.get_task_plan(user_subject=user_subject, plan_id=plan["plan_id"])
            transform_operations = {
                step["operation_id"]: f"transform.{step['transform_name']}"
                for step in plan["steps"]
                if step["kind"] == "transform" and step.get("operation_id")
            }
        for operation_id in self.tasks.operation_ids_for_task(task_id=task_id, user_subject=user_subject):
            operation = self.operations.get(operation_id)
            if transform_operations.get(operation_id) == operation["capability_name"]:
                self.transforms.get(operation["capability_name"].removeprefix("transform."))
                continue
            self.user_grants.require_capability(user_subject, operation["capability_name"], operation.get("input_summary"))
            if operation["capability_name"] == "oa.template.list" and isinstance(operation.get("result"), dict):
                visible = self.user_grants.filter_templates(user_subject, operation["result"])
                if visible.get("items") != operation["result"].get("items", []):
                    raise PermissionError("Historical task contains templates outside current permissions")

    def get_host_task_snapshot(
        self,
        *,
        user_subject: str,
        agent_host: str,
        endpoint_key: str,
        task_id: str,
        event_limit: int = 100,
        artifact_limit: int = 20,
    ) -> dict:
        endpoint = self.tasks.endpoint_for_key(
            user_subject=user_subject,
            agent_host=agent_host,
            endpoint_key=endpoint_key,
        )
        task = self.tasks.get_task(task_id, user_subject=user_subject)
        if task["agent_host"] != agent_host:
            raise TaskIntegrityError("task belongs to another agent host")
        self.require_task_result_access(user_subject=user_subject, task_id=task_id)
        events = self.tasks.list_events(
            task_id=task_id,
            user_subject=user_subject,
            limit=event_limit,
        )
        artifacts = self.tasks.list_artifacts(
            task_id=task_id,
            user_subject=user_subject,
            limit=artifact_limit,
        )
        interaction = None
        interaction_id = task.get("current_interaction_id")
        if interaction_id:
            try:
                interaction = self.present_interaction(
                    user_subject=user_subject,
                    agent_host=agent_host,
                    endpoint_key=endpoint_key,
                    interaction_id=interaction_id,
                ).get("interaction")
            except (KeyError, RuntimeError, InteractionIntegrityError):
                interaction = None
        plan = self.task_plans.get_for_task(
            parent_task_id=task_id,
            user_subject=user_subject,
        )
        return {
            "protocolVersion": "0.1",
            "schemaVersion": "agentbridge.host-task-snapshot.v1",
            "status": "succeeded",
            **({"batchVerification": self._host_batch_verification(user_subject, task_id)}
               if (task.get("summary") or {}).get("batch") else {}),
            "task": task_response(task),
            "plan": task_plan_response(plan) if plan is not None else None,
            "endpoint": endpoint_response(endpoint),
            "events": [
                {
                    "schema": "agentbridge.timeline-event.v1",
                    "eventId": event["event_id"],
                    "taskId": event["task_id"],
                    "sequence": int(event.get("sequence") or 0),
                    "kind": event["event_type"],
                    "payload": event.get("payload") or {},
                    "causationRef": event.get("causation_ref"),
                    "createdAt": event["created_at"],
                }
                for event in events
            ],
            "interaction": interaction,
            "artifacts": [
                {
                    "schema": "agentbridge.artifact.v1",
                    "artifactId": artifact["artifact_id"],
                    "taskId": artifact["task_id"],
                    "fileName": artifact["filename"],
                    "mediaType": artifact["content_type"],
                    "size": artifact["byte_size"],
                    "status": artifact["state"].upper(),
                    "expiresAt": artifact["expires_at"],
                    "downloadUrl": artifact["download_url"],
                    "regenerable": artifact["artifact_type"]
                    == "certificate_scan",
                }
                for artifact in artifacts
            ],
        }

    def _host_batch_verification(self, subject: str, task_id: str) -> dict | None:
        batch=self.tasks.get_batch_for_task(parent_task_id=task_id,user_subject=subject)
        if batch is None:
            return None
        # Each entry is frozen by the central executor with the exact commit operation,
        # ordinal and its authoritative adapter readback when it completes that item.
        items=batch["items"]
        count=batch["total_count"]
        checked=set()
        if batch["state"]=="succeeded" and len(items)==count:
            for item in items:
                evidence=(item.get("result_summary") or {}).get("verification") or {}
                operation=item.get("operation_id")
                if (operation and item["state"]=="succeeded" and
                    (evidence.get("matched") is True or evidence.get("confirmed") is True)):
                    checked.add(operation)
        return {"taskId":task_id,"batchId":batch["batch_id"],"state":batch["state"],
                "totalCount":count,"verifiedCount":len(checked),
                "allVerified":bool(count and count==batch["succeeded_count"]==len(checked)
                                   and not batch["failed_count"] and not batch["skipped_count"])}

    def resolve_host_task_continuation(
        self,
        *,
        user_subject: str,
        agent_host: str,
        endpoint_key: str,
        task_id: str | None = None,
        ordinal: int | None = None,
        source_client_type: str | None = None,
        cross_endpoint_only: bool = False,
        prefer_active: bool = True,
        prefer_latest: bool = False,
        reuse_selected: bool = True,
        allow_follow_up: bool = False,
        max_age_minutes: int = 1_440,
        limit: int = 8,
    ) -> dict:
        endpoint = self.tasks.endpoint_for_key(
            user_subject=user_subject,
            agent_host=agent_host,
            endpoint_key=endpoint_key,
        )
        selected_task_id = str(task_id or "").strip() or None
        selection_reason = "explicit_task_id" if selected_task_id else None

        if selected_task_id is None and ordinal is not None:
            pending = self.tasks.get_continuation(
                user_subject=user_subject,
                agent_host=agent_host,
                endpoint_id=endpoint["endpoint_id"],
            )
            candidates = (
                pending.get("candidate_task_ids", [])
                if pending and pending.get("state") == "awaiting_selection"
                else []
            )
            index = int(ordinal) - 1
            if index < 0 or index >= len(candidates):
                return {
                    "protocolVersion": "0.2",
                    "status": "not_found",
                    "reason": "continuation_choice_not_found",
                    "count": 0,
                    "candidates": [],
                }
            selected_task_id = candidates[index]
            selection_reason = "candidate_ordinal"

        if (
            selected_task_id is None
            and reuse_selected
            and not prefer_latest
            and source_client_type is None
        ):
            current = self.tasks.get_continuation(
                user_subject=user_subject,
                agent_host=agent_host,
                endpoint_id=endpoint["endpoint_id"],
            )
            if current and current.get("state") == "selected":
                selected_task_id = current.get("selected_task_id")
                selection_reason = "existing_selection"

        if selected_task_id is None:
            candidate_records = self.tasks.continuation_candidates(
                user_subject=user_subject,
                agent_host=agent_host,
                endpoint_id=endpoint["endpoint_id"],
                active_only=prefer_active,
                cross_endpoint_only=cross_endpoint_only,
                source_client_type=source_client_type,
                max_age_minutes=max_age_minutes,
                limit=limit,
            )
            if prefer_active and not candidate_records:
                candidate_records = self.tasks.continuation_candidates(
                    user_subject=user_subject,
                    agent_host=agent_host,
                    endpoint_id=endpoint["endpoint_id"],
                    active_only=False,
                    cross_endpoint_only=cross_endpoint_only,
                    source_client_type=source_client_type,
                    max_age_minutes=max_age_minutes,
                    limit=limit,
                )
            if not candidate_records:
                return {
                    "protocolVersion": "0.2",
                    "status": "not_found",
                    "reason": "continuation_task_not_found",
                    "count": 0,
                    "candidates": [],
                }
            if len(candidate_records) > 1 and not prefer_latest:
                continuation, reused = self.tasks.set_continuation_candidates(
                    user_subject=user_subject,
                    agent_host=agent_host,
                    endpoint_id=endpoint["endpoint_id"],
                    candidate_task_ids=[
                        item["task"]["task_id"] for item in candidate_records
                    ],
                    reason="multiple_candidates",
                )
                return {
                    "protocolVersion": "0.2",
                    "status": "ambiguous",
                    "reason": "multiple_continuation_tasks",
                    "count": len(candidate_records),
                    "continuation": continuation_response(continuation),
                    "candidates": [
                        task_continuation_candidate_response(item, index + 1)
                        for index, item in enumerate(candidate_records)
                    ],
                    "reused": reused,
                }
            selected_task_id = candidate_records[0]["task"]["task_id"]
            selection_reason = (
                "latest_relative_reference"
                if len(candidate_records) > 1
                else "single_candidate"
            )

        # A private continuation changes the active route and can start a host
        # worker. Explicit task snapshots remain available through their own API.
        self.tasks.require_private_coordinator(user_subject, selected_task_id)
        task = self._refresh_host_task_for_continuation(
            user_subject=user_subject,
            task_id=selected_task_id,
        )
        execution_mode = task_continuation_execution_mode(
            task,
            allow_follow_up=allow_follow_up,
        )
        continuation, task, selected_endpoint, reused = (
            self.tasks.select_continuation(
                user_subject=user_subject,
                agent_host=agent_host,
                endpoint_id=endpoint["endpoint_id"],
                task_id=selected_task_id,
                execution_mode=execution_mode,
                reason=selection_reason,
            )
        )
        snapshot = self._host_task_continuation_snapshot(
            user_subject=user_subject,
            task=task,
            endpoint=selected_endpoint,
        )
        presented_interaction = snapshot.pop("interaction", None)
        return {
            "protocolVersion": "0.2",
            "status": "selected",
            "count": 1,
            "task": task_response(task),
            "continuation": continuation_response(continuation),
            "snapshot": snapshot,
            "interaction": presented_interaction,
            "reused": reused,
        }

    def _refresh_host_task_for_continuation(
        self,
        *,
        user_subject: str,
        task_id: str,
    ) -> dict:
        task = self.tasks.get_task(task_id, user_subject=user_subject)
        operation_ids = (
            [task["current_operation_id"]]
            if task.get("current_operation_id")
            else []
        )
        interaction_ids = (
            [task["current_interaction_id"]]
            if task.get("current_interaction_id")
            else []
        )
        if operation_ids or interaction_ids:
            refreshed = self.observe_host_task(
                user_subject=user_subject,
                task_id=task_id,
                operation_ids=operation_ids,
                interaction_ids=interaction_ids,
            )
            return self.tasks.get_task(
                refreshed["task"]["taskId"],
                user_subject=user_subject,
            )
        return task

    def _host_task_continuation_snapshot(
        self,
        *,
        user_subject: str,
        task: dict,
        endpoint: dict,
    ) -> dict:
        origin = next(
            (
                item
                for item in self.tasks.list_endpoints(
                    user_subject=user_subject,
                    active_only=False,
                    limit=500,
                )
                if item["endpoint_id"] == task["origin_endpoint_id"]
            ),
            None,
        )
        operation = None
        if task.get("current_operation_id"):
            try:
                raw_operation = self.operations.get(
                    task["current_operation_id"]
                )
            except KeyError:
                raw_operation = None
            if raw_operation and raw_operation.get("user_subject") == user_subject:
                operation = {
                    "operationId": raw_operation["operation_id"],
                    "capability": raw_operation.get("capability_name"),
                    "status": raw_operation.get("status"),
                    "errorCode": raw_operation.get("error_code"),
                    "createdAt": raw_operation.get("created_at"),
                    "updatedAt": raw_operation.get("updated_at"),
                    "finishedAt": raw_operation.get("finished_at"),
                }
        interaction_summary = None
        presented_interaction = None
        if task.get("current_interaction_id"):
            try:
                _record, _resource, interaction = self._load_interaction(
                    user_subject=user_subject,
                    interaction_id=task["current_interaction_id"],
                )
            except (KeyError, InteractionIntegrityError):
                interaction = None
            if interaction:
                interaction_summary = {
                    "interactionId": interaction.get("interactionId"),
                    "type": interaction.get("type"),
                    "state": interaction.get("state"),
                    "systemId": interaction.get("systemId"),
                    "expiresAt": interaction.get("expiresAt"),
                }
                if interaction.get("state") in {"pending", "processing"}:
                    try:
                        presented = self.present_interaction(
                            user_subject=user_subject,
                            agent_host=endpoint["agent_host"],
                            endpoint_key=endpoint["endpoint_key"],
                            interaction_id=task["current_interaction_id"],
                        )
                    except (KeyError, RuntimeError):
                        presented = None
                    if presented:
                        presented_interaction = presented.get("interaction")
        events = self.tasks.list_events(
            task_id=task["task_id"],
            user_subject=user_subject,
            limit=12,
        )
        return {
            "summary": {
                "taskId": task["task_id"],
                "title": task["title"],
                "status": task["status"],
                "phase": task_continuation_phase(task),
                "origin": (
                    {
                        "clientType": origin.get("client_type"),
                        "label": origin.get("label"),
                    }
                    if origin
                    else None
                ),
                "operation": operation,
                "interaction": interaction_summary,
                "updatedAt": task["updated_at"],
                "finishedAt": task.get("finished_at"),
            },
            "recentEvents": [
                {
                    "eventType": event["event_type"],
                    "createdAt": event["created_at"],
                }
                for event in events[-8:]
            ],
            "interaction": presented_interaction,
        }

    def get_host_cross_endpoint_context(
        self,
        *,
        user_subject: str,
        agent_host: str,
        endpoint_key: str,
        host_instance_id: str | None = None,
        token_id: str | None = None,
        pairing_protocol: Any = None,
        max_age_minutes: int = 360,
        limit: int = 12,
    ) -> dict:
        endpoint = self.tasks.endpoint_for_key(
            user_subject=user_subject,
            agent_host=agent_host,
            endpoint_key=endpoint_key,
        )
        max_age_minutes = min(max(int(max_age_minutes), 1), 1_440)
        limit = min(max(int(limit), 1), 20)
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)
        endpoints = {
            item["endpoint_id"]: item
            for item in self.tasks.list_endpoints(
                user_subject=user_subject,
                active_only=False,
                limit=500,
            )
        }
        from agentbridge.workspace.host_instances import context_endpoint_ids
        allowed = context_endpoint_ids(self, user_subject, agent_host, host_instance_id, endpoints)
        if endpoint["endpoint_id"] not in allowed:
            raise PermissionError("Conversation does not belong to the registered host instance")
        min_epoch = None
        if agent_host in PRIVATE_BOT_HOSTS and host_instance_id:
            from agentbridge.workspace.telegram_pair_migration import grant_generation, private_telegram_allowed
            with self.tasks._connect() as db:
                if endpoint["client_type"] == "telegram":
                    if endpoint["state"] != "active" or (token_id and endpoint["token_id"] != token_id):
                        raise PermissionError("An active original private Telegram endpoint is required")
                    if not private_telegram_allowed(
                        db, agent_host, user_subject, host_instance_id,
                        endpoint, token_id or endpoint["token_id"], pairing_protocol,
                    ):
                        raise PermissionError("Current private Telegram pairing and protocol required")
                    if agent_host == "nanobot":
                        grant = grant_generation(
                            db, user_subject, host_instance_id,
                            endpoint["account_id"], endpoint["external_subject"],
                        )
                        if grant:
                            min_epoch = grant["confirmed_at"]
                else:
                    filtered = set()
                    for ep_id in allowed:
                        candidate = endpoints.get(ep_id)
                        if not candidate or candidate.get("client_type") != "telegram":
                            filtered.add(ep_id)
                            continue
                        if candidate.get("state") != "active":
                            continue
                        if not private_telegram_allowed(
                            db, agent_host, user_subject, host_instance_id,
                            candidate, token_id or candidate["token_id"], pairing_protocol,
                        ):
                            continue
                        filtered.add(ep_id)
                        if agent_host == "nanobot":
                            grant = grant_generation(
                                db, user_subject, host_instance_id,
                                candidate["account_id"], candidate["external_subject"],
                            )
                            if grant:
                                min_epoch = max(min_epoch or 0.0, float(grant["confirmed_at"]))
                    allowed = filtered
        selected = []
        for entry in reversed(
            self.tasks.list_timeline(
                user_subject=user_subject,
                limit=min(500, max(limit * 10, 100)),
                chat_endpoints=list(allowed), entry_type="chat_message",
            )
        ):
            if entry.get("entry_type") != "chat_message":
                continue
            if entry.get("source_endpoint_id") == endpoint["endpoint_id"] or entry.get("source_endpoint_id") not in allowed:
                continue
            created_at = _parse_utc(entry.get("created_at"))
            if created_at is None or created_at < cutoff:
                continue
            if min_epoch is not None and created_at.timestamp() <= min_epoch:
                continue
            role = str(entry.get("role") or "").strip()
            text = str(entry.get("text") or "").strip()
            if role not in {"user", "assistant"} or not text:
                continue
            source = endpoints.get(entry.get("source_endpoint_id"))
            selected.append(
                {
                    **timeline_entry_response(entry),
                    "source": {
                        "clientType": (
                            source.get("client_type") if source else "unknown"
                        ),
                        "label": source.get("label") if source else None,
                    },
                }
            )
            if len(selected) >= limit:
                break
        selected.reverse()
        return {
            "protocolVersion": "0.1",
            "status": "succeeded",
            "endpoint": {
                "clientType": endpoint["client_type"],
                "label": endpoint.get("label"),
            },
            "maxAgeMinutes": max_age_minutes,
            "count": len(selected),
            "entries": selected,
        }

    def confirm_workspace_link(
        self,
        *,
        user_subject: str,
        token_id: str,
        agent_host: str,
        endpoint_key: str,
        client_type: str,
        external_subject: str,
        conversation_ref: str,
        link_code: str,
        account_id: str | None = None,
        label: str | None = None,
        route: dict | None = None,
        connection=None,
    ) -> dict:
        endpoint, _reused = self.tasks.ensure_endpoint(
            user_subject=user_subject,
            token_id=token_id,
            agent_host=agent_host,
            endpoint_key=endpoint_key,
            client_type=client_type,
            external_subject=external_subject,
            account_id=account_id,
            conversation_ref=conversation_ref,
            label=label,
            route=route,
            capabilities=["workspace.link.confirm"],
            connection=connection,
        )
        link = self.workspace.confirm_link(
            link_code=link_code,
            user_subject=user_subject,
            approver_endpoint_id=endpoint["endpoint_id"],
            connection=connection,
        )
        return {
            "protocolVersion": "0.1",
            "status": "succeeded",
            "link": {
                "challengeId": link["challenge_id"],
                "state": link["state"],
                "expiresAt": link["expires_at"],
            },
        }

    def register_workspace_endpoint(self, *, account_id: str) -> dict:
        account = self.workspace.get_account(account_id)
        endpoint, reused = self.tasks.ensure_endpoint(
            user_subject=account["user_subject"],
            token_id=f"workspace-account:{account_id}",
            agent_host="openclaw",
            endpoint_key=account["endpoint_key"],
            client_type="web",
            external_subject=account_id,
            account_id=account_id,
            conversation_ref=account["openclaw_session_key"],
            label=f"Agent Workspace: {account['username']}",
            route={},
            capabilities=[
                "workspace.chat",
                "workspace.task.read",
                "workspace.interaction.open",
            ],
        )
        account = self.workspace.attach_endpoint(
            account_id=account_id,
            endpoint_id=endpoint["endpoint_id"],
        )
        return {
            "account": account,
            "endpoint": endpoint,
            "reused": reused,
        }

    def redeem_workspace_gateway_grant(
        self,
        *,
        user_subject: str,
        agent_host: str,
        endpoint_key: str,
        session_key: str,
        grant: str,
        turn_ref: str | None = None,
    ) -> dict:
        endpoint = self.tasks.endpoint_for_key(
            user_subject=user_subject,
            agent_host=agent_host,
            endpoint_key=endpoint_key,
        )
        if endpoint["client_type"] != "web":
            raise PermissionError(
                "workspace gateway binding requires a web endpoint"
            )
        redeemed = self.workspace.redeem_gateway_grant(
            grant=grant,
            user_subject=user_subject,
            endpoint_key=endpoint_key,
            session_key=session_key,
            turn_ref=turn_ref,
        )
        binding = {
            "endpointKey": redeemed["endpoint_key"],
            "sessionKey": redeemed["session_key"],
        }
        if redeemed["turn_ref"] is not None:
            binding["turnRef"] = redeemed["turn_ref"]
            trial = self.workspace.skill_trial_for_turn(
                account_id=redeemed['account_id'], user_subject=user_subject,
                turn_ref=redeemed['turn_ref'])
            if trial:
                sample = self.skill_authoring.workspace_trial_receipt(user_subject, trial)
                binding['skillTrial'] = {**trial, **({'test_id': sample['test_id']} if sample else {})}
        return {
            "protocolVersion": "0.1",
            "status": "succeeded",
            "binding": binding,
        }

    def resolve_workspace_gateway_session(
        self,
        *,
        user_subject: str,
        agent_host: str,
        session_key: str,
    ) -> dict:
        account = self.workspace.resolve_gateway_session(
            user_subject=user_subject,
            session_key=session_key,
        )
        endpoint = self.tasks.endpoint_for_key(
            user_subject=user_subject,
            agent_host=agent_host,
            endpoint_key=account["endpoint_key"],
        )
        if (
            endpoint["client_type"] != "web"
            or endpoint["endpoint_id"] != account["endpoint_id"]
        ):
            raise PermissionError(
                "workspace gateway session is not linked to an active web endpoint"
            )
        return {
            "protocolVersion": "0.1",
            "status": "succeeded",
            "binding": {
                "endpointKey": account["endpoint_key"],
                "sessionKey": account["openclaw_session_key"],
            },
        }

    def interaction_required_scopes(
        self,
        *,
        user_subject: str,
        interaction_id: str,
    ) -> frozenset[str]:
        record = self.interactions.get(
            interaction_id,
            user_subject=user_subject,
        )
        resume_spec = record.get("resume_spec")
        if not isinstance(resume_spec, dict) or resume_spec.get("kind") != "capability":
            scopes = frozenset({f"{record['system_id']}:read"})
            if isinstance(resume_spec, dict) and resume_spec.get("kind") == "session_ready":
                task_id = self.tasks.task_id_for_interaction(interaction_id, user_subject=user_subject)
                preceding = self.tasks.operation_before_interaction(
                    task_id=task_id, user_subject=user_subject, interaction_id=interaction_id,
                ) if task_id else None
                if preceding is not None:
                    operation = self.operations.get(preceding["operation_id"])
                    spec = self.registry.get(operation["capability_name"])
                    if spec.effect == "read" and spec.system == record["system_id"]:
                        scopes |= self.planning_required_scopes(spec.name)
            return scopes
        capability_name = str(resume_spec.get("capability") or "")
        try:
            spec = self.registry.get(capability_name)
        except KeyError as exc:
            raise InteractionIntegrityError(
                "interaction resume capability is not registered"
            ) from exc
        if spec.effect == "read":
            return self.planning_required_scopes(spec.name)
        try:
            return capability_required_scopes(capability_name)
        except KeyError as exc:
            raise InteractionIntegrityError(str(exc)) from exc

    def resume_interaction(
        self,
        *,
        user_subject: str,
        interaction_id: str,
        idempotency_key: str | None = None,
    ) -> dict:
        record, resource, interaction = self._load_interaction(
            user_subject=user_subject,
            interaction_id=interaction_id,
        )
        if record["interaction_type"] == "business_input" and record["resume_spec"].get("businessDraft") == "v1":
            from agentbridge.core.business_drafts import BusinessDraftService
            continued = BusinessDraftService(self).resume_successor(resource["submission_id"], user_subject=user_subject)
            if continued is not None:
                return continued
        if not resource.get("commit_operation_id") and not resource.get("consume_operation_id"):
            self.validate_skill_task(user_subject, self.tasks.task_id_for_interaction(interaction_id, user_subject=user_subject))
        plan_binding = self.task_plans.step_for_interaction(
            interaction_id,
            user_subject=user_subject,
        )
        if plan_binding is not None:
            bound_plan, _bound_step = plan_binding
            if bound_plan["state"] not in ACTIVE_PLAN_STATES:
                return {
                    "protocolVersion": "0.1",
                    "status": bound_plan["state"],
                    "interaction": interaction,
                    "plan": task_plan_response(bound_plan),
                    "resumedFromInteractionId": interaction_id,
                    "taskId": bound_plan["parent_task_id"],
                }
            if not bound_plan.get("commit_operation_id"):
                try:
                    self.validate_task_plan_execution(bound_plan)
                except PlanValidationError as exc:
                    return self.task_plan_runtime.reject(bound_plan, exc)
        if interaction["state"] in {
            "declined",
            "expired",
            "failed",
            "superseded",
        }:
            if plan_binding is not None:
                plan_response = self.task_plan_runtime.handle_terminal_interaction(
                    user_subject=user_subject,
                    interaction_id=interaction_id,
                    interaction_state=interaction["state"],
                )
                if plan_response is not None:
                    return {
                        **plan_response,
                        "interaction": interaction,
                        "resumedFromInteractionId": interaction_id,
                        "taskId": bound_plan["parent_task_id"],
                    }
            return _interaction_not_ready_response(interaction)
        if interaction["resume"]["completed"]:
            if plan_binding is not None:
                return {
                    "protocolVersion": "0.1",
                    "status": "already_resumed",
                    "interaction": interaction,
                    "plan": task_plan_response(bound_plan),
                    "resumedFromInteractionId": interaction_id,
                    "taskId": bound_plan["parent_task_id"],
                }
            operation_id = resource.get("consume_operation_id") or resource.get(
                "commit_operation_id"
            )
            operation = self.operations.get(operation_id) if operation_id else None
            if operation and resource.get("commit_operation_id") and operation["status"] == "succeeded":
                batch_task_id = self.tasks.task_id_for_operation(operation_id, user_subject=user_subject)
                if batch_task_id and self.tasks.get_batch_for_task(parent_task_id=batch_task_id, user_subject=user_subject):
                    recovered = self._apply_batch_operation_response(
                        user_subject=user_subject, task_id=batch_task_id,
                        capability_name=operation["capability_name"], response=operation_response(operation),
                    )
                    return {**recovered, "taskId": batch_task_id, "resumedFromInteractionId": interaction_id}
            return {
                "protocolVersion": "0.1",
                "status": "already_resumed",
                "interaction": interaction,
                "operation": operation_response(operation) if operation else None,
            }

        if not interaction["resume"]["ready"]:
            return _interaction_not_ready_response(interaction)

        resume_spec = record["resume_spec"]
        if resume_spec["kind"] == "session_ready":
            session = self.sessions.get(record["session_id"])
            if session["state"] != "active":
                return _interaction_not_ready_response(
                    interaction,
                    code="SESSION_NOT_ACTIVE",
                    message="The authenticated session is no longer active.",
                )
            if plan_binding is not None:
                self.tasks.link_interaction(
                    task_id=bound_plan["parent_task_id"],
                    user_subject=user_subject,
                    interaction_record=record,
                    interaction=interaction,
                )
                plan_response = self.task_plan_runtime.resume_after_session(
                    user_subject=user_subject,
                    interaction_id=interaction_id,
                )
                if plan_response is not None:
                    return {
                        **plan_response,
                        "resumedFromInteractionId": interaction_id,
                        "taskId": bound_plan["parent_task_id"],
                    }
            if resume_spec.get("workspaceLogin"):
                # The Workspace observer owns the saved read. A second caller only sees its task status.
                task_id = resume_spec["taskId"]
                task = self.tasks.get_task(task_id, user_subject=user_subject)
                return {"protocolVersion": "0.1", "status": "succeeded", "taskId": task_id,
                        "taskStatus": task["status"], "result": {"session": self._session_response(session)}}
            continued = (
                self._resume_login_read(user_subject=user_subject, record=record)
                if plan_binding is None else None
            )
            if continued is not None:
                return continued
            return {
                "protocolVersion": "0.1",
                "status": "succeeded",
                "interaction": interaction,
                "result": {"session": self._session_response(session)},
                "nextAction": {"type": "retry_original_request"},
            }

        if resume_spec["kind"] != "capability":
            raise InteractionIntegrityError("unsupported interaction resume kind")
        session = self.sessions.get(record["session_id"])
        resume_epoch = session.get("last_verified_at") or session["updated_at"]
        task_id = self.tasks.task_id_for_interaction(
            record["interaction_id"],
            user_subject=user_subject,
        )
        response = self.invoke(
            user_subject=user_subject,
            capability_name=resume_spec["capability"],
            arguments=resume_spec["arguments"],
            idempotency_key=idempotency_key
            or f"interaction-resume:{record['interaction_id']}:{resume_epoch}",
            task_id=task_id,
            host_type="interaction_resume",
            host_run_id=record["interaction_id"],
        )
        if plan_binding is not None:
            self.tasks.link_interaction(
                task_id=bound_plan["parent_task_id"],
                user_subject=user_subject,
                interaction_record=record,
                interaction=interaction,
            )
            plan_response = self.task_plan_runtime.resume_after_capability(
                user_subject=user_subject,
                interaction_id=interaction_id,
                response=response,
            )
            if plan_response is not None:
                return {
                    **plan_response,
                    "resumedFromInteractionId": record["interaction_id"],
                    "taskId": bound_plan["parent_task_id"],
                }
        if task_id:
            operation_id = response.get("operationId")
            next_interaction = response.get("interaction")
            self.observe_host_task(
                user_subject=user_subject,
                task_id=task_id,
                operation_ids=[operation_id] if operation_id else [],
                interaction_ids=(
                    [next_interaction["interactionId"]]
                    if isinstance(next_interaction, dict)
                    and next_interaction.get("interactionId")
                    else []
                ),
            )
        return {
            **response,
            "resumedFromInteractionId": record["interaction_id"],
            "taskId": task_id,
        }

    def _resume_login_read(self, *, user_subject: str, record: dict) -> dict | None:
        return resume_login_read(self, user_subject=user_subject, record=record)

    def _interaction_resource(self, record: dict) -> dict:
        interaction_type = record["interaction_type"]
        if interaction_type == "credential":
            resource = self.challenges.get(self._credential_challenge_id(record))
        elif interaction_type == "business_input":
            resource = self.field_submissions.get(record["resource_id"])
        elif interaction_type == "execution_authorization":
            resource = self.write_authorizations.get(record["resource_id"])
        else:
            raise InteractionIntegrityError("unsupported interaction type")
        if any(
            (
                resource["user_subject"] != record["user_subject"],
                resource["system_id"] != record["system_id"],
                resource["session_id"] != record["session_id"],
            )
        ):
            raise InteractionIntegrityError(
                "interaction binding does not match its trusted resource"
            )
        return resource

    def _load_interaction(
        self,
        *,
        user_subject: str,
        interaction_id: str,
    ) -> tuple[dict, dict, dict]:
        record = self.interactions.get(
            interaction_id,
            user_subject=user_subject,
        )
        resource = self._interaction_resource(record)
        envelope = build_interaction_envelope(record, resource)
        from . import telegram_interaction_closures
        telegram_interaction_closures.observe(self, record, envelope)
        task_id = self.tasks.task_id_for_interaction(interaction_id, user_subject=user_subject)
        batch = self.tasks.get_batch_for_task(parent_task_id=task_id, user_subject=user_subject) if task_id else None
        if batch:
            envelope["display"]["batch"] = {"schemaVersion": "agentbridge.batch-view.v1",
                "totalCount": int(batch["total_count"]), "currentIndex": int(batch["current_ordinal"]),
                "succeededCount": int(batch["succeeded_count"]), "state": batch["state"]}
        return record, resource, envelope

    def _present_interaction_for_endpoint(
        self,
        *,
        record: dict,
        resource: dict,
        interaction: dict,
        endpoint: dict,
        continuous_flow: bool = False,
    ) -> dict:
        task_id = self.tasks.task_id_for_interaction(
            record["interaction_id"], user_subject=record["user_subject"]
        )
        flow_enabled = continuous_flow or (
            FLOW_ENDPOINT_CAPABILITY in (endpoint.get("capabilities") or [])
        )
        if record["interaction_type"] == "business_input":
            presentation = self.field_submissions.create_presentation(
                resource["submission_id"],
                user_subject=record["user_subject"],
                endpoint_id=endpoint["endpoint_id"],
            )
            return continuous_flow_presentation({
                **interaction,
                "presentation": {
                    **interaction["presentation"],
                    "url": presentation["card_url"],
                    "endpointId": endpoint["endpoint_id"],
                    "presentationId": presentation["presentation_id"],
                    "individualized": True,
                },
            }, task_id=task_id, enabled=flow_enabled)
        if record["interaction_type"] != "execution_authorization":
            return {
                **interaction,
                "presentation": {
                    **interaction["presentation"],
                    "endpointId": endpoint["endpoint_id"],
                    "individualized": False,
                },
            }
        presentation = self.write_authorizations.create_presentation(
            resource["authorization_id"],
            user_subject=record["user_subject"],
            endpoint_id=endpoint["endpoint_id"],
        )
        return continuous_flow_presentation({
            **interaction,
            "presentation": {
                **interaction["presentation"],
                "url": presentation["card_url"],
                "endpointId": endpoint["endpoint_id"],
                "presentationId": presentation["presentation_id"],
                "individualized": True,
            },
        }, task_id=task_id, enabled=flow_enabled)

    @staticmethod
    def _credential_challenge_id(record: dict) -> str:
        # Read both legacy records and task-scoped credentials before enabling
        # new writers, so the next release has a compatible rollback target.
        return record["resume_spec"].get("challengeId") or record["resource_id"]

    def _credential_interaction(
        self, challenge: dict, *, task_id: str | None = None, continue_after_login: bool = False,
        workspace_login: dict | None = None,
    ) -> dict:
        with store_transaction(self.interactions) as connection:
            record = self.interactions.register(
                interaction_type="credential",
                user_subject=challenge["user_subject"],
                system_id=challenge["system_id"],
                session_id=challenge["session_id"],
                operation_id=None,
                resource_id=(f"{challenge['challenge_id']}:{task_id}" if task_id else challenge["challenge_id"]),
                title=f"登录{challenge['system_name']}",
                message="请在 AgentBridge 安全页面完成登录，凭据不会经过智能体。",
                display={
                    "systemName": challenge["system_name"],
                    "expectedPrincipalRef": challenge.get("expected_principal_ref"),
                },
                resume_spec={
                    "kind": "session_ready",
                    "systemId": challenge["system_id"],
                    **({"workspaceLogin": workspace_login} if task_id and workspace_login else {}),
                    **({"continueAfterLogin":True} if task_id and continue_after_login else {}),
                    **({"challengeId": challenge["challenge_id"], "taskId": task_id} if task_id else {}),
                },
                created_at=challenge["created_at"],
                expires_at=challenge["expires_at"],
                connection=connection,
            )
            interaction = build_interaction_envelope(record, challenge)
            if task_id:
                self.tasks.link_interaction(task_id=task_id, user_subject=challenge["user_subject"],
                                            interaction_record=record, interaction=interaction, connection=connection)
        return interaction

    def _guard_pending_preparation(self, *, context, session, arguments, definition, adapter=None, worker=None, acquire_worker=None):
        if session.get("system_id") != "oa" or not isinstance(arguments.get("affair_id"), str):
            return
        # Batch preparation uses the same exact item's capability pair as the
        # single-item path. Other OA writes (draft creation etc.) do not collide.
        commit = definition.get("commit_capability")
        single = [name for name, item in _TRUSTED_WRITE_DEFINITIONS.items()
                  if item.get("commit_capability") == commit
                  and tuple(item.get("context_fields") or ()) == ("affair_id",)]
        if len(single) != 1:
            raise CapabilityRejected("OA_PENDING_CONTEXT_INVALID", "无法确定原 OA 待办的办理合同，请先核对原任务。")
        from agentbridge.core.actionable_results import oa_preparation_conflicts, ActionableResultError
        from agentbridge.core.oa_pending_recovery import recovery_permit, guard_recovery_live, OaPendingRecoveryError
        try:
            permit = recovery_permit(self, subject=context.user_subject, task_id=context.task_id, session=session)
            if permit is not None:
                if (permit["affairId"] != arguments["affair_id"] or permit["prepareCapability"] != single[0]
                        or permit["commitCapability"] != commit):
                    raise OaPendingRecoveryError("OA_RECOVERY_PERMIT_INVALID", "恢复许可不能用于另一事项或业务动作。")
                live_worker = worker if worker is not None else acquire_worker() if acquire_worker else None
                if live_worker is None or adapter is None:
                    raise OaPendingRecoveryError("OA_RECOVERY_READ_REQUIRED", "恢复办理必须先重新核对原事项。")
                guard_recovery_live(self, subject=context.user_subject, task_id=context.task_id,
                                    session=session, adapter=adapter, worker=live_worker)
            conflicts = oa_preparation_conflicts(self, user_subject=session["user_subject"], session=session,
                selections=[{"affairId": arguments["affair_id"], "prepareCapability": single[0], "commitCapability": commit}],
                exclude_task_id=context.task_id)
            if permit is not None:
                conflicts = [item for item in conflicts if not (item["taskId"] == permit["originTaskId"]
                    and item["state"] == "outcome_unknown" and item["identityVerified"])]
        except (ActionableResultError, OaPendingRecoveryError) as exc:
            raise CapabilityRejected(exc.code, str(exc)) from exc
        if conflicts:
            unresolved = any(item["state"] in {"outcome_unknown", "running"} or not item["identityVerified"] for item in conflicts)
            raise CapabilityRejected(
                "OA_PENDING_RESULT_UNRESOLVED" if unresolved else "OA_PENDING_ALREADY_PREPARED",
                "同一 OA 待办已有执行或结果待核对，请先核对原任务，不会创建新的授权或提交。" if unresolved
                else "同一 OA 待办已有办理任务，请从原任务继续或查看结果。",
            )

    def _controlled_writes(self) -> ControlledWriteExecutor:
        # Bind at each entry so callers replacing a registry/store/callback before
        # invocation use the current collaborators, without rebuilding any stores.
        from agentbridge.core.business_drafts import BusinessDraftService
        return ControlledWriteExecutor(ControlledWriteDependencies(
            registry=self.registry,
            tasks=self.tasks,
            field_submissions=self.field_submissions,
            write_authorizations=self.write_authorizations,
            user_grants=self.user_grants,
            task_plans=self.task_plans,
            governance_policies=self.governance_policies,
            trusted_card_base_url=self.trusted_card_base_url,
            business_input_interaction=self._business_input_interaction,
            execution_authorization_interaction=self._execution_authorization_interaction,
            pending_batch_definition=self._pending_batch_definition,
            guard_skill_authorization=self.guard_skill_authorization,
            validate_task_plan_execution=self.validate_task_plan_execution,
            business_draft_source_context=BusinessDraftService(self).source_context,
            business_draft_successor=BusinessDraftService(self).prepare_successor,
            guard_pending_preparation=self._guard_pending_preparation,
            guard_pending_recovery=self._guard_pending_recovery,
        ))

    def _guard_pending_recovery(self, *, context, session, adapter=None, worker=None, plan=None, authorization=None, connection=None):
        from agentbridge.core.oa_pending_recovery import recovery_permit, guard_recovery_live, OaPendingRecoveryError
        try:
            if connection is None:
                with self.tasks._connect() as owned:
                    rows = owned.execute("SELECT task_id FROM task_operations WHERE operation_id=? AND user_subject=?",
                                         ((authorization or {}).get("prepare_operation_id"), context.user_subject)).fetchall()
            else:
                rows = connection.execute("SELECT task_id FROM task_operations WHERE operation_id=? AND user_subject=?",
                                          ((authorization or {}).get("prepare_operation_id"), context.user_subject)).fetchall()
            authority_task_id = rows[0]["task_id"] if len(rows) == 1 else None
            permit = recovery_permit(self, subject=context.user_subject, task_id=authority_task_id,
                                     session=session, connection=connection)
            context_permit = recovery_permit(self, subject=context.user_subject, task_id=context.task_id,
                                             session=session, connection=connection)
            if (permit is not None or context_permit is not None) and authority_task_id != context.task_id:
                raise OaPendingRecoveryError("OA_RECOVERY_PERMIT_INVALID", "恢复授权只能由原恢复任务提交。")
            if permit is None:
                return
            if (context.spec.name != permit["commitCapability"] or (plan or {}).get("target", {}).get("affair_id") != permit["affairId"]):
                raise OaPendingRecoveryError("OA_RECOVERY_PERMIT_INVALID", "恢复许可与本次提交不一致。")
            if connection is None:
                guard_recovery_live(self, subject=context.user_subject, task_id=context.task_id,
                    session=session, adapter=adapter, worker=worker, target=plan["target"])
        except OaPendingRecoveryError as exc:
            raise CapabilityRejected(exc.code, str(exc)) from exc

    def _business_input_interaction(self, submission: dict, *, connection=None) -> dict:
        schema = submission["form_schema"]
        record = self.interactions.register(
            interaction_type="business_input",
            user_subject=submission["user_subject"],
            system_id=submission["system_id"],
            session_id=submission["session_id"],
            operation_id=submission["create_operation_id"],
            resource_id=submission["submission_id"],
            title=str(schema.get("title") or "填写业务信息"),
            message=str(
                schema.get("notice")
                or "请在 AgentBridge 安全页面填写业务信息。"
            ),
            display={
                "systemName": schema.get("system"),
                "effect": schema.get("effect"),
                "fieldCount": len(schema.get("fields") or []),
            },
            resume_spec={
                "kind": "capability",
                "capability": submission["capability_name"],
                **({"businessDraft": "v1"} if schema.get("_agentbridge_business_draft") == "v1" else {}),
                "arguments": {
                    **dict(schema.get("_agentbridge_resume_arguments") or {}),
                    "input_submission_id": submission["submission_id"],
                },
            },
            created_at=submission["created_at"],
            expires_at=submission["expires_at"],
            connection=connection,
        )
        return build_interaction_envelope(record, submission)

    def _execution_authorization_interaction(self, authorization: dict, *, connection=None) -> dict:
        summary = authorization["summary"]
        record = self.interactions.register(
            interaction_type="execution_authorization",
            user_subject=authorization["user_subject"],
            system_id=authorization["system_id"],
            session_id=authorization["session_id"],
            operation_id=authorization["prepare_operation_id"],
            resource_id=authorization["authorization_id"],
            title=str(summary.get("title") or "确认执行计划"),
            message="请核对冻结计划并决定是否允许 AgentBridge 执行。",
            display={
                "systemName": summary.get("system"),
                "effect": summary.get("effect"),
                "fieldCount": len(summary.get("fields") or []),
            },
            resume_spec={
                "kind": "capability",
                "capability": authorization["capability_name"],
                "arguments": {
                    "authorization_id": authorization["authorization_id"],
                },
            },
            created_at=authorization["created_at"],
            expires_at=authorization["expires_at"],
            connection=connection,
        )
        return build_interaction_envelope(record, authorization)

    @contextmanager
    def authentication_worker(
        self,
        session: dict,
        adapter: object,
    ) -> Iterator[object]:
        runtime = self._runtime_for_system(session["system_id"])
        if runtime is None:
            raise KeyError(
                f"central runtime is not configured for {session['system_id']}"
            )
        registered_adapter, worker_factory = runtime
        if registered_adapter is not adapter:
            raise ValueError("authentication adapter does not match the session system")
        with self._session_lock(session["session_id"]):
            with worker_factory(session, adapter) as worker:
                yield worker

    @contextmanager
    def remote_authentication_worker(
        self,
        session: dict,
        adapter: object,
        cdp_endpoint: str,
    ) -> Iterator[object]:
        runtime = self._runtime_for_system(session["system_id"])
        if runtime is None:
            raise KeyError(
                f"central runtime is not configured for {session['system_id']}"
            )
        registered_adapter, _worker_factory = runtime
        if registered_adapter is not adapter:
            raise ValueError("authentication adapter does not match the session system")
        contract = adapter.authentication_contract()
        allowed_origins = set(contract.get("allowed_origins") or ())
        allowed_origins.add(contract["origin"])
        with self._session_lock(session["session_id"]):
            with AttachedCentralBrowserWorker(
                cdp_endpoint=cdp_endpoint,
                allowed_origins=allowed_origins,
            ) as worker:
                yield worker

    @contextmanager
    def _observed_worker(self, worker_factory, session, adapter, trace_id, operation_id):
        """Measure actual worker acquisition/cleanup separately from its use."""
        timing = {"trace_id": trace_id, "operation_id": operation_id}
        manager = worker_factory(session, adapter)
        with self.runtime_governance.timing(**timing, stage="worker.start"):
            worker = manager.__enter__()
        try:
            yield worker
        except BaseException:
            with self.runtime_governance.timing(**timing, stage="worker.close"):
                suppressed = manager.__exit__(*sys.exc_info())
            if not suppressed:
                raise
        else:
            with self.runtime_governance.timing(**timing, stage="worker.close"):
                manager.__exit__(None, None, None)

    def _invoke_adapter(
        self,
        *args,
        **kwargs,
    ) -> dict:
        context = kwargs.get("context")
        if context is None and args:
            context = args[0]
        trace_id = getattr(context, "trace_id", None)
        if not trace_id:
            return self._invoke_adapter_unobserved(*args, **kwargs)
        capability_name = str(kwargs.get("capability_name") or context.spec.name)
        system_id = str(kwargs.get("system_id") or context.spec.system)
        if context.spec.effect == "read":
            boundary = "B1_READ_ONLY"
        elif capability_name in _TRUSTED_WRITE_COMMITS:
            boundary = "B4_COMMIT_ATTEMPTED"
        else:
            boundary = "B2_INTERACTION_CREATED"
        started = perf_counter()
        span = self.runtime_governance.start_span(
            trace_id=trace_id,
            stage="adapter.request",
            operation_id=context.operation_id,
            system_id=system_id,
            capability_name=capability_name,
            side_effect_boundary=boundary,
        )
        try:
            with self.runtime_governance.timing_batch(), adapter_timing_scope(lambda stage: self.runtime_governance.timing(
                    trace_id=trace_id, operation_id=context.operation_id, stage=stage)):
                result = self._invoke_adapter_unobserved(*args, **kwargs)
        except Exception as exc:
            failure = classify_runtime_error(exc)
            self.runtime_governance.finish_span(
                span["span_id"],
                status=("waiting" if isinstance(exc, RequiresUserAction) else
                        "unknown" if failure["code"] == "RESULT_UNKNOWN" else "failed"),
                error_code=failure["code"],
                side_effect_boundary=boundary,
                duration_ms=round((perf_counter() - started) * 1000),
            )
            raise
        else:
            finished_boundary = (
                "B5_VERIFIED"
                if capability_name in _TRUSTED_WRITE_COMMITS
                else boundary
            )
            self.runtime_governance.finish_span(
                span["span_id"],
                status="succeeded",
                side_effect_boundary=finished_boundary,
                duration_ms=round((perf_counter() - started) * 1000),
            )
            return result

    def _invoke_adapter_unobserved(
        self,
        *,
        context: CapabilityContext,
        user_subject: str,
        system_id: str,
        adapter: object,
        worker_factory: WorkerFactory,
        capability_name: str,
        arguments: dict,
        task_id: str | None = None,
    ) -> dict:
        if task_id and (capability_name in _TRUSTED_WRITE_DEFINITIONS or capability_name in _TRUSTED_WRITE_COMMITS):
            parent_plan = self.task_plans.get_for_task(parent_task_id=task_id, user_subject=user_subject)
            if parent_plan is not None:
                try:
                    self.validate_task_plan_execution(parent_plan)
                except PlanValidationError as exc:
                    raise CapabilityRejected(exc.code, exc.message) from exc
        self._controlled_writes().assert_write_allowed(context=context, system_id=system_id)
        session = self.sessions.find(user_subject=user_subject, system_id=system_id)
        if session is None or session["state"] != "active":
            raise login_required_action(user_subject, system_id, session)

        document_search = capability_name == DOCUMENT_CERTIFICATE_SEARCH_CAPABILITY
        with self._session_lock(
            session["session_id"],
            wait_seconds=1.0 if document_search else None,
            trace_id=context.trace_id,
            operation_id=context.operation_id,
            purpose="adapter",
        ):
            session = self.sessions.get(session["session_id"])
            if session["state"] != "active":
                raise login_required_action(user_subject, system_id, session)
            try:
                state = self.session_states.load(session["session_id"])
            except SessionStateAccessDenied as exc:
                raise _session_runtime_mismatch_action(user_subject, session) from exc
            except SessionSecretError as exc:
                raise _session_state_unavailable_action(user_subject, session) from exc
            if state is None:
                expired_session = self.sessions.mark_expired(
                    session["session_id"],
                    "Encrypted session state is missing.",
                    source=f"capability:{capability_name}",
                )
                raise login_required_action(user_subject, system_id, expired_session)
            prepare_definition = _TRUSTED_WRITE_DEFINITIONS.get(capability_name)
            commit_definition = _TRUSTED_WRITE_COMMITS.get(capability_name)
            field_submission = None
            effective_arguments = arguments
            try:
                with ExitStack() as worker_stack:
                    worker = None
                    compatible = self._oa_request_compatible(session, worker_factory, state)
                    direct_read = (compatible and context.spec.effect == "read"
                                   and capability_name in OA_REQUEST_ONLY_READS)
                    direct_prepare = (compatible and prepare_definition is not None
                                      and capability_name in OA_REQUEST_FIRST_PREPARATIONS)
                    direct_commit = (compatible and commit_definition is not None
                                     and capability_name in OA_REQUEST_FIRST_COMMITS)

                    def acquire_worker(*, request_only=direct_read or direct_prepare or direct_commit):
                        nonlocal worker
                        if worker is None:
                            factory = self._oa_read_factory(session, worker_factory, state) if request_only else worker_factory
                            worker = worker_stack.enter_context(self._observed_worker(
                                factory, session, adapter, context.trace_id, context.operation_id))
                            with self.runtime_governance.timing(trace_id=context.trace_id,
                                    operation_id=context.operation_id, stage="worker.restore_session"):
                                worker.restore_session_state(state)
                            if direct_commit and capability_name == "oa.meeting_room.application.cancel":
                                worker.readback_identity_probe = partial(
                                    self._confirm_oa_readback_identity, session, adapter, worker)
                            if compatible and context.spec.effect == "read" and capability_name in {
                                "oa.workflow.history.query", "oa.workflow.history.next",
                                "oa.workflow.detail.get", "oa.workflow.opinions.list",
                            }:
                                worker.direct_reads = True
                            scope = getattr(adapter, "capability_scope", None)
                            if callable(scope):
                                worker_stack.enter_context(scope(worker))
                        return worker

                    if capability_name in {MISSED_PUNCH_APPROVAL_BATCH_PREPARE_CAPABILITY, PENDING_BATCH_PREPARE_CAPABILITY}:
                        arguments, empty_batch_result = (
                            self._resolve_approval_batch_context(
                                context=context,
                                session=session,
                                adapter=adapter,
                                acquire_worker=acquire_worker,
                                arguments=arguments,
                                task_id=task_id,
                            )
                        )
                        if worker is not None:
                            state = worker.capture_session_state()
                            self.session_states.save(session["session_id"], state)
                        if empty_batch_result is not None:
                            return empty_batch_result
                        effective_arguments = arguments
                        if capability_name == PENDING_BATCH_PREPARE_CAPABILITY:
                            prepare_definition = self._pending_batch_definition(
                                task_id=task_id, user_subject=user_subject, arguments=arguments,
                            )
                    if prepare_definition is not None:
                        self._guard_pending_preparation(context=context, session=session, arguments=arguments,
                                                        definition=prepare_definition, adapter=adapter, acquire_worker=acquire_worker)
                    dynamic_field_schema = None
                    preflight_result = None
                    if (
                        prepare_definition is not None
                        and not str(arguments.get("input_submission_id") or "").strip()
                        and (
                            prepare_definition.get("field_schema_function")
                            or prepare_definition.get("preflight_function")
                        )
                    ):
                        if validate_seed := OA_CARD_SEED_VALIDATORS.get(capability_name):
                            validate_seed(arguments)
                        worker = acquire_worker()
                        preflight_function_name = prepare_definition.get(
                            "preflight_function"
                        )
                        if preflight_function_name:
                            preflight_function = resolve_write_function(
                                str(preflight_function_name)
                            )
                            if not callable(preflight_function):
                                raise RuntimeError(
                                    "trusted write preflight function is unavailable"
                                )
                            try:
                                preflight_result = preflight_function(
                                    adapter,
                                    worker,
                                    arguments,
                                    str(prepare_definition["preflight_profile"]),
                                )
                            except prepare_definition["contract_error"] as exc:
                                raise CapabilityRejected(
                                    "WORKFLOW_NOT_SUPPORTED",
                                    str(exc),
                                ) from exc
                        schema_function_name = prepare_definition.get(
                            "field_schema_function"
                        )
                        if schema_function_name:
                            schema_function = resolve_write_function(
                                str(schema_function_name)
                            )
                            if not callable(schema_function):
                                raise RuntimeError(
                                    "trusted field schema function is unavailable"
                                )
                            dynamic_field_schema = schema_function(
                                adapter,
                                worker,
                                arguments,
                                **({"allow_empty": True} if capability_name in {"oa.meeting_room.application.prepare", "oa.meeting.create.prepare"}
                                   and task_id and not self.tasks.get_batch_for_task(parent_task_id=task_id, user_subject=user_subject) else {}),
                            )
                        state = worker.capture_session_state()
                        self.session_states.save(
                            session["session_id"],
                            state,
                        )
                    if (
                        isinstance(preflight_result, dict)
                        and isinstance(preflight_result.get("review"), dict)
                    ):
                        schema = deepcopy(
                            dynamic_field_schema or prepare_definition["field_schema"]
                        )
                        schema["review"] = deepcopy(preflight_result["review"])
                        # A missing input may inherit an observed value. An explicit
                        # empty string is a proposed change and must survive prefill.
                        defaults = preflight_result.get("_field_defaults", {})
                        for field in schema["fields"]:
                            name = field["name"]
                            if name in defaults and name not in arguments:
                                field.setdefault("value", defaults[name])
                                field["require_change"] = True
                        review_fingerprint = str(
                            preflight_result.get("review_fingerprint") or ""
                        ).strip()
                        if review_fingerprint:
                            schema["_agentbridge_review_fingerprint"] = review_fingerprint
                        dynamic_field_schema = schema
                    if (prepare_definition is not None and task_id
                            and prepare_definition.get("field_schema") is not None
                            and not str(arguments.get("input_submission_id") or "").strip()):
                        from agentbridge.core.business_draft_profiles import profile_for_definition
                        from agentbridge.core.business_content_identity import (
                            has_instance_identity, principal_binding, read_content_identity,
                        )
                        content_profile = profile_for_definition(capability_name, prepare_definition)
                        if content_profile is not None:
                            schema = deepcopy(dynamic_field_schema or prepare_definition["field_schema"])
                            schema["_agentbridge_content_principal"] = principal_binding(session)
                            if has_instance_identity(content_profile):
                                try:
                                    marker = read_content_identity(adapter, acquire_worker(), profile=content_profile,
                                        arguments=arguments, preflight_result=preflight_result)
                                except prepare_definition["contract_error"] as exc:
                                    raise CapabilityRejected("WORKFLOW_NOT_SUPPORTED", str(exc)) from exc
                                if marker is not None:
                                    schema["_agentbridge_content_identity"] = marker
                                if preflight_result is None:
                                    self.session_states.save(session["session_id"], worker.capture_session_state())
                            dynamic_field_schema = schema
                    if capability_name == PENDING_BATCH_PREPARE_CAPABILITY:
                        schema = deepcopy(dynamic_field_schema or prepare_definition["field_schema"])
                        schema["title"] += f"（第 {arguments['batch_ordinal']}/{arguments['batch_total']} 条）"
                        schema["notice"] = (
                            f"当前事项：{arguments['target_title']} | {arguments['target_sender']} | {arguments['target_date']}。"
                            "本条仍需独立授权；权威核验成功后自动进入下一条。拒绝或失败会停止整个批次。"
                        )
                        dynamic_field_schema = schema
                    if prepare_definition is not None:
                        if prepare_definition.get("field_schema") is None:
                            effective_arguments = dict(arguments)
                        else:
                            field_submission, effective_arguments = self._controlled_writes().resolve_field_input(
                                context=context,
                                session=session,
                                arguments=arguments,
                                definition=prepare_definition,
                                form_schema=dynamic_field_schema,
                            )
                    if prepare_definition is not None:
                        result = self._controlled_writes().prepare(
                            context=context,
                            session=session,
                            adapter=adapter,
                            worker=acquire_worker(),
                            arguments=effective_arguments,
                            field_submission=field_submission,
                            definition=prepare_definition,
                        )
                    elif commit_definition is not None:
                        prepare_capability, definition = commit_definition
                        result = self._controlled_writes().commit(
                            context=context,
                            session=session,
                            adapter=adapter,
                            worker=acquire_worker(),
                            arguments=arguments,
                            prepare_capability=prepare_capability,
                            definition=definition,
                        )
                    elif capability_name in {"oa.workflow.history.query", "oa.workflow.history.next"}:
                        from agentbridge.core.oa_history_queries import OaHistoryQueryError
                        from agentbridge.core.business_content_identity import principal_binding
                        principal = principal_binding(session)
                        if principal is None:
                            raise CapabilityRejected("OA_HISTORY_SESSION_CHANGED", "OA 会话身份尚未核实，不能读取历史查询。")
                        query_context = dict(user_subject=user_subject, session_id=session["session_id"],
                            principal_ref=principal, adapter=adapter, worker=worker, acquire_worker=acquire_worker)
                        original = self.tasks.get_task(task_id, user_subject=user_subject) if task_id else None
                        if original and original["agent_host"] == "pi":
                            query_context["pi_task_id"] = task_id
                            report_id = (original.get("summary") or {}).get("piReportPlan")
                            if report_id and capability_name == "oa.workflow.history.next":
                                # The read task journals delivery. The cursor remains owned by
                                # the original immutable plan task that issued the saved report.
                                report = self.task_plans.get(report_id, user_subject=user_subject)
                                query_context["pi_task_id"] = report["parent_task_id"]
                        try:
                            if capability_name == "oa.workflow.history.query":
                                accepted = self.task_request_accepted_at(original) if original else self.operations.get(context.operation_id)["created_at"]
                                result = self.oa_history_query_service.query(**query_context,
                                    accepted_at=accepted, **arguments)
                            else:
                                result = self.oa_history_query_service.next(**query_context, **arguments)
                        except (OaHistoryQueryError, ValueError) as exc:
                            raise CapabilityRejected(getattr(exc, "code", "OA_HISTORY_QUERY_INVALID"), str(exc)) from exc
                    else:
                        acquire_worker()
                        try:
                            result = adapter.invoke_capability(capability_name, worker, arguments)
                        except (AdapterLoginRequired, OaPageRequired):
                            if not direct_read or not worker.request_only:
                                raise
                            # Replay only a fixed read, once in the original
                            # profile. Do not carry a rejected response forward.
                            state = worker.request_checkpoint or state
                            worker_stack.close()
                            worker = None
                            result = adapter.invoke_capability(
                                capability_name, acquire_worker(request_only=False), arguments)
                        if capability_name == "oa.template.list":
                            result = self.user_grants.filter_templates(user_subject, result)
                        if capability_name == DOCUMENT_CERTIFICATE_SEARCH_CAPABILITY:
                            result = self._materialize_document_downloads(
                                session=session,
                                result=result,
                            )
                        elif capability_name == SMARTLIGHT_REPORT_EXPORT_CAPABILITY:
                            result = self._materialize_smartlight_report(
                                session=session,
                                arguments=arguments,
                                report=result,
                                task_id=task_id,
                            )
                        elif capability_name == ADDRESSBOOK_EXPORT_CAPABILITY:
                            result = self._materialize_addressbook_report(
                                session=session,
                                arguments=arguments,
                                report=result,
                                task_id=task_id,
                            )
                    if worker is not None:
                        with self.runtime_governance.timing(trace_id=context.trace_id,
                                operation_id=context.operation_id, stage="worker.save_session"):
                            self.session_states.save(session["session_id"], worker.capture_session_state())
                    if document_search:
                        self.sessions.touch_activity(session["session_id"])
                    return result
            except OutcomeUnknown as exc:
                # The governed executor wraps the adapter's post-boundary
                # failure. Isolate the mismatched account on either transport
                # without turning an unknown result into a retryable failure.
                if system_id == "oa" and OaIdentityMismatch.caused(exc):
                    self.sessions.quarantine(session["session_id"], "OA portal identity mismatch.")
                raise
            except AdapterLoginRequired as exc:
                expired_session = self.sessions.mark_expired(
                    session["session_id"],
                    str(exc),
                    source=f"capability:{capability_name}",
                )
                self.session_states.delete(session["session_id"])
                raise login_required_action(user_subject, system_id, expired_session) from exc
            except AdapterSessionCheckUnavailable as exc:
                self.sessions.record_event(
                    session["session_id"],
                    event_type="check_deferred",
                    source=f"capability:{capability_name}",
                    reason=str(exc),
                )
                raise _session_check_unavailable_action(
                    user_subject,
                    session,
                    diagnostics=str(exc),
                ) from exc
            except AdapterBusinessRuleRejected as exc:
                raise CapabilityRejected(
                    exc.error_code,
                    str(exc),
                ) from exc

    def fetch_document_download(self, record: dict) -> dict:
        result = self.fetch_document_downloads([record])[0]
        if isinstance(result, Exception):
            raise result
        return result

    def fetch_document_downloads(
        self,
        records: list[dict],
    ) -> list[dict | Exception]:
        if not records:
            return []
        session = self.sessions.get(records[0]["session_id"])
        for record in records:
            self.document_downloads.require_access(record)
            if any(
                (
                    record["session_id"] != session["session_id"],
                    session["user_subject"] != record["user_subject"],
                    session["system_id"] != record["system_id"],
                    session["state"] != "active",
                )
            ):
                raise ValueError("document download session binding is invalid")
        runtime = self._runtime_for_system(session["system_id"])
        if runtime is None:
            raise ValueError("document download system is not configured")
        adapter, worker_factory = runtime
        with self._session_lock(session["session_id"]):
            state = self.session_states.load(session["session_id"])
            if state is None:
                raise ValueError("document download session state is unavailable")
            try:
                with worker_factory(session, adapter) as worker:
                    worker.restore_session_state(state)
                    fetch_many = getattr(adapter, "fetch_certificate_documents", None)
                    if callable(fetch_many):
                        payloads = fetch_many(
                            worker,
                            [record["document"] for record in records],
                        )
                    else:
                        payloads = []
                        for record in records:
                            try:
                                payloads.append(
                                    adapter.fetch_certificate_document(
                                        worker,
                                        record["document"],
                                    )
                                )
                            except AdapterLoginRequired:
                                raise
                            except Exception as exc:
                                payloads.append(exc)
                    self.session_states.save(
                        session["session_id"],
                        worker.capture_session_state(),
                    )
                    self.sessions.touch_activity(session["session_id"])
                    if len(payloads) != len(records):
                        raise ValueError(
                            "document download batch returned an invalid result count"
                        )
                    for record in records:
                        self.document_downloads.require_access(record)
                    return payloads
            except AdapterLoginRequired:
                self.sessions.mark_expired(
                    session["session_id"],
                    "OA session expired during certificate download.",
                    source="document_download",
                )
                self.session_states.delete(session["session_id"])
                raise

    def _materialize_smartlight_report(
        self,
        *,
        session: dict,
        arguments: dict,
        report: dict,
        task_id: str | None,
    ) -> dict:
        report_type = str(report.get("reportType") or "").strip()
        if report_type != str(arguments.get("report_type") or "").strip():
            raise ValueError("Smartlight report type does not match the request")
        body = render_smartlight_report_csv(report)
        filename = smartlight_report_filename(report)
        download = self.document_downloads.create(
            user_subject=session["user_subject"],
            system_id=session["system_id"],
            session_id=session["session_id"],
            document=smartlight_report_recipe(
                report_type=report_type,
                arguments=arguments,
            ),
            filename=filename,
            document_type=SMARTLIGHT_REPORT_DOCUMENT_TYPE,
            display_size=_display_file_size(len(body)),
            card_base_url=self.trusted_card_base_url,
            ttl_seconds=PREPARED_DOCUMENT_TTL_SECONDS,
        )
        self.document_downloads.claim_for_prepare(
            download["download_id"],
            user_subject=session["user_subject"],
        )
        try:
            ready = self.document_downloads.mark_ready(
                download["download_id"],
                body=body,
                content_type=SMARTLIGHT_REPORT_CONTENT_TYPE,
            )
        except Exception:
            try:
                self.document_downloads.release(download["download_id"])
            except DocumentDownloadStateError:
                pass
            raise

        artifact = None
        artifact_reused = False
        if task_id:
            artifact, artifact_reused = self.tasks.link_artifact(
                task_id=task_id,
                user_subject=session["user_subject"],
                artifact={
                    "artifact_type": SMARTLIGHT_REPORT_ARTIFACT_TYPE,
                    "source_ref": ready["download_id"],
                    "filename": ready["filename"],
                    "content_type": ready["content_type"],
                    "byte_size": ready["prepared_size"],
                    "download_url": f"{ready['card_url']}/file",
                    "expires_at": ready["expires_at"],
                },
            )
            self.tasks.complete_task(
                task_id=task_id,
                user_subject=session["user_subject"],
                reason="smartlight_report_ready",
                causation_ref=ready["download_id"],
            )
        metadata = dict(report.get("metadata") or {})
        return {
            "protocolVersion": "0.1",
            "schemaVersion": "agentbridge.document_delivery.v1",
            "status": "succeeded",
            "report": {
                "reportType": report_type,
                "title": report.get("reportTitle"),
                "rowCount": len(report.get("rows") or []),
                "metadata": metadata,
                "regenerationSemantics": "rerun_current_data_with_original_filters",
            },
            "file": _prepared_document_file(
                ready,
                artifact=artifact,
                artifact_reused=artifact_reused,
            ),
            "hostDelivery": {
                "mode": "direct_attachment",
                "oneFilePerMessage": True,
                "handledByHost": True,
                "state": "prepared",
                "completionMeaning": "file_ready_not_endpoint_acknowledged",
            },
        }

    def _materialize_addressbook_report(
        self,
        *,
        session: dict,
        arguments: dict,
        report: dict,
        task_id: str | None,
    ) -> dict:
        source = str(report.get("reportType") or "").strip()
        if source != str(arguments.get("source") or "").strip():
            raise ValueError("OA address-book report source does not match the request")
        body = render_addressbook_report_csv(report)
        filename = addressbook_report_filename(report)
        download = self.document_downloads.create(
            user_subject=session["user_subject"],
            system_id=session["system_id"],
            session_id=session["session_id"],
            document=addressbook_report_recipe(arguments=arguments),
            filename=filename,
            document_type=ADDRESSBOOK_REPORT_DOCUMENT_TYPE,
            display_size=_display_file_size(len(body)),
            card_base_url=self.trusted_card_base_url,
            ttl_seconds=PREPARED_DOCUMENT_TTL_SECONDS,
        )
        self.document_downloads.claim_for_prepare(
            download["download_id"],
            user_subject=session["user_subject"],
        )
        try:
            ready = self.document_downloads.mark_ready(
                download["download_id"],
                body=body,
                content_type=ADDRESSBOOK_REPORT_CONTENT_TYPE,
            )
        except Exception:
            try:
                self.document_downloads.release(download["download_id"])
            except DocumentDownloadStateError:
                pass
            raise

        artifact = None
        artifact_reused = False
        if task_id:
            artifact, artifact_reused = self.tasks.link_artifact(
                task_id=task_id,
                user_subject=session["user_subject"],
                artifact={
                    "artifact_type": ADDRESSBOOK_REPORT_ARTIFACT_TYPE,
                    "source_ref": ready["download_id"],
                    "filename": ready["filename"],
                    "content_type": ready["content_type"],
                    "byte_size": ready["prepared_size"],
                    "download_url": f"{ready['card_url']}/file",
                    "expires_at": ready["expires_at"],
                },
            )
            self.tasks.complete_task(
                task_id=task_id,
                user_subject=session["user_subject"],
                reason="oa_addressbook_report_ready",
                causation_ref=ready["download_id"],
            )
        metadata = dict(report.get("metadata") or {})
        return {
            "protocolVersion": "0.1",
            "schemaVersion": "agentbridge.document_delivery.v1",
            "status": "succeeded",
            "report": {
                "reportType": source,
                "title": report.get("reportTitle"),
                "rowCount": len(report.get("rows") or []),
                "metadata": metadata,
                "regenerationSemantics": "rerun_current_data_with_original_filters",
            },
            "file": _prepared_document_file(
                ready,
                artifact=artifact,
                artifact_reused=artifact_reused,
            ),
            "hostDelivery": {
                "mode": "direct_attachment",
                "oneFilePerMessage": True,
                "handledByHost": True,
                "state": "prepared",
                "completionMeaning": "file_ready_not_endpoint_acknowledged",
            },
        }

    def prepare_document_download(
        self,
        *,
        user_subject: str,
        download_id: str,
        task_id: str | None = None,
    ) -> dict:
        try:
            existing = self.document_downloads.get(
                download_id,
                include_document=True,
            )
            if existing["user_subject"] != user_subject:
                raise DocumentDownloadAccessDenied(
                    "document download belongs to another user"
                )
            self.document_downloads.require_access(existing)
            if existing["state"] == "ready":
                ready = existing
            else:
                record = self.document_downloads.claim_for_prepare(
                    download_id,
                    user_subject=user_subject,
                )
                try:
                    payload = self.fetch_document_download(record)
                    ready = self.document_downloads.mark_ready(
                        download_id,
                        body=payload.get("body"),
                        content_type=str(payload.get("content_type") or ""),
                    )
                except Exception:
                    try:
                        self.document_downloads.release(download_id)
                    except DocumentDownloadStateError:
                        pass
                    raise
        except Exception as exc:
            error = _document_batch_error(download_id, exc)
            return _document_delivery_failure(
                error["code"],
                retryable=error["retryable"],
            )
        artifact = None
        artifact_reused = False
        if task_id:
            try:
                artifact, artifact_reused = self.tasks.link_artifact(
                    task_id=task_id,
                    user_subject=user_subject,
                    artifact={
                        "artifact_type": "certificate_scan",
                        "source_ref": ready["download_id"],
                        "filename": ready["filename"],
                        "content_type": ready["content_type"],
                        "byte_size": ready["prepared_size"],
                        "download_url": f"{ready['card_url']}/file",
                        "expires_at": ready["expires_at"],
                    },
                )
                self.tasks.complete_task(
                    task_id=task_id,
                    user_subject=user_subject,
                    reason="artifact_ready",
                    causation_ref=ready["download_id"],
                )
            except (KeyError, RuntimeError, ValueError):
                return _document_delivery_failure(
                    "TASK_ARTIFACT_LINK_FAILED",
                    retryable=True,
                )
        return {
            "protocolVersion": "0.1",
            "schemaVersion": "agentbridge.document_delivery.v1",
            "status": "succeeded",
            "file": _prepared_document_file(
                ready,
                artifact=artifact,
                artifact_reused=artifact_reused,
            ),
            "hostDelivery": {
                "mode": "direct_attachment",
                "oneFilePerMessage": True,
                "handledByHost": True,
                "state": "prepared",
                "completionMeaning": "file_ready_not_endpoint_acknowledged",
            },
        }

    def prepare_document_downloads(
        self,
        *,
        user_subject: str,
        download_ids: list[str],
        task_id: str | None = None,
    ) -> dict:
        normalized_ids = _validated_document_download_ids(download_ids)
        ready_by_id: dict[str, dict] = {}
        claimed: list[dict] = []
        errors: list[dict] = []
        for download_id in normalized_ids:
            try:
                existing = self.document_downloads.get(
                    download_id,
                    include_document=True,
                )
                if existing["user_subject"] != user_subject:
                    raise DocumentDownloadAccessDenied(
                        "document download belongs to another user"
                    )
                self.document_downloads.require_access(existing)
                if existing["state"] == "ready":
                    ready_by_id[download_id] = existing
                else:
                    claimed.append(
                        self.document_downloads.claim_for_prepare(
                            download_id,
                            user_subject=user_subject,
                        )
                    )
            except Exception as exc:
                errors.append(_document_batch_error(download_id, exc))

        groups: dict[tuple[str, str], list[dict]] = {}
        for record in claimed:
            groups.setdefault(
                (record["system_id"], record["session_id"]),
                [],
            ).append(record)
        for records in groups.values():
            try:
                payloads = self.fetch_document_downloads(records)
            except Exception as exc:
                payloads = [exc] * len(records)
            for record, payload in zip(records, payloads, strict=True):
                if isinstance(payload, Exception):
                    try:
                        self.document_downloads.release(record["download_id"])
                    except DocumentDownloadStateError:
                        pass
                    errors.append(
                        _document_batch_error(record["download_id"], payload)
                    )
                    continue
                try:
                    ready_by_id[record["download_id"]] = (
                        self.document_downloads.mark_ready(
                            record["download_id"],
                            body=payload.get("body"),
                            content_type=str(payload.get("content_type") or ""),
                        )
                    )
                except Exception as exc:
                    try:
                        self.document_downloads.release(record["download_id"])
                    except DocumentDownloadStateError:
                        pass
                    errors.append(
                        _document_batch_error(record["download_id"], exc)
                    )

        files = []
        for download_id in normalized_ids:
            ready = ready_by_id.get(download_id)
            if ready is None:
                continue
            artifact = None
            artifact_reused = False
            if task_id:
                try:
                    artifact, artifact_reused = self.tasks.link_artifact(
                        task_id=task_id,
                        user_subject=user_subject,
                        artifact={
                            "artifact_type": "certificate_scan",
                            "source_ref": ready["download_id"],
                            "filename": ready["filename"],
                            "content_type": ready["content_type"],
                            "byte_size": ready["prepared_size"],
                            "download_url": f"{ready['card_url']}/file",
                            "expires_at": ready["expires_at"],
                        },
                    )
                except (KeyError, RuntimeError, ValueError) as exc:
                    errors.append(
                        _document_batch_error(
                            download_id,
                            exc,
                            code="TASK_ARTIFACT_LINK_FAILED",
                        )
                    )
                    continue
            files.append(
                _prepared_document_file(
                    ready,
                    artifact=artifact,
                    artifact_reused=artifact_reused,
                )
            )
        if task_id and files:
            try:
                self.tasks.complete_task(
                    task_id=task_id,
                    user_subject=user_subject,
                    reason=(
                        "artifact_batch_ready"
                        if not errors
                        else "artifact_batch_partially_ready"
                    ),
                    causation_ref=files[-1]["downloadId"],
                )
            except (KeyError, RuntimeError, ValueError) as exc:
                return _document_delivery_batch_failure(
                    normalized_ids,
                    _document_batch_error(
                        files[-1]["downloadId"],
                        exc,
                        code="TASK_ARTIFACT_LINK_FAILED",
                    ),
                )
        status = (
            "succeeded"
            if len(files) == len(normalized_ids)
            else "partial"
            if files
            else "failed"
        )
        return {
            "protocolVersion": "0.1",
            "schemaVersion": "agentbridge.document_delivery_batch.v1",
            "status": status,
            "requestedCount": len(normalized_ids),
            "preparedCount": len(files),
            "failedCount": len(errors),
            "files": files,
            "errors": errors,
            "hostDelivery": {
                "mode": "direct_attachment_batch",
                "oneFilePerMessage": True,
                "handledByHost": True,
                "state": "prepared",
                "completionMeaning": "files_ready_not_endpoint_acknowledged",
            },
        }

    def reissue_document_download(
        self,
        *,
        user_subject: str,
        task_id: str,
        artifact_id: str,
    ) -> dict:
        try:
            artifact = self.tasks.get_artifact(
                task_id=task_id,
                artifact_id=artifact_id,
                user_subject=user_subject,
                include_source_ref=True,
            )
            artifact_type = artifact["artifact_type"]
            if artifact_type not in {
                "certificate_scan",
                ADDRESSBOOK_REPORT_ARTIFACT_TYPE,
                SMARTLIGHT_REPORT_ARTIFACT_TYPE,
            }:
                return _document_delivery_failure(
                    "ARTIFACT_REISSUE_UNSUPPORTED",
                    retryable=False,
                )
            source = self.document_downloads.get(
                artifact["source_ref"],
                include_document=True,
            )
            if source["user_subject"] != user_subject:
                raise DocumentDownloadAccessDenied(
                    "document download belongs to another user"
                )
            self.document_downloads.require_access(source)
            if artifact["state"] == "ready":
                return _reissued_document_delivery(artifact, reused=True)
            session = self.sessions.find(
                user_subject=user_subject,
                system_id=source["system_id"],
            )
            if session is None or session["state"] != "active":
                return _document_delivery_failure(
                    "LOGIN_REQUIRED",
                    retryable=True,
                )
            if artifact_type == "certificate_scan":
                replacement = self.document_downloads.create(
                    user_subject=user_subject,
                    system_id=source["system_id"],
                    session_id=session["session_id"],
                    document=source["document"],
                    filename=source["filename"],
                    document_type=source["document_type"],
                    display_size=source["display_size"],
                    card_base_url=self.trusted_card_base_url,
                    ttl_seconds=600,
                )
            elif artifact_type == SMARTLIGHT_REPORT_ARTIFACT_TYPE and (
                source["document_type"] != SMARTLIGHT_REPORT_DOCUMENT_TYPE
                or not is_smartlight_report_recipe(source["document"])
            ):
                return _document_delivery_failure(
                    "ARTIFACT_REISSUE_INVALID",
                    retryable=False,
                )
            elif artifact_type == ADDRESSBOOK_REPORT_ARTIFACT_TYPE and (
                source["document_type"] != ADDRESSBOOK_REPORT_DOCUMENT_TYPE
                or not is_addressbook_report_recipe(source["document"])
            ):
                return _document_delivery_failure(
                    "ARTIFACT_REISSUE_INVALID",
                    retryable=False,
                )
        except (TaskNotFound, DocumentDownloadNotFound):
            return _document_delivery_failure("DOWNLOAD_NOT_FOUND", retryable=False)
        except DocumentDownloadAccessDenied:
            return _document_delivery_failure("DOWNLOAD_ACCESS_DENIED", retryable=False)
        except DocumentDownloadIntegrityError:
            return _document_delivery_failure("DOWNLOAD_INTEGRITY_FAILED", retryable=False)
        except (TaskIntegrityError, ValueError):
            return _document_delivery_failure(
                "ARTIFACT_REISSUE_INVALID",
                retryable=False,
            )

        if artifact_type == "certificate_scan":
            prepared = self.prepare_document_download(
                user_subject=user_subject,
                download_id=replacement["download_id"],
            )
        elif artifact_type == SMARTLIGHT_REPORT_ARTIFACT_TYPE:
            recipe = source["document"]
            report_arguments = dict(recipe["arguments"])
            report_arguments["report_type"] = recipe["reportType"]
            operation = self.invoke(
                user_subject=user_subject,
                capability_name=SMARTLIGHT_REPORT_EXPORT_CAPABILITY,
                arguments=report_arguments,
            )
            if operation.get("status") != "succeeded":
                error_code = str(
                    (operation.get("error") or {}).get("code")
                    or "REPORT_REGENERATION_FAILED"
                )
                return _document_delivery_failure(
                    "LOGIN_REQUIRED"
                    if error_code == "LOGIN_REQUIRED"
                    else "REPORT_REGENERATION_FAILED",
                    retryable=True,
                )
            prepared = operation.get("result") or {}
        else:
            recipe = source["document"]
            operation = self.invoke(
                user_subject=user_subject,
                capability_name=ADDRESSBOOK_EXPORT_CAPABILITY,
                arguments=dict(recipe["arguments"]),
            )
            if operation.get("status") != "succeeded":
                error_code = str(
                    (operation.get("error") or {}).get("code")
                    or "REPORT_REGENERATION_FAILED"
                )
                return _document_delivery_failure(
                    "LOGIN_REQUIRED"
                    if error_code == "LOGIN_REQUIRED"
                    else "REPORT_REGENERATION_FAILED",
                    retryable=True,
                )
            prepared = operation.get("result") or {}
        if prepared.get("status") != "succeeded":
            return prepared
        file = prepared["file"]
        try:
            refreshed = self.tasks.refresh_artifact(
                task_id=task_id,
                artifact_id=artifact_id,
                user_subject=user_subject,
                expected_source_ref=artifact["source_ref"],
                artifact={
                    "source_ref": file["downloadId"],
                    "filename": file["filename"],
                    "content_type": file["contentType"],
                    "byte_size": file["size"],
                    "download_url": file["mediaUrl"],
                    "expires_at": file["expiresAt"],
                },
            )
        except TaskIntegrityError:
            current = self.tasks.get_artifact(
                task_id=task_id,
                artifact_id=artifact_id,
                user_subject=user_subject,
                include_source_ref=True,
            )
            if current["state"] == "ready":
                return _reissued_document_delivery(current, reused=True)
            return _document_delivery_failure(
                "ARTIFACT_REISSUE_CONFLICT",
                retryable=True,
            )
        except (TaskNotFound, ValueError):
            return _document_delivery_failure(
                "TASK_ARTIFACT_REFRESH_FAILED",
                retryable=True,
            )
        return _reissued_document_delivery(refreshed, reused=False)

    def _materialize_document_downloads(self, *, session: dict, result: dict) -> dict:
        public_result = {key: value for key, value in result.items() if key != "items"}
        public_items = []
        for source_item in result.get("items") or []:
            item = dict(source_item)
            reference = item.pop("_download_reference")
            grant = self.document_downloads.create(
                user_subject=session["user_subject"],
                system_id=session["system_id"],
                session_id=session["session_id"],
                document=reference,
                filename=item["filename"],
                document_type=item["document_type"],
                display_size=item.get("display_size") or "",
                card_base_url=self.trusted_card_base_url,
                ttl_seconds=600,
            )
            item["download_id"] = grant["download_id"]
            item["download_url"] = grant["card_url"]
            item["download_expires_at"] = grant["expires_at"]
            public_items.append(item)
        public_result["items"] = public_items
        return public_result

    def _pending_batch_definition(self, *, task_id: str, user_subject: str, arguments: dict) -> dict:
        batch = self.tasks.get_batch_for_task(parent_task_id=task_id, user_subject=user_subject, include_resource_refs=True)
        if (batch is None or batch["capability_name"] != PENDING_BATCH_PREPARE_CAPABILITY
                or batch["batch_id"] != arguments.get("batch_id")
                or batch["state"] not in {"running", "waiting_user"}):
            raise CapabilityRejected("BATCH_NOT_ACTIVE", "批次已停止或上下文不匹配，不能执行旧卡片。")
        current = batch["items"][int(batch["current_ordinal"]) - 1]
        if current["resource_ref"] != arguments.get("affair_id"):
            raise CapabilityRejected("BATCH_TARGET_MISMATCH", "卡片事项不是当前批次条目。")
        display = current["display_summary"]
        for kind in ("prepare", "commit"):
            spec = self.registry.get(display[f"{kind}_capability"])
            self.user_grants.require_capability(user_subject, spec.name)
            if spec.version != display[f"{kind}_version"]:
                raise CapabilityRejected("BATCH_VERSION_CHANGED", "事项能力版本已变化，批次已停止，请重新核对。")
            try:
                self.governance_policies.assert_write_allowed(
                    system_id=batch["system_id"], user_subject=user_subject,
                    capability_name=spec.name, capability_version=spec.version,
                )
            except GovernancePolicyDenied as exc:
                raise CapabilityRejected("WRITE_PAUSED", "批次中当前事项的写能力已暂停。") from exc
        return {
            **_TRUSTED_WRITE_DEFINITIONS[display["prepare_capability"]],
            "context_fields": ("batch_id", "affair_id"),
        }

    def _resolve_approval_batch_context(
        self,
        *,
        context: CapabilityContext,
        session: dict,
        adapter: object,
        acquire_worker: Callable,
        arguments: dict,
        task_id: str | None,
    ) -> tuple[dict, dict | None]:
        if not task_id:
            raise CapabilityRejected(
                "HOST_TASK_REQUIRED",
                "Batch approval requires a durable AgentBridge host task.",
            )
        supplied_batch_id = str(arguments.get("batch_id") or "").strip()
        generic = context.spec.name == PENDING_BATCH_PREPARE_CAPABILITY
        existing = self.tasks.get_batch_for_task(
            parent_task_id=task_id, user_subject=session["user_subject"], include_resource_refs=True,
        )
        if generic and existing is not None and not supplied_batch_id:
            if existing["selection_summary"].get("request") != arguments:
                raise CapabilityRejected("BATCH_CONTEXT_MISMATCH", "当前任务已有不同的冻结清单，不能在续办时更换范围。")
            supplied_batch_id = existing["batch_id"]
        if supplied_batch_id:
            batch = self.tasks.get_batch_for_task(
                parent_task_id=task_id,
                user_subject=session["user_subject"],
                include_resource_refs=True,
            )
            if batch is None or batch["batch_id"] != supplied_batch_id or batch["capability_name"] != context.spec.name:
                raise CapabilityRejected(
                    "BATCH_CONTEXT_MISMATCH",
                    "The batch context does not match the current AgentBridge task.",
                )
            if batch["state"] not in {"running", "waiting_user", "paused"}:
                raise CapabilityRejected(
                    "BATCH_NOT_ACTIVE",
                    "The approval batch is already terminal.",
                )
            current = next(
                (
                    item
                    for item in batch["items"]
                    if int(item["ordinal"]) == int(batch["current_ordinal"])
                ),
                None,
            )
            if current is None:
                raise CapabilityRejected(
                    "BATCH_ITEM_MISSING",
                    "The current approval batch item is unavailable.",
                )
            if generic:
                for kind in ("prepare", "commit"):
                    self.user_grants.require_capability(
                        session["user_subject"], current["display_summary"][f"{kind}_capability"]
                    )
            supplied_affair_id = str(arguments.get("affair_id") or "").strip()
            if supplied_affair_id and supplied_affair_id != current["resource_ref"]:
                raise CapabilityRejected(
                    "BATCH_TARGET_MISMATCH",
                    "The requested affair does not match the frozen batch target.",
                )
            return {
                **arguments,
                "batch_id": batch["batch_id"],
                "affair_id": current["resource_ref"],
                **_batch_item_card_context(batch, current),
            }, None

        if str(arguments.get("input_submission_id") or "").strip():
            raise CapabilityRejected(
                "BATCH_CONTEXT_MISSING",
                "The trusted field submission is missing its batch context.",
            )
        if generic:
            pending = adapter.list_workflows(acquire_worker(), collection="pending", arguments={"limit": 100})
            try:
                selected = select_pending_batch_items(pending, arguments, self.registry)
            except PendingBatchSelectionError as exc:
                raise CapabilityRejected(exc.code, str(exc)) from exc
            if not selected:
                return {}, {"status": "empty", "frozen_count": 0, "message": "当前待办没有符合指定范围的事项，未执行任何审批。"}
            for item in selected:
                for kind in ("prepare", "commit"):
                    self.user_grants.require_capability(
                        session["user_subject"], item["display_summary"][f"{kind}_capability"]
                    )
            try:
                batch, _reused = self.tasks.create_batch(
                    parent_task_id=task_id, user_subject=session["user_subject"], system_id=session["system_id"],
                    capability_name=PENDING_BATCH_PREPARE_CAPABILITY,
                    selection_summary={"request": arguments, "collection": "pending"},
                    failure_policy="stop_on_failure", items=selected,
                )
            except TaskIntegrityError as exc:
                raise CapabilityRejected("BATCH_ALREADY_ACTIVE", str(exc)) from exc
            current = batch["items"][int(batch["current_ordinal"]) - 1]
            return {"batch_id": batch["batch_id"], "affair_id": current["resource_ref"], **_batch_item_card_context(batch, current)}, None
        limit = arguments.get("limit", 10)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10:
            raise ValueError("limit must be between 1 and 10")
        failure_policy = str(
            arguments.get("failure_policy") or "stop_on_failure"
        ).strip()
        if failure_policy != "stop_on_failure":
            raise ValueError("failure_policy must be stop_on_failure")
        pending = adapter.list_workflows(
            acquire_worker(),
            collection="pending",
            arguments={"limit": 100},
        )
        selected = select_missed_punch_approval_batch_items(
            list(pending.get("items") or []),
            limit=limit,
        )
        if not selected:
            return {}, {
                "schema_version": "agentbridge.oa_missed_punch_approval_batch.v1",
                "business_intent": "approve_all_pending_missed_punch_requests",
                "status": "empty",
                "frozen_count": 0,
                "message": "当前没有可处理的补签申请待办。",
            }
        try:
            batch, _reused = self.tasks.create_batch(
                parent_task_id=task_id,
                user_subject=session["user_subject"],
                system_id=session["system_id"],
                capability_name=MISSED_PUNCH_APPROVAL_BATCH_PREPARE_CAPABILITY,
                selection_summary={
                    "workflowType": "missed_punch",
                    "collection": "pending",
                    "limit": limit,
                },
                failure_policy=failure_policy,
                items=selected,
            )
        except TaskIntegrityError as exc:
            raise CapabilityRejected("BATCH_ALREADY_ACTIVE", str(exc)) from exc
        current = batch["items"][int(batch["current_ordinal"]) - 1]
        return {
            "batch_id": batch["batch_id"],
            "affair_id": current["resource_ref"],
            **_batch_item_card_context(batch, current),
        }, None

    @contextmanager
    def _task_call_lock(self, task_id: str) -> Iterator[None]:
        digest = hashlib.sha256(task_id.encode("utf-8")).digest()
        lock = self._task_call_locks[
            int.from_bytes(digest[:4], "big") % len(self._task_call_locks)
        ]
        with lock:
            yield

    @contextmanager
    def _session_lock(
        self,
        session_id: str,
        *,
        wait_seconds: float | None = None,
        trace_id: str | None = None,
        operation_id: str | None = None,
        purpose: str = "session",
    ) -> Iterator[None]:
        lock = self._session_mutex(session_id)
        started_at = datetime.now(timezone.utc).isoformat()
        started = perf_counter()
        acquired = (
            lock.acquire()
            if wait_seconds is None
            else lock.acquire(timeout=max(0.0, wait_seconds))
        )
        acquired_at = datetime.now(timezone.utc).isoformat()
        wait_ms = round((perf_counter() - started) * 1000)
        if not acquired:
            if trace_id:
                self.runtime_governance.record_timing(trace_id=trace_id, stage="session.lock_wait",
                    operation_id=operation_id, started_at=started_at, finished_at=acquired_at,
                    duration_ms=wait_ms, status="failed", error_code="SESSION_BUSY",
                    metadata={"purpose": purpose, "acquired": False})
            raise CapabilityRejected(
                "SESSION_BUSY",
                "Another OA operation is using this user session. Retry once after it "
                "finishes; batch certificate titles through the names argument instead "
                "of launching parallel searches.",
            )
        try:
            yield
        finally:
            lock.release()
            if trace_id:
                self.runtime_governance.record_timing(trace_id=trace_id, stage="session.lock_wait",
                    operation_id=operation_id, started_at=started_at, finished_at=acquired_at,
                    duration_ms=wait_ms, metadata={"purpose": purpose, "acquired": True})

    def _session_mutex(self, session_id: str):
        """Share the exact execution lock with the read-only draft scheduler."""
        with self._locks_guard:
            return self._session_locks.setdefault(session_id, threading.Lock())

    def _record_user_activity(self, *, user_subject: str, system_id: str, trace_id: str | None = None) -> None:
        session = self.sessions.find(user_subject=user_subject, system_id=system_id)
        if session is None or session["state"] != "active":
            return
        with self._session_lock(session["session_id"], trace_id=trace_id, purpose="activity"):
            current = self.sessions.get(session["session_id"])
            if current["state"] == "active":
                self.sessions.touch_activity(current["session_id"])

    def _session_response(self, session: dict) -> dict:
        return session_response(
            session,
            activity_lease_seconds=self.session_keepalive_lease_seconds,
            latest_event=self.sessions.latest_event(session["session_id"]) if session["system_id"] == "oa" else None,
        )

    @staticmethod
    def _oa_request_compatible(session, factory, state):
        return (session.get("system_id") == "oa"
                and factory is CentralCapabilityService._default_worker_factory
                and CentralBrowserWorker.supports_request_state(state))

    def _confirm_oa_readback_identity(self, session, adapter, worker):
        """Re-establish the account after a lost response, without re-entering commit."""
        from agentbridge.adapters.seeyon_portal_http import read_portal

        current = self.sessions.get(session["session_id"])
        if current["state"] != "active" or any(
            current.get(key) != session.get(key)
            for key in ("user_subject", "expected_principal_ref", "downstream_principal_ref", "last_verified_at")
        ):
            raise AdapterSessionCheckUnavailable("The OA session changed during readback.")
        read_portal(worker, base_url=adapter.base_url)

    def _oa_read_factory(self, session, factory, state):
        if not self._oa_request_compatible(session, factory, state):
            return factory

        @contextmanager
        def request_worker(current, adapter):
            with factory(current, adapter, request_only=True) as worker:
                try:
                    yield worker
                except OaIdentityMismatch:
                    self.sessions.quarantine(current["session_id"], "OA portal identity mismatch.")
                    raise
                except AdapterLoginRequired:
                    if not worker.request_only:
                        raise
                    # Never replay a mixed read, preparation or commit here.
                    # Confirm expiry with just the original profile's probe.
                    worker.ensure_browser(state=worker.request_checkpoint or state)
                    adapter.probe_session(worker)
                    raise AdapterSessionCheckUnavailable(
                        "OA could not confirm the login state of this read."
                    ) from None

        return request_worker

    @staticmethod
    def _default_worker_factory(session: dict, adapter: SeeyonCentralAdapter, *, request_only=False):
        worker = CentralBrowserWorker(
            profile_path=session["profile_path"],
            allowed_origins={adapter.origin},
            headless=True,
            request_only=request_only,
        )
        worker.expected_principal_ref = session.get("expected_principal_ref")
        return worker

    @staticmethod
    def _default_browser_worker_factory(session: dict, adapter: object):
        return CentralBrowserWorker(
            profile_path=session["profile_path"],
            allowed_origins=set(
                getattr(adapter, "allowed_origins", None) or {adapter.origin}
            ),
            headless=True,
        )

    @staticmethod
    def _default_http_worker_factory(_session: dict, adapter: object):
        return CentralHttpWorker(allowed_origins={adapter.origin})


def login_required_action(
    user_subject: str,
    system_id: str,
    session: dict | None,
) -> RequiresUserAction:
    return RequiresUserAction(
        "LOGIN_REQUIRED",
        f"The central {system_id} session is not active.",
        next_action={
            "type": "session_login",
            "system": system_id,
            "userSubject": user_subject,
            "sessionState": session["state"] if session else "not_found",
        },
    )


def _interaction_not_ready_response(
    interaction: dict,
    *,
    code: str | None = None,
    message: str | None = None,
) -> dict:
    state = interaction["state"]
    pending = state in {"pending", "processing"}
    effective_code = code or {
        "pending": "INTERACTION_PENDING",
        "processing": "INTERACTION_PROCESSING",
        "declined": "INTERACTION_DECLINED",
        "expired": "INTERACTION_EXPIRED",
        "superseded": "INTERACTION_SUPERSEDED",
        "failed": "INTERACTION_FAILED",
    }.get(state, "INTERACTION_UNAVAILABLE")
    effective_message = message or (
        "The trusted user interaction has not completed yet."
        if pending
        else f"The trusted user interaction is unavailable: {state}."
    )
    return {
        "protocolVersion": "0.1",
        "status": "requires_user_action" if pending else "failed",
        "error": {
            "code": effective_code,
            "message": effective_message,
        },
        "interaction": interaction,
        "nextAction": {
            "type": "wait_for_interaction" if pending else "start_again",
            "interactionId": interaction["interactionId"],
        },
    }


def _session_runtime_mismatch_action(
    user_subject: str,
    session: dict,
) -> RequiresUserAction:
    return RequiresUserAction(
        "SESSION_RUNTIME_MISMATCH",
        (
            "The encrypted OA session is bound to a different OS security "
            "context. Retry through the central runtime that created the session; "
            "do not request a new login card."
        ),
        next_action=_session_runtime_next_action(
            user_subject,
            session,
            action_type="retry_via_bound_central_runtime",
        ),
    )


def _session_state_unavailable_action(
    user_subject: str,
    session: dict,
) -> RequiresUserAction:
    return RequiresUserAction(
        "SESSION_STATE_UNAVAILABLE",
        (
            "The encrypted OA session state cannot be read safely. Retry through "
            "the bound central runtime or ask an administrator to repair the "
            "session store before reauthentication."
        ),
        next_action=_session_runtime_next_action(
            user_subject,
            session,
            action_type="repair_session_runtime",
        ),
    )


def _session_runtime_mismatch_response(user_subject: str, session: dict) -> dict:
    return _session_action_response(
        _session_runtime_mismatch_action(user_subject, session),
        session,
    )


def _session_state_unavailable_response(user_subject: str, session: dict) -> dict:
    return _session_action_response(
        _session_state_unavailable_action(user_subject, session),
        session,
    )


def _session_check_unavailable_action(
    user_subject: str,
    session: dict,
    *,
    diagnostics: str | None = None,
) -> RequiresUserAction:
    detail = f" Diagnostic: {diagnostics}" if diagnostics else ""
    system_label = {
        "oa": "OA",
        "taihua": "Taihua",
        "smartlight": "Smartlight",
        "yuque": "Yuque",
    }.get(str(session.get("system_id") or ""), "Downstream system")
    return RequiresUserAction(
        "SESSION_CHECK_UNAVAILABLE",
        (
            f"{system_label} session validity could not be checked. Retry later through the "
            f"same central runtime; credentials are not required yet.{detail}"
        ),
        next_action=_session_runtime_next_action(
            user_subject,
            session,
            action_type="retry_session_check",
        ),
    )


def _session_check_unavailable_response(
    user_subject: str,
    session: dict,
    *,
    diagnostics: str | None = None,
) -> dict:
    action = _session_check_unavailable_action(
        user_subject,
        session,
        diagnostics=diagnostics,
    )
    return {
        "protocolVersion": "0.1",
        "status": "failed",
        "sessionId": session["session_id"],
        "error": {
            "code": action.code,
            "message": action.message,
            "retryable": True,
        },
        "nextAction": action.next_action,
        "reused": False,
    }


def _session_action_response(action: RequiresUserAction, session: dict) -> dict:
    return {
        "protocolVersion": "0.1",
        "status": "requires_user_action",
        "sessionId": session["session_id"],
        "error": {
            "code": action.code,
            "message": action.message,
        },
        "nextAction": action.next_action,
        "reused": False,
    }


def _session_runtime_next_action(
    user_subject: str,
    session: dict,
    *,
    action_type: str,
) -> dict:
    return {
        "type": action_type,
        "system": session["system_id"],
        "userSubject": user_subject,
        "sessionId": session["session_id"],
        "sessionState": session["state"],
        "sessionPreserved": True,
    }


def _oa_deferred(session, event):
    if (session.get("system_id") != "oa" or session.get("state") != "active"
            or not event or event.get("event_type") != "check_deferred"):
        return False
    checked = _parse_utc(event.get("created_at"))
    return bool(checked and all(
        not stamp or stamp < checked
        for stamp in (_parse_utc(session.get("last_verified_at")), _parse_utc(session.get("last_keepalive_at")))
    ))


def session_response(
    session: dict,
    *,
    latest_event: dict | None = None,
    activity_lease_seconds: float | None = None,
) -> dict:
    last_user_activity = session.get("last_user_activity_at")
    eligible_until = None
    eligible_at = None
    if activity_lease_seconds is not None and last_user_activity:
        activity_at = _parse_utc(last_user_activity)
        if activity_at is not None:
            eligible_at = activity_at + timedelta(seconds=activity_lease_seconds)
            eligible_until = eligible_at.isoformat()

    if activity_lease_seconds is None:
        keepalive_state = "not_configured"
    elif session["state"] != "active":
        keepalive_state = "inactive"
    elif eligible_at is None:
        keepalive_state = "activity_unknown"
    elif datetime.now(timezone.utc) <= eligible_at:
        keepalive_state = "eligible"
    else:
        keepalive_state = "outside_lease"
    if _oa_deferred(session, latest_event):
        keepalive_state = "check_deferred"
        session_state_basis = "check_deferred"
        keepalive_explanation = "最近一次 OA 登录核验未通过，请在会话中发送「登录 OA」重新核验。"
    elif keepalive_state == "eligible":
        session_state_basis = "maintained"
        keepalive_explanation = (
            "Recent user activity is within the controlled keepalive lease."
        )
    elif keepalive_state == "outside_lease":
        session_state_basis = "last_confirmed"
        keepalive_explanation = (
            "Background keepalive is paused because the recent-activity lease ended. "
            "Active is the last confirmed state, not a current live guarantee."
        )
    elif keepalive_state == "activity_unknown":
        session_state_basis = "last_confirmed"
        keepalive_explanation = (
            "Background keepalive eligibility cannot be calculated because recent "
            "user activity is unknown."
        )
    elif keepalive_state == "inactive":
        session_state_basis = "registry"
        keepalive_explanation = "The downstream session is not active."
    else:
        session_state_basis = "registry"
        keepalive_explanation = "Controlled keepalive is not configured."
    return {
        "protocolVersion": "0.1",
        "status": session["state"],
        "sessionId": session["session_id"],
        "systemId": session["system_id"],
        "userSubject": session["user_subject"],
        "expectedPrincipalRef": session.get("expected_principal_ref"),
        "downstreamPrincipalRef": session.get("downstream_principal_ref"),
        "lastVerifiedAt": session.get("last_verified_at"),
        "lastActivityAt": last_user_activity,
        "lastUserActivityAt": last_user_activity,
        "lastKeepaliveAt": session.get("last_keepalive_at"),
        "keepaliveEligibleUntil": eligible_until,
        "keepaliveState": keepalive_state,
        "keepaliveActive": keepalive_state == "eligible",
        "keepaliveExplanation": keepalive_explanation,
        "sessionStateBasis": session_state_basis,
        "expiredAt": session.get("expired_at"),
        "lastError": session.get("last_error"),
    }


def _document_delivery_failure(error_code: str, *, retryable: bool) -> dict:
    return {
        "protocolVersion": "0.1",
        "schemaVersion": "agentbridge.document_delivery.v1",
        "status": "failed",
        "error": {
            "code": error_code,
            "message": "AgentBridge could not prepare the file attachment.",
            "retryable": retryable,
        },
    }


def _document_delivery_batch_failure(
    download_ids: list[str],
    error: dict,
) -> dict:
    return {
        "protocolVersion": "0.1",
        "schemaVersion": "agentbridge.document_delivery_batch.v1",
        "status": "failed",
        "requestedCount": len(download_ids),
        "preparedCount": 0,
        "failedCount": 1,
        "files": [],
        "errors": [error],
        "hostDelivery": {
            "mode": "direct_attachment_batch",
            "oneFilePerMessage": True,
            "handledByHost": True,
        },
    }


def _prepared_document_file(
    ready: dict,
    *,
    artifact: dict | None,
    artifact_reused: bool,
) -> dict:
    return {
        "downloadId": ready["download_id"],
        "filename": ready["filename"],
        "contentType": ready["content_type"],
        "size": ready["prepared_size"],
        "mediaUrl": f"{ready['card_url']}/file",
        "expiresAt": ready["expires_at"],
        "artifactId": artifact["artifact_id"] if artifact is not None else None,
        "artifactReused": artifact_reused,
    }


def _display_file_size(byte_size: int) -> str:
    if byte_size < 1024:
        return f"{byte_size} B"
    if byte_size < 1024 * 1024:
        return f"{byte_size / 1024:.1f} KB"
    return f"{byte_size / (1024 * 1024):.1f} MB"


def _validated_document_download_ids(values: list[str]) -> list[str]:
    if not isinstance(values, list) or not 1 <= len(values) <= 20:
        raise ValueError("download_ids must contain between 1 and 20 items")
    result = []
    seen = set()
    for value in values:
        download_id = str(value or "").strip()
        if not 32 <= len(download_id) <= 128 or any(
            character
            not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
            for character in download_id
        ):
            raise ValueError("document download ID is invalid")
        if download_id not in seen:
            seen.add(download_id)
            result.append(download_id)
    return result


def _document_batch_error(
    download_id: str,
    exc: Exception,
    *,
    code: str | None = None,
) -> dict:
    if code is not None:
        error_code = code
        retryable = True
    elif isinstance(exc, DocumentDownloadNotFound):
        error_code = "DOWNLOAD_NOT_FOUND"
        retryable = False
    elif isinstance(exc, DocumentDownloadAccessDenied):
        error_code = "DOWNLOAD_ACCESS_DENIED"
        retryable = False
    elif isinstance(exc, DocumentDownloadIntegrityError):
        error_code = "DOWNLOAD_INTEGRITY_FAILED"
        retryable = False
    elif isinstance(exc, DocumentDownloadStateError):
        error_code = "DOWNLOAD_NOT_READY"
        retryable = True
    elif isinstance(exc, AdapterLoginRequired):
        error_code = "LOGIN_REQUIRED"
        retryable = True
    else:
        error_code = _document_download_error_code(exc)
        retryable = True
    return {
        "downloadId": download_id,
        "code": error_code,
        "message": "AgentBridge could not prepare this file attachment.",
        "retryable": retryable,
    }


def _reissued_document_delivery(artifact: dict, *, reused: bool) -> dict:
    return {
        "protocolVersion": "0.1",
        "schemaVersion": "agentbridge.document_delivery.v1",
        "status": "succeeded",
        "file": {
            "downloadId": artifact.get("source_ref"),
            "filename": artifact["filename"],
            "contentType": artifact["content_type"],
            "size": artifact["byte_size"],
            "mediaUrl": artifact["download_url"],
            "expiresAt": artifact["expires_at"],
            "artifactId": artifact["artifact_id"],
            "artifactReused": reused,
        },
        "hostDelivery": {
            "mode": "direct_attachment",
            "oneFilePerMessage": True,
            "handledByHost": True,
        },
    }


def _document_download_error_code(exc: Exception) -> str:
    name = exc.__class__.__name__
    normalized = "".join(
        character if character.isalnum() else "_"
        for character in name.upper()
    ).strip("_")
    return normalized[:80] or "DOCUMENT_PREPARATION_FAILED"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return _as_utc(datetime.fromisoformat(value))
    except ValueError:
        return None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def operation_response(operation: dict) -> dict:
    next_action = operation.get("next_action")
    interaction = (
        next_action.get("interaction")
        if isinstance(next_action, dict)
        and isinstance(next_action.get("interaction"), dict)
        else None
    )
    return {
        "operationId": operation["operation_id"],
        "requestId": operation["request_id"],
        "userSubject": operation["user_subject"],
        "capability": operation["capability_name"],
        "capabilityVersion": operation["capability_version"],
        "status": operation["status"],
        "result": operation.get("result"),
        "error": operation.get("error"),
        "nextAction": next_action,
        "interaction": interaction,
        "createdAt": operation["created_at"],
        "updatedAt": operation["updated_at"],
        "finishedAt": operation.get("finished_at"),
    }


def task_response(task: dict) -> dict:
    return {
        "taskId": task["task_id"],
        "userSubject": task["user_subject"],
        "agentHost": task["agent_host"],
        "title": task["title"],
        "status": task["status"],
        "summary": task.get("summary") or {},
        "originEndpointId": task["origin_endpoint_id"],
        "currentOperationId": task.get("current_operation_id"),
        "currentInteractionId": task.get("current_interaction_id"),
        "activeConversationRef": task["active_conversation_ref"],
        "version": task["version"],
        "createdAt": task["created_at"],
        "updatedAt": task["updated_at"],
        "finishedAt": task.get("finished_at"),
    }


def batch_response(batch: dict) -> dict:
    return {
        "batchId": batch["batch_id"],
        "parentTaskId": batch["parent_task_id"],
        "systemId": batch["system_id"],
        "capability": batch["capability_name"],
        "state": batch["state"],
        "currentOrdinal": int(batch["current_ordinal"]),
        "totalCount": int(batch["total_count"]),
        "succeededCount": int(batch["succeeded_count"]),
        "failedCount": int(batch["failed_count"]),
        "skippedCount": int(batch["skipped_count"]),
        "failurePolicy": batch["failure_policy"],
        "items": [
            {
                "ordinal": int(item["ordinal"]),
                "state": item["state"],
                "display": item.get("display_summary") or {},
                "errorCode": item.get("error_code"),
            }
            for item in batch.get("items") or []
        ],
        "createdAt": batch["created_at"],
        "updatedAt": batch["updated_at"],
        "finishedAt": batch.get("finished_at"),
    }


def _batch_item_card_context(batch: dict, item: dict) -> dict:
    display = item.get("display_summary") or {}
    return {
        "batch_ordinal": int(item["ordinal"]),
        "batch_total": int(batch["total_count"]),
        "target_title": str(display.get("title") or ""),
        "target_sender": str(display.get("sender") or ""),
        "target_date": str(display.get("date") or ""),
    }


def continuation_response(continuation: dict) -> dict:
    return {
        "endpointId": continuation["endpoint_id"],
        "selectedTaskId": continuation.get("selected_task_id"),
        "candidateTaskIds": continuation.get("candidate_task_ids") or [],
        "state": continuation["state"],
        "executionMode": continuation["execution_mode"],
        "allowNewOperation": continuation.get("allow_new_operation") is True,
        "reason": continuation.get("reason"),
        "expiresAt": continuation["expires_at"],
        "version": continuation["version"],
        "updatedAt": continuation["updated_at"],
    }


def task_continuation_candidate_response(candidate: dict, ordinal: int) -> dict:
    task = candidate["task"]
    origin = candidate["origin_endpoint"]
    return {
        "ordinal": ordinal,
        "taskId": task["task_id"],
        "title": task["title"],
        "status": task["status"],
        "phase": task_continuation_phase(task),
        "origin": {
            "clientType": origin.get("client_type"),
            "label": origin.get("label"),
        },
        "updatedAt": task["updated_at"],
        "finishedAt": task.get("finished_at"),
    }


def task_continuation_phase(task: dict) -> str:
    status = str(task.get("status") or "")
    if status == "waiting_user":
        return "waiting_user"
    if status == "running":
        return "running"
    if status == "active":
        return "ready"
    return "terminal"


def task_continuation_execution_mode(
    task: dict,
    *,
    allow_follow_up: bool,
) -> str:
    status = str(task.get("status") or "")
    if status == "active":
        return "resume"
    if status == "succeeded" and allow_follow_up:
        return "follow_up"
    return "observe_only"


def endpoint_response(endpoint: dict) -> dict:
    return {
        "endpointId": endpoint["endpoint_id"],
        "userSubject": endpoint["user_subject"],
        "agentHost": endpoint["agent_host"],
        "clientType": endpoint["client_type"],
        "externalSubject": endpoint["external_subject"],
        "accountId": endpoint.get("account_id"),
        "conversationRef": endpoint["conversation_ref"],
        "label": endpoint.get("label"),
        "capabilities": endpoint.get("capabilities") or [],
        "route": endpoint.get("route") or {},
        "state": endpoint["state"],
        "createdAt": endpoint["created_at"],
        "updatedAt": endpoint["updated_at"],
        "lastSeenAt": endpoint["last_seen_at"],
    }


def timeline_entry_response(entry: dict) -> dict:
    return {
        "entryId": entry["entry_id"],
        "sequence": entry["sequence"],
        "entryType": entry["entry_type"],
        "taskId": entry.get("task_id"),
        "role": entry.get("role"),
        "text": entry.get("text"),
        "payload": entry.get("payload") or {},
        "createdAt": entry["created_at"],
    }


def _artifact_notification(event: dict) -> dict:
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    return {
        "artifactId": payload.get("artifactId"),
        "artifactType": payload.get("artifactType"),
        "filename": payload.get("filename"),
        "contentType": payload.get("contentType"),
        "size": payload.get("size"),
        "mediaUrl": payload.get("downloadUrl"),
        "expiresAt": payload.get("expiresAt"),
    }


def _timeline_notification_message(entry: dict) -> str:
    source = entry.get("source") if isinstance(entry.get("source"), dict) else {}
    client_type = str(source.get("clientType") or "unknown")
    source_label = {
        "web": "网页端",
        "webchat": "网页端",
        "telegram": "Telegram",
        "openclaw-weixin": "微信",
    }.get(client_type, str(source.get("label") or "其他端"))
    actor = "你" if entry.get("role") == "user" else "智能体"
    text = str(entry.get("text") or "").strip()
    return f"【{source_label} · {actor}】\n{text}"


_TASK_TITLE_LABELS = {
    "Prepare OA Efficiency-Data Approval": "OA 效能数据审批",
    "Prepare OA Travel-Expense Approval": "OA 差旅费审批",
    "Prepare OA Business-Settlement Approval": "OA 业务结算单审批",
    "Prepare OA Annual-Leave-Quota Approval": "OA 年假剩余额度处理审批",
    "Prepare OA Product Initiation Approval": "OA 产品立项审批",
    "Prepare OA Research Project Approval": "OA 研发项目立项审批",
    "Prepare OA Config Library Approval": "OA 配置库申请审批",
    "Prepare OA Labor-Contract Renewal Approval": "OA 劳动合同续签审批",
    "Prepare OA Intellectual-Property Declaration Approval": "OA 知识产权申报审批",
    "Prepare OA Intellectual-Property Reward Acknowledgement": "OA 知识产权奖励阅办",
    "Prepare OA Attendance Confirmation": "OA 月度考勤确认",
    "Prepare OA Weekly-Report Acknowledgement": "OA 周报阅办",
    "Prepare OA Standard-Collaboration Approval": "OA 普通事项审批",
    "Prepare OA Workflow Revoke": "OA 流程撤销",
    "Prepare OA Business Trip Draft": "OA 出差申请草稿",
    "Prepare OA Business Trip Submission": "OA 出差申请提交",
    "Prepare OA Leave Draft": "OA 请假申请草稿",
    "Prepare OA Leave Submission": "OA 请假申请提交",
    "Prepare OA Missed-Punch Draft": "OA 补签申请草稿",
    "Prepare OA Missed-Punch Approval": "OA 补签申请审批",
    "Prepare All Pending OA Missed-Punch Approvals": "批量处理 OA 补签申请",
    "Prepare OA Meeting Creation": "OA 会议创建",
    "Prepare and Deliver One OA Certificate Scan": "OA 证书文件交付",
    "Prepare Taihua Work Log": "工作日志提交",
}


def _task_notification_message(task: dict, event: dict) -> str:
    event_type = str(event.get("eventType") or "")
    raw_title = str(task.get("title") or "AgentBridge 任务")
    title = _TASK_TITLE_LABELS.get(raw_title, raw_title)
    if event_type == "task.created":
        return f"{title}：任务已在另一端发起。"
    if event_type in {
        "task.operation.linked",
        "task.operation.running",
    }:
        return f"{title}：任务正在执行。"
    if event_type == "task.operation.requires_user_action":
        return f"{title}：任务正在等待用户填写或确认。"
    if event_type == "task.interaction.waiting":
        return f"{title}：任务正在等待用户填写或确认。"
    if event_type == "task.interaction.completed":
        return f"{title}：可信确认已完成。"
    if event_type == "task.operation.succeeded":
        return f"{title}：已完成。"
    if event_type == "task.completed":
        return f"{title}：已完成。"
    if event_type == "task.canceled":
        return f"{title}：用户已取消本次操作。"
    if event_type == "task.interaction.expired":
        return f"{title}：可信确认已过期，请从智能体重新发起。"
    if event_type == "task.interaction.superseded":
        return f"{title}：当前交互已被更新，请使用最新卡片继续。"
    if event_type in {
        "task.interaction.failed",
        "task.operation.failed",
        "task.failed",
    }:
        return f"{title}：执行失败，请查看任务详情。"
    if event_type == "task.operation.outcome_unknown":
        return f"{title}：最终结果未能确认，请先在目标系统核对。"
    if event_type in {"plan.proposed", "plan.validated", "plan.started"}:
        return f"{title}：跨系统任务计划已启动。"
    if event_type == "plan.step.started":
        return f"{title}：正在执行下一步。"
    if event_type == "plan.step.succeeded":
        return f"{title}：当前步骤已完成。"
    if event_type == "plan.result.ready":
        return f"{title}：可核对的组合任务结果已生成。"
    if event_type == "plan.step.resumed":
        return f"{title}：登录恢复后已自动继续。"
    if event_type == "plan.step.recovered":
        return f"{title}：服务恢复后已自动继续。"
    if event_type in {"plan.step.waiting", "plan.authorization.waiting"}:
        return f"{title}：正在等待用户填写或确认。"
    if event_type == "plan.completed":
        return f"{title}：跨系统任务已完成。"
    if event_type == "plan.canceled":
        return f"{title}：跨系统任务已取消。"
    if event_type == "plan.step.failed":
        return f"{title}：跨系统任务执行失败，请查看任务详情。"
    if event_type == "plan.outcome_unknown":
        return f"{title}：最终结果未能确认，请先在目标系统核对。"
    return f"{title}：任务状态已更新为 {task['status']}。"


def _plan_result_notification_message(task: dict, projection: dict) -> str:
    raw_title = str(task.get("title") or "AgentBridge 任务")
    title = _TASK_TITLE_LABELS.get(raw_title, raw_title)
    result = projection.get("result") if isinstance(projection.get("result"), dict) else {}
    draft = str(result.get("draft") or "").strip()
    included = int(result.get("included_count") or 0)
    excluded = int(result.get("excluded_count") or 0)
    if projection.get("kind") == "private_draft" and draft:
        suffix = f"\n\n采用 {included} 项"
        if excluded:
            suffix += f"，排除 {excluded} 项"
        prefix = f"{title}：草稿已生成。\n\n"
        ending = f"{suffix}。"
        maximum_message_chars = 3_800
        available = max(0, maximum_message_chars - len(prefix) - len(ending))
        if len(draft) > available:
            draft = draft[: max(0, available - 7)].rstrip() + "\n（已截断）"
        return f"{prefix}{draft}{ending}"
    return f"{title}：可核对的组合任务结果已生成。"


def challenge_response(challenge: dict) -> dict:
    return {
        "challengeId": challenge["challenge_id"],
        "type": challenge["challenge_type"],
        "state": challenge["state"],
        "systemId": challenge["system_id"],
        "systemName": challenge["system_name"],
        "userSubject": challenge["user_subject"],
        "sessionId": challenge["session_id"],
        "expectedPrincipalRef": challenge.get("expected_principal_ref"),
        "origin": challenge["origin"],
        "cardUrl": challenge["card_url"],
        "expiresAt": challenge["expires_at"],
        "error": challenge.get("error"),
        "result": challenge.get("result"),
    }
