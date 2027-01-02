import {
  AGENTBRIDGE_TOOL_CATALOG,
  AGENTBRIDGE_USER_TURN_SOURCE_TOOLS,
} from "./tool-catalog.js";
import { extractToolPayload } from "./mcp-client.js";
import { skillBindingMeta, reserveSkillLoad, draftSampleGuard, workspaceSkillTrialGuard, boundSkillToolGuard, captureWorkLogDraft, noteScopedReadAttempt } from "./business-skills.js";
import { staticToolScope } from "./tool-scopes.js";
import { skillRunMeta } from "./skill-preload.js";
import { skillEvaluationOriginMeta } from "./skill-evaluation-origin.js";
import {
  HOST_CONTEXT_META_KEY,
  TASK_CONTEXT_META_KEY,
  hostContextMeta,
} from "./host-contract.js";

import { transportRecoveryStrategy } from "./recovery-policy.js";
import { channelFromPrivateSessionKey } from "./interaction.js";

export { HOST_CONTEXT_META_KEY, TASK_CONTEXT_META_KEY, hostContextMeta };

export const IDENTITY_STATUS_TOOL_NAME = "agentbridge_identity_status";
export const AGENTBRIDGE_GOVERNED_ENTRY_TOOL_NAMES = Object.freeze([
  "agentbridge_task_plan_prepare",
  "agentbridge_task_plan_cancel",
  "agentbridge_task_cancel",
  "agentbridge_business_watch_create",
  "agentbridge_business_watch_update",
  "oa_efficiency_data_approval_prepare",
  "oa_travel_expense_approval_prepare",
  "oa_business_trip_approval_prepare",
  "oa_business_settlement_approval_prepare",
  "oa_labor_contract_renewal_approval_prepare",
  "oa_intellectual_property_declaration_approval_prepare",
  "oa_intellectual_property_reward_acknowledgement_prepare",
  "oa_overtime_approval_prepare",
  "oa_leave_approval_prepare",
  "oa_annual_leave_quota_approval_prepare",
  "oa_product_initiation_approval_prepare",
  "oa_research_project_approval_prepare",
  "oa_config_library_approval_prepare",
  "oa_resignation_approval_prepare",
  "oa_work_handover_approval_prepare",
  "oa_flight_application_approval_prepare",
  "oa_attendance_confirmation_prepare",
  "oa_weekly_report_acknowledgement_prepare",
  "oa_quarterly_performance_acknowledgement_prepare",
  "oa_standard_collaboration_approval_prepare",
  "oa_workflow_revoke_prepare",
  "oa_business_trip_prepare",
  "oa_business_trip_submit_prepare",
  "oa_leave_prepare",
  "oa_leave_submit_prepare",
  "oa_missed_punch_prepare",
  "oa_missed_punch_approval_prepare",
  "oa_missed_punch_approval_batch_prepare",
  "oa_workflow_pending_batch_prepare",
  "oa_meeting_room_application_prepare",
  "oa_meeting_room_application_cancel_prepare",
  "oa_meeting_reply_prepare",
  "oa_meeting_create_prepare",
  "yuque_session_login",
  "taihua_work_log_create_prepare",
  "taihua_session_login",
  "smartlight_alarm_remark_update_prepare",
  "smartlight_alarm_work_area_submit_prepare",
  "smartlight_alarm_work_area_revoke_prepare",
  "smartlight_rtu_alarm_dispose_prepare",
  "smartlight_session_login",
  "oa_session_login",
]);
const AGENTBRIDGE_GOVERNED_ENTRY_TOOLS = new Set(
  AGENTBRIDGE_GOVERNED_ENTRY_TOOL_NAMES,
);
export const AGENTBRIDGE_INDEPENDENT_TASK_ENTRY_TOOL_NAMES = Object.freeze(
  AGENTBRIDGE_GOVERNED_ENTRY_TOOL_NAMES.filter(
    (name) => name.endsWith("_prepare") && name !== "agentbridge_task_plan_prepare",
  ),
);
const AGENTBRIDGE_INDEPENDENT_TASK_ENTRY_TOOLS = new Set(
  AGENTBRIDGE_INDEPENDENT_TASK_ENTRY_TOOL_NAMES,
);
const TASK_FINALIZATION_TIMEOUT_MS = 3_000;
const INDEPENDENT_READ_TASK_TOOLS = new Set([
  ...AGENTBRIDGE_TOOL_CATALOG.filter(
    (tool) => isTaskEligibleTool(tool.name) &&
      tool.annotations?.readOnlyHint === true &&
      !AGENTBRIDGE_USER_TURN_SOURCE_TOOLS.includes(tool.name),
  ).map((tool) => tool.name),
]);
const SAFE_MCP_RETRY_DELAYS_MS = Object.freeze([500, 2_000]);
const UNREFERENCED_FAILURE_STATUSES = new Set([
  "canceled",
  "deferred",
  "error",
  "expired",
  "failed",
  "not_found",
  "outcome_unknown",
  "pending",
  "processing",
  "rejected",
  "requires_user_action",
  "running",
  "unknown",
  "waiting_user",
]);
const AGENTBRIDGE_AGENT_FACING_TOOL_CATALOG = Object.freeze(
  AGENTBRIDGE_TOOL_CATALOG.filter(
    (descriptor) =>
      descriptor.name === "agentbridge_skill_authoring" || descriptor.annotations?.readOnlyHint === true ||
      AGENTBRIDGE_GOVERNED_ENTRY_TOOLS.has(descriptor.name),
  ),
);
export const AGENTBRIDGE_AGENT_FACING_TOOL_NAMES = Object.freeze([
  IDENTITY_STATUS_TOOL_NAME,
  ...AGENTBRIDGE_AGENT_FACING_TOOL_CATALOG.map((tool) => tool.name),
]);
export const AGENTBRIDGE_PROXY_TOOL_NAMES = AGENTBRIDGE_AGENT_FACING_TOOL_NAMES;

export function isIndependentTaskEntryTool(name) {
  return AGENTBRIDGE_INDEPENDENT_TASK_ENTRY_TOOLS.has(String(name || ""));
}

export function createAgentBridgeProxyTools({
  context,
  identityRouter,
  serverName,
  taskIdResolver = null,
  taskIdBinder = null,
  taskRunRefResolver = null,
  taskRunContextResolver = null,
  taskScopeResolver = null,
  planningContextFactory = null,
  planningRepairResolver = null,
  taskContinuationResolver = null,
  interactionGetGuard = null,
  terminalPlanGuard = null,
  readOnlyReferenceGuard = null,
  argumentNormalizer = null,
  skillTrialResolver = null,
  skillTrialResultHandler = null,
  trustedResultHandler = null,
  trustedResultContextFactory = null,
  privatePendingGuard = null,
  performanceRecorder = null,
  logger = null,
}) {
  const identity = identityRouter.resolveToolContext(context);
  const workspaceSession = isWorkspaceSession(context.sessionKey);
  const resolveIdentity = (signal) => {
    if (identity.bound) {
      return identity;
    }
    if (!workspaceSession) {
      return identity;
    }
    return identityRouter.resolveWorkspaceSession(
      context.sessionKey,
      { signal },
    );
  };
  const statusTool = createIdentityStatusTool(resolveIdentity);
  if (!identity.bound && !workspaceSession) {
    return [statusTool];
  }
  const allowedToolNames = identity.bound
    ? identityRouter.allowedToolNamesForBinding?.(identity.binding)
    : null;
  const authorizedCatalog = allowedToolNames
    ? AGENTBRIDGE_AGENT_FACING_TOOL_CATALOG.filter((descriptor) =>
        allowedToolNames.has(descriptor.name),
      )
    : AGENTBRIDGE_AGENT_FACING_TOOL_CATALOG;
  const scope = staticToolScope(identityRouter.config?.toolScope);
  const visibleCatalog = scope ? authorizedCatalog.filter(descriptor => scope.has(descriptor.name)) : authorizedCatalog;
  return [
    statusTool,
    ...visibleCatalog.map((descriptor) =>
      createProxyTool({
        descriptor,
        resolveIdentity,
        identityRouter,
        context,
        serverName,
        taskIdResolver,
        taskIdBinder,
        taskRunRefResolver,
        taskRunContextResolver,
        taskScopeResolver,
        planningContextFactory,
        planningRepairResolver,
        taskContinuationResolver,
        interactionGetGuard,
        terminalPlanGuard,
        readOnlyReferenceGuard,
        argumentNormalizer,
        skillTrialResolver,
        skillTrialResultHandler,
        trustedResultHandler,
        trustedResultContextFactory,
        privatePendingGuard,
        performanceRecorder,
        logger,
      }),
    ),
  ];
}

function isWorkspaceSession(sessionKey) {
  return (
    typeof sessionKey === "string" &&
    /^agent:[^:]+:agentbridge-workspace:direct:/i.test(sessionKey.trim())
  );
}

function createIdentityStatusTool(resolveIdentity) {
  return {
    name: IDENTITY_STATUS_TOOL_NAME,
    label: "AgentBridge Identity Status",
    description:
      "Check whether this private conversation has a provisioned AgentBridge identity. " +
      "Use this when OA tools are unavailable; never ask the user for an MCP token.",
    parameters: {
      type: "object",
      properties: {},
      additionalProperties: false,
    },
    execute: async (_toolCallId, _rawParams, signal) => {
      const identity = await resolveIdentity(signal);
      return jsonToolResult({
        status: identity.bound ? "bound" : "unbound",
        identityLabel: identity.binding?.label || null,
        reason: identity.reason,
        nextAction: identity.bound
          ? null
          : "Ask the AgentBridge administrator to provision this client identity.",
      });
    },
  };
}

function createProxyTool({
  descriptor,
  resolveIdentity,
  identityRouter,
  context,
  serverName,
  taskIdResolver,
  taskIdBinder,
  taskRunRefResolver,
  taskRunContextResolver,
  taskScopeResolver,
  planningContextFactory,
  planningRepairResolver,
  taskContinuationResolver,
  interactionGetGuard,
  terminalPlanGuard,
  readOnlyReferenceGuard,
  argumentNormalizer,
  skillTrialResolver,
  skillTrialResultHandler,
  trustedResultHandler,
  trustedResultContextFactory,
  privatePendingGuard,
  performanceRecorder,
  logger,
}) {
  return {
    name: descriptor.name,
    label: descriptor.title || descriptor.name,
    description: descriptor.description || descriptor.name,
    parameters: descriptor.inputSchema || emptyObjectSchema(),
    ...(descriptor.annotations ? { annotations: descriptor.annotations } : {}),
    execute: (toolCallId, rawParams, signal) => {
      const referenceBlocked = readOnlyReferenceGuard?.();
      if (referenceBlocked) return Promise.resolve(jsonToolResult(referenceBlocked));
      let skillLoad;
      // Capture the accepted turn before any asynchronous work. This context
      // is only for planning recovery; it cannot create a skill/run binding.
      let planningContext = planningContextFactory?.({ ...context, toolCallId,
        toolName: descriptor.name }) || null;
      const invoke = async () => {
      const resolved = resolveIdentity(signal);
      const identity = resolved?.then ? await resolved : resolved;
      if (!identity.bound) {
        return jsonToolResult({
          status: "unbound",
          reason: identity.reason,
          error: {
            code: "IDENTITY_NOT_PROVISIONED",
            message:
              "This AgentBridge client identity is not provisioned.",
          },
        });
      }
      const referenceBlocked = readOnlyReferenceGuard?.();
      if (referenceBlocked) return jsonToolResult(referenceBlocked);
      if (planningContextFactory) planningContext = planningContextFactory({ ...context,
        toolCallId, toolName: descriptor.name, identity }) || planningContext;
      const stalePlanningCall = () => descriptor.name === "agentbridge_task_plan_prepare" &&
        planningContext && !planningContext.isCurrent();
      const stalePlanningResult = () => jsonToolResult({ status: "rejected", error: {
        code: "PLAN_TURN_CONTEXT_CHANGED",
        message: "计划准备所属的请求或身份已改变，请停止旧请求，不要复用新的会话上下文。",
      } });
      if (stalePlanningCall()) return stalePlanningResult();
      let resultViewIssuance = null;
      if (descriptor.name === "oa_workflow_pending_list" && trustedResultHandler && trustedResultContextFactory) {
        try {
          resultViewIssuance = trustedResultContextFactory({ identityRouter, identity, context,
            toolCallId, toolName: descriptor.name });
        } catch { /* Missing trusted delivery context suppresses only the optional result card. */ }
      }
      if (privatePendingGuard && !resultViewIssuance?.isCurrent()) return null;
      const normalizedParams = normalizeParams(rawParams);
      const trial = skillTrialResolver?.(context.sessionKey);
      const trialBlocked = workspaceSkillTrialGuard(trial, descriptor.name, normalizedParams);
      if (trialBlocked) return jsonToolResult(trialBlocked);
      const skillRun = taskRunRefResolver?.(toolCallId, context.sessionKey, "agentbridge_skill_get");
      const exact = taskRunContextResolver?.(toolCallId, context.sessionKey, context.runId);
      const skillContext = { ...context, runId: taskRunRefResolver
        ? (skillRun || (descriptor.name !== "agentbridge_skill_get" && exact?.status === "missing" ? context.runId : null))
        : context.runId };
      if (exact?.status === "rejected") {
        return jsonToolResult({ status: "rejected", error: { code: "SKILL_RUN_CONTEXT_REQUIRED",
          message: "当前工具缺少精确的身份、会话和独立回合关联，不能复用其他调用的上下文。" } });
      }
      const scopeBlocked = boundSkillToolGuard(identityRouter, skillContext, identity, descriptor.name, normalizedParams, {proxy:true});
      if (scopeBlocked) {
        if (descriptor.name === "database_execute" || descriptor.name === "oa_workflow_pending_list") {
          noteScopedReadAttempt(identityRouter, skillContext, identity, descriptor.name, { rejected: true });
        }
        return jsonToolResult(scopeBlocked);
      }
      const sampleBlocked = draftSampleGuard(identityRouter, skillContext, identity, descriptor.name, normalizedParams);
      if (sampleBlocked) return jsonToolResult(sampleBlocked);
      if (descriptor.name === "agentbridge_skill_get") {
        skillLoad = reserveSkillLoad(identityRouter, skillContext, identity, normalizedParams, signal);
        if (skillLoad.rejection) return jsonToolResult(skillLoad.rejection);
      }
      if (isTaskEligibleTool(descriptor.name)) {
        const stopped = terminalPlanGuard?.({ sessionKey: context.sessionKey, runId: context.runId, toolCallId, toolName: descriptor.name });
        if (stopped) return jsonToolResult(stopped);
      }
      const params =
        argumentNormalizer?.({
          sessionKey: context.sessionKey,
          toolName: descriptor.name,
          params: normalizedParams,
        }) || normalizedParams;
      const planningRepair = planningRepairResolver?.(context.sessionKey, descriptor.name, planningContext);
      const callParams = paramsWithStableIdempotencyKey({
        descriptor,
        params,
        toolCallId,
        runId: context.runId,
        planningIdempotencyKey: planningRepair?.idempotencyKey,
      });
      if (descriptor.name === "agentbridge_interaction_get") {
        const guarded = interactionGetGuard?.({
          sessionKey: context.sessionKey,
          runId: context.runId,
          toolCallId,
          interactionId: params.interaction_id,
        });
        if (guarded) {
          return {
            ...jsonToolResult(guarded),
            details: {
              mcpServer: serverName,
              mcpTool: descriptor.name,
              structuredContent: guarded,
            },
          };
        }
      }
      const continuation = taskContinuationResolver?.(context.sessionKey);
      if (descriptor.name === "agentbridge_task_cancel" && continuation?.taskId &&
          params.task_id !== continuation.taskId) {
        return jsonToolResult({ status: "rejected", taskId: continuation.taskId,
          error: { code: "TASK_CANCEL_TARGET_MISMATCH",
            message: "The requested cancellation does not match the task selected for this turn. Cancel only the selected task; do not claim success or use a historical task ID." } });
      }
      if (descriptor.name === "agentbridge_task_plan_cancel" && continuation?.taskId) {
        const response = await identity.client.callTool("agentbridge_task_plan_get",
          { plan_id: params.plan_id }, { signal, meta: hostContextMeta() });
        const plan = (response?.result || response)?.plan;
        if (plan?.planId !== params.plan_id || plan?.taskId !== continuation.taskId) {
          return jsonToolResult({ status: "rejected", taskId: continuation.taskId,
            error: { code: "TASK_CANCEL_TARGET_MISMATCH",
              message: "The plan does not belong to the selected task. Nothing was canceled; use the selected task ID with agentbridge_task_cancel." } });
        }
      }
      if (
        continuation &&
        continuation.allowNewOperation !== true &&
        isTaskEligibleTool(descriptor.name)
      ) {
        return jsonToolResult({
          status: "continuation_blocked",
          taskId: continuation.taskId,
          taskStatus: continuation.taskStatus,
          executionMode: continuation.executionMode,
          error: {
            code: "TASK_CONTINUATION_OBSERVE_ONLY",
            message:
              "The selected task is waiting, running, or terminal. Use the supplied task snapshot and existing trusted interaction; do not start another business operation.",
          },
        });
      }
      const resolution = await resolveTaskId({
        descriptor,
        identity,
        identityRouter,
        context,
        toolCallId,
        taskIdResolver,
        taskIdBinder,
        taskRunRefResolver,
        taskScopeResolver,
        planningContext,
        planningRepair,
        logger,
        resultViewIssuance,
      });
      if (resolution?.planningControl) {
        const result = {
          ...jsonToolResult(resolution.planningControl),
          details: { mcpServer: serverName, mcpTool: descriptor.name,
            agentbridgeTaskId: resolution.taskId,
            structuredContent: resolution.planningControl },
        };
        return trustedResultHandler ? await trustedResultHandler(
          { toolCallId, toolName: descriptor.name, params: callParams, result, planningContext },
          context,
        ) : result;
      }
      if (stalePlanningCall()) return stalePlanningResult();
      const taskId = resolution?.taskId || null;
      // A lost local journal cannot turn an existing central task into a
      // second read, lease renewal, card or status message.
      if (privatePendingGuard && !resolution?.freshTask) return null;
      const coordinatorLease = taskId
        ? resolution?.coordinatorLease || await renewCoordinatorLease({
            client: identity.client,
            taskId,
            logger,
            signal,
          })
        : null;
      let result;
      const transportRecovery = {};
      // Without a binding, a first GET creates one at the center. A dropped
      // receipt cannot be retried as though it were an idempotent lookup.
      const retry = privatePendingGuard || skillLoad?.createsBinding ? null : safeTransportRetryPolicy({
        descriptor,
        logger,
        transportRecovery,
      });
      try {
        if (stalePlanningCall()) return stalePlanningResult();
        if (privatePendingGuard && (!coordinatorLease?.version ||
            !resultViewIssuance?.bindEndpoint({ sourceTaskId: taskId, endpointId: resolution.originEndpointId,
              endpoint: resolution.endpoint }) || !privatePendingGuard(resolution))) {
          return null;
        }
        // Task resolution and lease renewal can yield while another tool starts
        // loading a Skill. Check again before sending any business arguments.
        const blocked = skillLoad ? skillLoad.check()
          : boundSkillToolGuard(identityRouter, skillContext, identity, descriptor.name, callParams, {proxy:true});
        if (blocked) {
          // Only this call's newly created read task has no other continuation
          // to finish it. A shared turn or resumed task may still have work.
          if (resolution?.createdForCall) await finishHostTask({
            client: identity.client, taskId, logger, causationRef: boundedText(toolCallId, 256),
            outcome: {status:"failed",errorCode:blocked.error.code,message:blocked.error.message},
          });
          return jsonToolResult(blocked);
        }
        result = await identity.client.callToolResult(
          descriptor.name,
          callParams,
          {
            signal,
            ...(descriptor.name === "agentbridge_task_plan_catalog"
              ? {
                  beforeSend: () => {
                    const lateBlocked = boundSkillToolGuard(
                      identityRouter, skillContext, identity, descriptor.name, callParams, { proxy: true },
                    );
                    return lateBlocked ? { __agentbridgeBlocked: lateBlocked } : undefined;
                  },
                }
              : {}),
            meta: {
              ...hostContextMeta(),
              ...skillEvaluationOriginMeta(identityRouter, skillContext, identity, descriptor.name, callParams),
              ...skillBindingMeta(identityRouter, skillContext, identity),
              ...(skillLoad ? skillRunMeta(skillContext) : {}),
              ...(trial ? { "agentbridge/skill-trial": { dispatchId: trial.dispatch_id } } : {}),
              ...(taskId
                ? {
                  [TASK_CONTEXT_META_KEY]: {
                    taskId,
                    hostRunId: boundedText(toolCallId, 256),
                    toolCallId: boundedText(toolCallId, 256),
                    ...(coordinatorLease?.version
                      ? {
                          coordinatorLeaseVersion: String(
                            coordinatorLease.version,
                          ),
                        }
                      : {}),
                  },
                }
                : {}),
            },
            ...(retry ? { retry } : {}),
          },
        );
        if (result?.__agentbridgeBlocked) {
          return jsonToolResult(result.__agentbridgeBlocked);
        }
      } catch (error) {
        if (skillLoad) {
          const stale = skillLoad.check();
          if (stale) return jsonToolResult(stale);
          if (skillLoad.createsBinding && (error?.retryable ||
              ["MCP_TIMEOUT", "MCP_EMPTY_RESPONSE", "MCP_INVALID_RESPONSE"].includes(error?.code))) {
            return jsonToolResult(skillLoad.unconfirmed());
          }
        }
        if (taskId) {
          await finishHostTask({
            client: identity.client,
            taskId,
            outcome: {
              status: "failed",
              errorCode: safeErrorCode(error),
              message: safeErrorMessage(error),
            },
            logger,
            causationRef: boundedText(toolCallId, 256),
          });
        }
        throw error;
      }
      if (skillLoad) {
        const rejected = skillLoad.finish(extractToolPayload(result));
        if (rejected) return jsonToolResult(rejected);
      }
      if (descriptor.name === "agentbridge_task_plan_prepare" || descriptor.name === "agentbridge_task_plan_get") {
        captureWorkLogDraft(identityRouter, skillContext, identity, taskId, result);
      }
      if (descriptor.name === "database_execute" || descriptor.name === "oa_workflow_pending_list") {
        noteScopedReadAttempt(identityRouter, skillContext, identity, descriptor.name, {
          rejected: Boolean(result?.isError),
          args: normalizedParams?.arguments,
          taskId,
          payload: extractToolPayload(result),
        });
      }
      if (trial) skillTrialResultHandler?.(context.sessionKey, trial, normalizedParams, extractToolPayload(result));
      if (["agentbridge_task_cancel", "agentbridge_task_plan_cancel"].includes(descriptor.name)) {
        const payload = extractToolPayload(result);
        if (!result.isError && !payload?.error && !["failed", "rejected", "not_found"].includes(payload?.status)) {
          const target = payload.plan || payload.task;
          const idMatches = descriptor.name === "agentbridge_task_cancel"
            ? target?.taskId === params.task_id
            : target?.planId === params.plan_id;
          const selectionMatches = !continuation?.taskId || target?.taskId === continuation.taskId;
          const cancellationPending = descriptor.name === "agentbridge_task_cancel"
            && payload.status === "running" && payload.cancellation_pending === true
            && ["active", "running"].includes(target?.status);
          if (!idMatches || !selectionMatches || (!cancellationPending && (target?.state || target?.status) !== "canceled")) {
            return jsonToolResult({ status: "unconfirmed", requestedTaskId: params.task_id || null,
              requestedPlanId: params.plan_id || null,
              error: { code: "TASK_CANCEL_RESULT_UNCONFIRMED",
                message: "Cancellation response did not confirm the exact selected target in canceled state. Do not report success or retry automatically; inspect the authoritative task state." } });
          }
        }
      }
      if (taskId) {
        const hasReferences = descriptor.name === "agentbridge_task_plan_prepare"
          ? true
          : await observeTaskResult({
              client: identity.client,
              taskId,
              result,
              logger,
              signal,
            });
        if (!hasReferences) {
          await finishHostTask({
            client: identity.client,
            taskId,
            outcome: taskOutcomeForUnreferencedResult(result),
            logger,
            causationRef: boundedText(toolCallId, 256),
          });
        }
      }
      // This separate host-only request never enters the business tool result
      // or the model tool catalogue. Central validates the completed query,
      // original endpoint and immutable source before issuing an opaque URL.
      let trustedResultView = null;
      if (trustedResultHandler && descriptor.name === "oa_workflow_pending_list" && taskId &&
          resolution?.originEndpointId && identity.binding?.channel === "telegram" &&
          channelFromPrivateSessionKey(context.sessionKey) === "telegram" &&
          result?.isError !== true && extractToolPayload(result)?.status === "succeeded" &&
          (!privatePendingGuard || privatePendingGuard(resolution, result)) &&
          resultViewIssuance?.bindEndpoint({ sourceTaskId: taskId,
            endpointId: resolution.originEndpointId, endpoint: resolution.endpoint }) === true) {
        try {
          const response = await identity.client.callTool("agentbridge_result_view", { operation: "issue", task_id: taskId }, {
            signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(TASK_FINALIZATION_TIMEOUT_MS)]) : AbortSignal.timeout(TASK_FINALIZATION_TIMEOUT_MS),
            meta: { ...hostContextMeta(), [TASK_CONTEXT_META_KEY]: { taskId, endpointId: resolution.originEndpointId } },
          });
          if (response?.status === "succeeded" && resultViewIssuance.isCurrent()) {
            trustedResultView = { view: response.resultView, sourceTaskId: taskId,
              endpointId: resolution.originEndpointId, issuance: resultViewIssuance };
          }
        } catch (error) {
          logger?.warn?.(`AgentBridge result selection surface unavailable; original query preserved (${safeErrorCode(error)})`);
        }
      }
      const nativeResult = {
        ...result,
        details: {
          mcpServer: serverName,
          mcpTool: descriptor.name,
          ...(taskId ? { agentbridgeTaskId: taskId } : {}),
          ...(transportRecovery.recovered
            ? {
                agentbridgeTransportRecovery: {
                  attempts: transportRecovery.attempts,
                  transportCode: transportRecovery.transportCode,
                },
              }
            : {}),
        },
      };
      // The embedded host forwards only content/details to result middleware.
      return trustedResultHandler
        ? await trustedResultHandler(
            { toolCallId, toolName: descriptor.name, params: callParams, result: nativeResult, planningContext,
              ...(trustedResultView ? { trustedResultView } : {}) },
            context,
          )
        : nativeResult;
      };
      const execute = () => invoke().finally(() => skillLoad?.release?.());
      if (!performanceRecorder) return execute();
      // Lazy OpenClaw factories may omit runId. Use the exact observed call
      // binding for telemetry as well as execution; a rejected binding must
      // never inherit the factory's possibly conflicting run.
      let timingRunId;
      try {
        const exact = taskRunContextResolver?.(toolCallId, context.sessionKey, context.runId);
        timingRunId = exact?.status === "bound" ? exact.runId
          : exact?.status === "rejected" || (descriptor.name === "agentbridge_skill_get" && taskRunRefResolver)
            ? undefined : context.runId;
      } catch { /* A telemetry lookup cannot replace the original business result or error. */ }
      return performanceRecorder.run(
        { ...context, runId: timingRunId, toolCallId, toolName: descriptor.name }, execute, "host.tool_call",
      );
    },
  };
}

async function renewCoordinatorLease({
  client,
  taskId,
  logger,
  signal,
}) {
  try {
    const response = await client.callTool(
      "agentbridge_host_coordinator_lease_acquire",
      {
        task_id: taskId,
        lease_seconds: 600,
        takeover: false,
        expected_version: null,
      },
      { signal, meta: hostContextMeta() },
    );
    const lease = response?.coordinatorLease;
    if (!lease || lease.hostInstanceId !== "openclaw-gateway") {
      const error = new Error(
        "AgentBridge did not grant the OpenClaw task coordinator lease",
      );
      error.code = "HOST_COORDINATOR_LEASE_CONFLICT";
      throw error;
    }
    return lease;
  } catch (error) {
    logger?.warn?.(
      `AgentBridge task coordinator lease unavailable (${safeErrorCode(error)})`,
    );
    throw error;
  }
}

function paramsWithStableIdempotencyKey({
  descriptor,
  params,
  toolCallId,
  runId,
  planningIdempotencyKey,
}) {
  if (descriptor.name === "agentbridge_task_plan_prepare" && planningIdempotencyKey) {
    return { ...params, idempotency_key: boundedText(planningIdempotencyKey, 256) };
  }
  if (
    !AGENTBRIDGE_GOVERNED_ENTRY_TOOLS.has(descriptor.name) ||
    !Object.hasOwn(descriptor.inputSchema?.properties || {}, "idempotency_key") ||
    boundedText(params.idempotency_key, 256)
  ) {
    return params;
  }
  const callRef =
    boundedText(toolCallId, 240) || boundedText(runId, 240);
  if (!callRef) {
    return params;
  }
  return {
    ...params,
    idempotency_key: boundedText(`openclaw:${callRef}`, 256),
  };
}

function safeTransportRetryPolicy({
  descriptor,
  logger,
  transportRecovery,
}) {
  if (!supportsSafeTransportRetry(descriptor)) {
    return null;
  }
  return {
    delaysMs: SAFE_MCP_RETRY_DELAYS_MS,
    onRetry({ attempt, nextAttempt, delayMs, error }) {
      const transportCode = safeTransportCode(error);
      logger?.warn?.(
        `AgentBridge MCP transport retry tool=${descriptor.name} ` +
          `attempt=${attempt} nextAttempt=${nextAttempt} ` +
          `delayMs=${delayMs} cause=${transportCode}`,
      );
    },
    onRecovered({ attempts, lastError }) {
      const transportCode = safeTransportCode(lastError);
      transportRecovery.recovered = true;
      transportRecovery.attempts = attempts;
      transportRecovery.transportCode = transportCode;
      logger?.info?.(
        `AgentBridge MCP transport recovered tool=${descriptor.name} ` +
          `attempts=${attempts} cause=${transportCode}`,
      );
    },
  };
}

function supportsSafeTransportRetry(descriptor) {
  const read = descriptor.annotations?.readOnlyHint === true;
  const callClass = read ? "read" :
    AGENTBRIDGE_GOVERNED_ENTRY_TOOLS.has(descriptor.name) ? "prepare" : "unsafe";
  return transportRecoveryStrategy(callClass).startsWith("bounded_retry") &&
    descriptor.annotations?.idempotentHint === true &&
    (read || descriptor.annotations?.destructiveHint !== true);
}

function safeTransportCode(error) {
  const value =
    error?.transportCode ||
    error?.cause?.code ||
    error?.code ||
    error?.name ||
    "UNKNOWN_TRANSPORT_ERROR";
  return String(value)
    .toUpperCase()
    .replace(/[^A-Z0-9_.-]/g, "_")
    .slice(0, 80);
}

async function resolveTaskId({
  descriptor,
  identity,
  identityRouter,
  context,
  toolCallId,
  taskIdResolver,
  taskIdBinder,
  taskRunRefResolver,
  taskScopeResolver,
  planningContext,
  planningRepair,
  logger,
  resultViewIssuance = null,
}) {
  if (!isTaskEligibleTool(descriptor.name)) {
    return null;
  }
  const sessionKey = boundedText(context.sessionKey, 1024);
  if (!sessionKey) {
    return null;
  }
  // Atomic reads can follow a completed task, including pagination and details.
  // Keep each call separate while preserving the shared planning turn below.
  const independentReadCall = INDEPENDENT_READ_TASK_TOOLS.has(descriptor.name);
  const resumedTaskId = boundedText(
    taskIdResolver?.(sessionKey, descriptor.name),
    128,
  );
  if (resumedTaskId) {
    return { taskId: resumedTaskId };
  }
  const independentTaskEntry = isIndependentTaskEntryTool(descriptor.name);
  const sharedTurnRef = boundedText(
        taskRunRefResolver?.(toolCallId, sessionKey, independentTaskEntry ? null : descriptor.name, planningContext),
        256,
      );
  const runRef = independentReadCall ? boundedText(toolCallId, 256) :
    (!independentTaskEntry && sharedTurnRef) ||
    boundedText(context.runId, 256) ||
    boundedText(toolCallId, 256);
  if (!runRef) {
    return null;
  }
  const binding = identity.binding;
  const workspaceSession = isWorkspaceSession(sessionKey);
  const endpointKey = identityRouter.endpointKeyForSession(sessionKey);
  if (!endpointKey) {
    logger?.warn?.(
      "AgentBridge task creation skipped because the session endpoint is not bound",
    );
    return null;
  }
  const delivery =
    context.deliveryContext &&
    typeof context.deliveryContext === "object" &&
    !Array.isArray(context.deliveryContext)
      ? context.deliveryContext
      : {};
  try {
    const response = await identity.client.callTool(
      "agentbridge_host_task_ensure",
      {
        agent_host: "openclaw",
        host_task_key: boundedText(`${sessionKey}|${runRef}`, 1024),
        tool_name: descriptor.name,
        planning_task_key: boundedText(`${sessionKey}|${planningRepair?.sourceRunRef || sharedTurnRef || runRef}`, 1024),
        ...(planningRepair?.sourceTaskId ? { planning_repair_source_task_id: planningRepair.sourceTaskId } : {}),
        endpoint_key: endpointKey,
        client_type: workspaceSession ? "web" : binding.channel,
        external_subject: workspaceSession
          ? workspaceSubject(endpointKey)
          : binding.senderId,
        conversation_ref: sessionKey,
        title: boundedText(descriptor.title || descriptor.name, 240),
        account_id: workspaceSession
          ? workspaceSubject(endpointKey)
          : resultViewIssuance?.route.accountId ?? binding.accountId,
        label: workspaceSession ? "Agent Workspace" : binding.label,
        route: workspaceSession
          ? {}
          : resultViewIssuance?.route || {
              channel: binding.channel,
              to: boundedText(delivery.to, 768) || binding.senderId,
              accountId:
                boundedText(delivery.accountId, 512) || binding.accountId,
              threadId: boundedText(delivery.threadId, 512),
            },
        capabilities: workspaceSession
          ? [
              "workspace.chat",
              "workspace.task.read",
              "workspace.interaction.open",
            ]
          : ["direct_status", "trusted_interaction",
              ...(binding.channel === "telegram" ? ["continuous_flow_v1"] : [])],
        task_scope: taskScopeResolver?.(sessionKey, descriptor.name, planningContext) === "independent"
          ? "independent" : workspaceSession
          ? independentReadCall || independentTaskEntry
            ? "independent"
            : "user_turn"
          : "host_run",
      },
      { meta: hostContextMeta() },
    );
    if (response?.error?.code === "PLAN_REQUIRED") {
      return { taskId: response.taskId || null, planningControl: response };
    }
    const taskId = boundedText(response?.task?.taskId, 128);
    if (!taskId) {
      logger?.warn?.(
        "AgentBridge task creation returned no task ID; business call stopped",
      );
      return taskContextUnavailable();
    } else {
      if (!independentReadCall) taskIdBinder?.(sessionKey, descriptor.name, taskId);
    }
    return { taskId, freshTask: response?.status === "succeeded" && response.reused?.task === false &&
        response.task.agentHost === "openclaw" && response.task.activeConversationRef === sessionKey &&
        response.endpoint?.userSubject && response.task.userSubject === response.endpoint.userSubject,
      createdForCall: independentReadCall && response?.reused?.task === false,
      originEndpointId: boundedText(response?.task?.originEndpointId, 128), endpoint: response?.endpoint,
      ...(reusableEnsureLease(response?.coordinatorLease, taskId)
      ? { coordinatorLease: response.coordinatorLease } : {}) };
  } catch (error) {
    logger?.warn?.(
      `AgentBridge task creation unavailable; business call stopped (${safeErrorCode(error)})`,
    );
    return taskContextUnavailable();
  }
}

function taskContextUnavailable() {
  return { taskId: null, planningControl: { status: "failed", error: {
    code: "TASK_CONTEXT_UNAVAILABLE",
    message: "任务上下文暂不可用，本次请求未进入业务系统。请稍后重试。",
  } } };
}

function workspaceSubject(endpointKey) {
  return boundedText(String(endpointKey).slice("workspace:".length), 768);
}

async function observeTaskResult({ client, taskId, result, logger, signal }) {
  const payload = extractToolPayload(result);
  const references = collectTaskReferences(payload);
  if (
    references.operationIds.length === 0 &&
    references.interactionIds.length === 0
  ) {
    return false;
  }
  const receipt = payload?.taskObservation;
  if (receipt?.schemaVersion === "agentbridge.task-observation.v1" && receipt.taskId === taskId
      && Number.isInteger(receipt.taskVersion) && receipt.taskVersion > 0
      && ["active", "waiting_user", "running", "succeeded", "failed", "outcome_unknown", "canceled",
        "expired", "superseded", "partially_succeeded"].includes(receipt.taskStatus)
      && exactReferences(receipt.operationIds, references.operationIds)
      && exactReferences(receipt.interactionIds, references.interactionIds)) return true;
  try {
    await client.callTool(
      "agentbridge_host_task_observe",
      {
        agent_host: "openclaw",
        task_id: taskId,
        operation_ids: references.operationIds,
        interaction_ids: references.interactionIds,
      },
      { signal, meta: hostContextMeta() },
    );
  } catch (error) {
    logger?.warn?.(
      `AgentBridge task observation unavailable; business result preserved (${safeErrorCode(error)})`,
    );
  }
  return true;
}

function exactReferences(receipt, actual) {
  if (!Array.isArray(receipt) || receipt.length !== actual.length || new Set(receipt).size !== receipt.length) return false;
  return receipt.every(value => typeof value === "string" && actual.includes(value));
}

function reusableEnsureLease(lease, taskId) {
  return lease?.schema === "agentbridge.coordinator-lease.v1" && lease.taskId === taskId
    && lease.hostInstanceId === "openclaw-gateway" && lease.agentHost === "openclaw" && lease.state === "active"
    && Number.isInteger(lease.version) && lease.version > 0
    && Number.isFinite(Date.parse(lease.expiresAt)) && Date.parse(lease.expiresAt) - Date.now() >= 300_000;
}

async function finishHostTask({
  client,
  taskId,
  outcome,
  logger,
  causationRef,
}) {
  try {
    await client.callTool(
      "agentbridge_host_task_finish",
      {
        agent_host: "openclaw",
        task_id: taskId,
        outcome: outcome.status,
        reason: outcome.reason || null,
        error_code: outcome.errorCode || null,
        message: outcome.message || null,
        causation_ref: causationRef || null,
      },
      {
        signal: AbortSignal.timeout(TASK_FINALIZATION_TIMEOUT_MS),
        meta: hostContextMeta(),
      },
    );
  } catch (error) {
    logger?.warn?.(
      `AgentBridge task finalization unavailable; stale-task reconciliation will retry (${safeErrorCode(error)})`,
    );
  }
}

export function taskOutcomeForUnreferencedResult(result) {
  const payload = extractToolPayload(result);
  const status = boundedText(payload?.status, 80)?.toLowerCase() || "";
  const error =
    payload?.error && typeof payload.error === "object"
      ? payload.error
      : null;
  const errorCode = boundedText(
    error?.code || payload?.errorCode || (UNREFERENCED_FAILURE_STATUSES.has(status) ? payload?.code : null),
    120,
  );
  const errorMessage = boundedText(
    error?.message || payload?.errorMessage || (UNREFERENCED_FAILURE_STATUSES.has(status) ? payload?.message : null),
    500,
  );
  if (
    result?.isError === true ||
    errorCode ||
    UNREFERENCED_FAILURE_STATUSES.has(status)
  ) {
    return {
      status: "failed",
      errorCode: errorCode || "HOST_RESULT_MISSING_REFERENCE",
      message:
        errorMessage ||
        "The tool did not produce an operation or trusted-interaction reference.",
    };
  }
  return {
    status: "succeeded",
    reason: "host_tool_completed_without_follow_up",
  };
}

export function collectTaskReferences(value) {
  const operationIds = new Set();
  const interactionIds = new Set();
  const seen = new Set();
  const visit = (item, depth) => {
    if (
      depth > 12 ||
      !item ||
      typeof item !== "object" ||
      seen.has(item)
    ) {
      return;
    }
    seen.add(item);
    if (Array.isArray(item)) {
      for (const child of item.slice(0, 100)) {
        visit(child, depth + 1);
      }
      return;
    }
    for (const [key, child] of Object.entries(item)) {
      if (
        key === "operationId" &&
        typeof child === "string" &&
        child.trim()
      ) {
        operationIds.add(child.trim().slice(0, 256));
      } else if (
        key === "interactionId" &&
        typeof child === "string" &&
        child.trim()
      ) {
        interactionIds.add(child.trim().slice(0, 256));
      } else {
        visit(child, depth + 1);
      }
      if (operationIds.size + interactionIds.size >= 40) {
        return;
      }
    }
  };
  visit(value, 0);
  return {
    operationIds: [...operationIds].slice(0, 20),
    interactionIds: [...interactionIds].slice(0, 20),
  };
}

function isTaskEligibleTool(name) {
  return (
    typeof name === "string" &&
    (name === "agentbridge_task_plan_prepare" ||
      !name.startsWith("agentbridge_")) &&
    !name.endsWith("_session_status")
  );
}

function normalizeParams(value) {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value
    : {};
}

function emptyObjectSchema() {
  return { type: "object", properties: {}, additionalProperties: false };
}

function boundedText(value, maximum) {
  if (typeof value !== "string" && typeof value !== "number") {
    return null;
  }
  const normalized = String(value).trim();
  return normalized ? normalized.slice(0, maximum) : null;
}

function safeErrorCode(error) {
  const value = error?.code || error?.name || "TASK_HUB_ERROR";
  return String(value)
    .toUpperCase()
    .replace(/[^A-Z0-9_.-]/g, "_")
    .slice(0, 80);
}

function safeErrorMessage(error) {
  return (
    boundedText(error?.message, 500) ||
    "AgentBridge business tool call failed before producing a result."
  );
}

function jsonToolResult(value) {
  return {
    content: [{ type: "text", text: JSON.stringify(value) }],
    details: { structuredContent: value },
  };
}
