import { reconcileChildren } from "./workspace_dom.mjs";

// Pure projections shared by timeline cards and task details.
export const TERMINAL_TASK_STATES = new Set([
  "succeeded", "failed", "partially_succeeded", "outcome_unknown", "canceled", "expired", "superseded",
]);

export function taskInteractions(result) {
  return Array.isArray(result.interactions) && result.interactions.length
    ? result.interactions : result.interaction ? [result.interaction] : [];
}

export function actionableTaskInteractions(result) {
  if (TERMINAL_TASK_STATES.has(result.task?.status)) return [];
  const pending = taskInteractions(result).filter(item =>
    ["pending", "processing"].includes(item.state) && item.confirmation?.state !== "recorded");
  if (result.plan) {
    const plan = result.plan;
    const current = plan.steps?.find(step => step.stepKey === plan.currentStepKey);
    if (plan.state !== "waiting_user" || current?.state !== "waiting_user" || !current.interactionId
        || current.interactionId !== result.task?.current_interaction_id) return [];
    return pending.filter(item => item.interactionId === current.interactionId);
  }
  if (result.batch) {
    if (!["running", "waiting_user"].includes(result.batch.state)) return [];
    const current = result.batch.items?.find(item => item.ordinal === result.batch.currentOrdinal);
    return pending.filter(item => current?.interactionId === item.interactionId);
  }
  // Old servers can provide the aggregate without item identities. Only their
  // explicitly current interaction is actionable; never guess from recency.
  if (result.task?.summary?.batch) {
    return pending.filter(item => item.interactionId === result.task.current_interaction_id);
  }
  return pending;
}

export function batchItemStatusLabel(state) {
  return ({queued: "未处理", preparing: "准备中", waiting_user: "等待填写并确认",
    running: "提交与核验中", succeeded: "已核验成功", failed: "失败",
    outcome_unknown: "结果待核对", skipped: "已跳过", canceled: "已取消",
    expired: "已过期", superseded: "已被替换"})[state] || "状态待更新";
}

export function interactionStateLabel(interaction) {
  return completedInteractionPresentation(interaction)?.label || ({
    pending: "等待操作", processing: "处理中", declined: "已取消",
    expired: "已过期", failed: "处理失败", superseded: "已被替换",
  })[interaction.state] || "状态待更新";
}

export function trustedInteractionUrl(value) {
  if (typeof value !== "string") return null;
  try {
    const parsed = new URL(value);
    if (parsed.username || parsed.password || parsed.hash) return null;
    // Trusted card servers allow plain HTTP only for local fixture/development
    // origins. A remote HTTP URL must never become a credential/action link.
    const loopback = ["127.0.0.1", "localhost", "[::1]"].includes(parsed.hostname);
    return parsed.protocol === "https:" || (parsed.protocol === "http:" && loopback)
      ? parsed.href : null;
  } catch {
    return null;
  }
}

export function completedInteractionPresentation(interaction) {
  if (interaction?.state !== "completed") return null;
  if (interaction.type === "business_input") {
    if (interaction.confirmation?.mode === "single" && interaction.confirmation.state === "recorded") {
      return {
        label: "一次确认已记录",
        message: "填写与授权已在同一次确认中记录，无需再次授权；办理是否完成以业务核验结果为准。",
      };
    }
    return {
      label: "字段已提交",
      message: "字段核对已完成，不代表业务已提交；请查看后续授权卡和任务进度。",
    };
  }
  if (interaction.type === "credential") {
    return {
      label: "认证已完成",
      message: "认证步骤已完成，原任务结果请查看后续消息和任务进度。",
    };
  }
  if (interaction.type === "execution_authorization") {
    return {
      label: "已授权",
      message: "授权已完成，业务结果以任务核验为准。",
    };
  }
  return null;
}

export function businessExecutionPresentation(result) {
  const execution = result?.businessExecution;
  if (execution?.schemaVersion !== "agentbridge.business-execution.v1") return null;
  const labels = {
    waiting_business_page: "等待业务页面就绪", preparing_submission: "准备提交",
    final_revalidation: "最终核对身份与材料", verifying_result: "核对 OA 结果",
    request_observed: "已观察到 OA 提交请求",
    awaiting_progress: "执行阶段尚未更新",
    submission_invoked: "已调用 OA 提交入口", submission_scheduled: "提交入口已排队",
    verifying: "核对 OA 结果", not_submitted: "尚未提交",
    verified: "业务结果已核验", outcome_unknown: "结果待核对", failed: "办理未完成",
  };
  const reasons = {
    still_pending: "最近一次核验时，该事项仍在 OA 待办中。",
    pending_coverage_incomplete: "待办列表未读完整，暂不能证明目标已移出待办。",
    pending_coverage_inconsistent: "待办数量与完整性证据不一致，暂不能确认结果。",
    pending_response_invalid: "未取得可核对的待办列表。",
    done_affair_not_found: "事项已移出完整待办，但尚未找到同一事项的已办记录。",
    done_affair_ambiguous: "已办记录中同一事项的匹配不唯一。",
    done_identity_mismatch: "已办记录与原确认事项的流程标识不一致。",
    done_detail_identity_unavailable: "已办详情缺少可核对的流程标识。",
    done_detail_affair_mismatch: "已办详情与原确认事项不一致。",
    done_title_mismatch: "已办记录与原确认事项的标题不一致。",
    done_response_invalid: "未取得可核对的已办记录。",
    read_budget_exceeded: "本轮核对已到时间上限，尚不能确认结果；可再次只读核对原事项。",
    done_scan_unproven: "已办列表尚未取得完整覆盖证据，暂不能确认原事项结果。",
    frozen_identity_incomplete: "原事项缺少完成核验所需的流程标识。",
    body_loading: "OA 正文尚未加载就绪，本次尚未提交。",
    content_loading: "OA 材料尚未加载就绪，本次尚未提交。",
    submit_entry_unavailable: "OA 原始提交入口尚未就绪，本次尚未提交。",
    page_unavailable: "OA 办理页面暂不可用，本次尚未提交。",
    page_loading: "OA 办理页面尚在加载，本次尚未提交。",
    pre_submit_validation_failed: "提交前核对未通过，本次尚未提交，授权未消耗；请重新核对事项身份与材料。",
  };
  const phase = labels[execution.phase];
  if (!phase) return null;
  let message = reasons[execution.reason] || "";
  if (result.task?.status === "outcome_unknown") {
    message = `${message}${message ? " " : ""}原提交结果仍待核对；请先只读查询或到 OA 核对，核对前不要重复提交。`;
  } else if (execution.phase === "verified") {
    message = "已取得本次业务操作的完成核验证据。";
  } else if (execution.phase === "not_submitted" && !message) {
    message = "提交前检查未通过，本次尚未提交到 OA。";
  }
  const submission = execution.requestObserved === true ? "已观察到 OA 提交请求，仍须核验业务结果" : {scheduled: "提交入口已排队，尚不能证明请求发出", invoked: "已调用原始提交入口，仍须核验业务结果",
    not_invoked: "未调用提交入口", observation_unavailable: "暂未取得提交入口观察证据"}[execution.submissionState];
  return {phase, message, submission: execution.phase === "verified" ? null : submission,
    historicalSubmission: execution.phase === "verified" ? submission : null,
    operationStartedAt:execution.operationStartedAt, phaseStartedAt:execution.phaseStartedAt,
    phaseObservedAt:execution.phaseObservedAt,
    running:!TERMINAL_TASK_STATES.has(result.task?.status) && Boolean(execution.operationStartedAt),
    observedAt: execution.lastObservedAt, updatedAt: execution.updatedAt,
    readOnlyQuery: result.task?.status === "outcome_unknown" && execution.readOnlyQuery === "oa_pending"};
}

export function executionWaitMessage(result, now = Date.now()) {
  const execution = businessExecutionPresentation(result);
  const started = Date.parse(execution?.operationStartedAt), phaseStarted = Date.parse(execution?.phaseStartedAt);
  if (!execution?.running || !Number.isFinite(started)) return "";
  const elapsed = Math.max(0, Math.floor((now-started)/1000)), phaseElapsed = Number.isFinite(phaseStarted) ? Math.max(0, Math.floor((now-phaseStarted)/1000)) : null;
  return `本次执行已等待 ${elapsed} 秒${phaseElapsed === null ? " · 暂未取得当前阶段记录。" : ` · 当前阶段 ${phaseElapsed} 秒。`}${execution.phaseObservedAt ? `最近阶段更新：${formatTime(execution.phaseObservedAt)}。` : ""}可以离开此页，任务会继续处理并保留结果；请勿重复提交。`;
}

// This public projection is display-only. Fresh assessment identifiers and
// explicit acknowledgement are still required by the recovery controller.
export function oaRecoveryPresentation(result, now = Date.now()) {
  const recovery = result?.oaPendingRecovery;
  if (!recovery || recovery.originalTaskId !== result.task?.task_id || recovery.canExecute !== false
      || recovery.canPrepare !== false) return null;
  const labels = {not_checked:"原事项待核对", verified_complete:"原事项已核验完成",
    unresolved_still_pending:"原事项仍待核对", blocked:"需先核对办理条件",
    recovery_in_progress:"后续办理进行中", recovery_succeeded:"后续办理已完成",
    recovery_failed:"后续办理未完成", recovery_unknown:"后续办理结果待核对"};
  if (!labels[recovery.status]) return null;
  const messages = {
    not_checked:"先只读核对本事项的当前状态。",
    verified_complete:"已根据 OA 当前记录核验原事项完成，无需重新办理。首次尝试的回执未知记录保留在历史中。",
    unresolved_still_pending:"上次核对时原事项仍在待办中；这不能证明首次提交未执行。继续前需要重新核对。",
    blocked:"当前条件不足，暂不能准备新的办理。请按提示核对原事项。",
    recovery_in_progress:"已建立新的办理任务，请在该任务继续。首次尝试的回执未知记录保留在历史中。",
    recovery_succeeded:"后续办理已完成并取得业务核验证据。首次尝试回执未知，随后重新核对并完成；原执行记录保留在历史中。",
    recovery_failed:"后续办理未完成，请查看该任务的原因。首次尝试的原结果仍待核对。",
    recovery_unknown:"后续办理结果也待核对，请查看该任务的核验记录；不要重复提交。",
  };
  const reasonMessages = {login_required:"OA 登录已失效，请先恢复原账号登录，再核对本事项。",
    identity_changed:"当前 OA 身份与原办理不一致，请先恢复原账号登录。",
    material_changed:"原事项材料已变化，请先到 OA 核对当前材料。",
    target_identity_changed:"原事项或审批节点已变化，请先到 OA 核对。",
    conflicting_or_completed_evidence:"发现冲突或完成证据，请先到 OA 核对，不能重复准备。",
    permission_required:"当前账号暂不具备原事项的办理权限，请先核对账号和权限。",
    recovery_chain_unsupported:"此任务已经是一次后续办理，请先核对其结果，不能继续创建新的尝试。",
    origin_evidence_invalid:"原办理记录缺少完整的核对依据，请到 OA 核对原事项。",
    assessment_evidence_invalid:"上次核对记录已不可用，请重新核对原事项。",
    recovery_evidence_invalid:"后续办理关联暂不能核验，请到 OA 核对原事项。",
    recovery_result_unverified:"后续任务已结束，但业务完成证据尚未核验，请先查看结果记录。",
    recovery_prepare_retryable:"同一后续任务的材料准备尚未完成，请先重新核对原事项，再恢复材料准备。",
    unsupported:"此历史任务暂不支持恢复，请到 OA 核对原事项。"};
  reasonMessages.read_budget_exceeded = "本轮核对已到时间上限，尚不能确认结果；可再次只读核对原事项，不会重新提交。";
  reasonMessages.done_scan_unproven = "已办列表尚未取得完整覆盖证据，不能据此确认结果；可再次只读核对原事项。";
  const expiry = Date.parse(recovery.expiresAt);
  const historicalVerification = recovery.status === "verified_complete" &&
    (recovery.stale === true || Number.isFinite(expiry) && expiry <= now);
  const historicalRecovery = recovery.status === "recovery_succeeded" && recovery.stale === true;
  const currentLimit = reasonMessages[recovery.reason] ||
    (recovery.availability === "login_required" ? reasonMessages.login_required : "当前身份或办理条件需重新核对。");
  const message = historicalRecovery
    ? `此前后续办理已核验完成${recovery.observedAt ? `（核验时间：${formatTime(recovery.observedAt)}）` : ""}，此处保留历史完成证据。${currentLimit}`
    : historicalVerification
    ? "上次核对时已取得原事项完成证据；该次核对已过期，这是一条历史结论。需要了解当前状态时，请重新核对本事项。"
    : reasonMessages[recovery.reason] || (recovery.availability === "login_required" ? reasonMessages.login_required : messages[recovery.status]);
  const childId = typeof recovery.recoveryTaskId === "string" && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(recovery.recoveryTaskId)
    && recovery.recoveryTaskId !== result.task.task_id ? recovery.recoveryTaskId : null;
  return {...recovery, recoveryTaskId:childId,
    label:historicalRecovery ? "此前后续办理已完成" : historicalVerification ? "上次核对已完成（已过期）" : labels[recovery.status], message,
    completed:recovery.status === "recovery_succeeded" || recovery.status === "verified_complete" && !historicalVerification};
}

export function taskPrimaryAction(result) {
  const task = result?.task || {}, recovery = oaRecoveryPresentation(result);
  if (recovery?.recoveryTaskId && recovery.recoveryTaskId !== task.task_id) {
    return {kind:"open_task", taskId:recovery.recoveryTaskId,
      label:recovery.completed ? "查看办理结果" : recovery.recoveryTaskStatus === "waiting_user" ? "继续新办理" : "查看后续办理"};
  }
  if (recovery?.completed) return {kind:"result", label:"查看办理结果"};
  if (task.status === "outcome_unknown") return recovery?.canProbe === false
    ? {kind:"unavailable", label:recovery.availability === "login_required" ? "请先恢复 OA 登录" : "请到 OA 核对"}
    : result.oaPendingRecoveryAvailable !== false && result.businessExecution?.readOnlyQuery === "oa_pending"
      ? {kind:"probe", label:"核对本事项"} : {kind:"unavailable", label:"请到业务系统核对"};
  if (task.status === "succeeded") return {kind:"result", label:"查看办理结果"};
  if (TERMINAL_TASK_STATES.has(task.status)) return {kind:"result", label:"查看处理记录"};
  const interactions = actionableTaskInteractions(result);
  const pending = interactions.filter(item => item.state === "pending" && trustedInteractionUrl(item.presentation?.url));
  if (pending.length === 1) {
    const label = interactionActionLabel(pending[0].type, pending[0].display);
    return {kind:"form", interactionId:pending[0].interactionId, url:trustedInteractionUrl(pending[0].presentation.url),
      label:label === "填写信息" && pending[0].confirmation?.mode === "single" ? "继续填写并确认" : label};
  }
  return {kind:"progress", label:pending.length > 1 ? "查看当前操作" : "查看进度"};
}

export function workLogExpiryMessage(result) {
  const check = result.workLogComparison;
  if (!["expired", "failed"].includes(result.task.status) || check?.profile !== "fill" ||
      check.expired !== true || !check.readOnly || result.task.summary?.batch) return "";
  return "填写卡已过期，本卡未提交。请先核对原日期的已有日志。如原任务仍可恢复，请从原任务核对材料后再操作。";
}

export function oaExpiredPresentation(result, now = Date.now()) {
  const card = result?.oaExpiredInput, batch = result?.task?.summary?.batch;
  if (result?.task?.status !== "expired" || card?.card !== "expired_unsubmitted" ||
      card.scope !== (batch ? "first_item" : "single")) return null;
  const message = batch ? "本批次在第 1 项核对卡过期时停止，原卡未提交。以下仅说明第 1 项。"
    : "原核对卡已过期，本卡未提交。";
  const unknown = {message, outcome:"缺少可核实的后续记录。请先核对 OA，避免重复提交。"};
  const evidence = card.evidence;
  const observed = Date.parse(evidence?.observedAt);
  if (!Number.isFinite(observed)) return unknown;
  const time = new Intl.DateTimeFormat("zh-CN", {year:"numeric", month:"2-digit", day:"2-digit",
    hour:"2-digit", minute:"2-digit", second:"2-digit"}).format(observed);
  if (evidence.status === "verified_in_other_task" && evidence.method === "complete_pending_absence_and_done_identity") {
    return {message, outcome:"本人已在另一任务办完此节点，无需重复提交。",
      basis:"完整待办中已无此项，已办记录与原事项及流程标识一致。", time, timeLabel:"核验时间"};
  }
  const expires = Date.parse(evidence.expiresAt);
  if (["listed", "historical_list"].includes(evidence.status) && evidence.method === "oa.workflow.pending.list" &&
      Number.isFinite(expires) && expires > observed) {
    const stale = evidence.status === "historical_list" || expires <= now;
    return {message, outcome:stale ? "历史清单当时列有此项。清单已过期，当前状态待核对。"
      : "最近一次查询时此项仍在待办清单中。请先查询最新待办，避免重复提交。",
      basis:"完整清单中的事项编号和摘要与原选择一致，未复核流程详情。", time, timeLabel:"清单查询时间"};
  }
  return unknown;
}

export function oaLoginPresentation(result) {
  if (result.plan || result.batch) return null;
  const task = result.task;
  const login = taskInteractions(result).find(item => item.interactionId === task?.current_interaction_id
    && item.type === "credential" && item.display?.systemId === "oa");
  if (!login) return null;
  if (login.state === "pending" && task.status === "waiting_user")
    return {title:"OA 登录", label:"等待你操作", message:"请打开登录页，完成本人 OA 账号的验证。"};
  if (login.state === "processing" && task.status === "waiting_user")
    return {title:"OA 登录", label:"正在验证", message:"正在核对 OA 登录结果。"};
  if (login.state === "expired" && task.status === "expired")
    return {title:"OA 登录", label:"登录卡已过期", message:"可以重新发起 OA 登录。"};
  if (login.state === "completed" && task.status === "succeeded" && !task.current_operation_id)
    return {title:"OA 登录", label:"登录已完成", message:"本人 OA 账号已通过验证。"};
  return null;
}

export function taskResultTitle(result) {
  return result?.businessTitle || result?.task?.title || "业务办理";
}

export function taskCardStatusForInteraction(state, fallback) {
  if (["succeeded", "failed", "partially_succeeded", "outcome_unknown", "canceled"].includes(fallback)) {
    return fallback;
  }
  return (
    {
      pending: "waiting_user",
      processing: "running",
      completed: fallback || "active",
      declined: "canceled",
      expired: "expired",
      failed: "failed",
      superseded: "superseded",
    }[state] || fallback
  );
}

export function taskCardStatusMessage(status, summary = null, detail = null) {
  if (status === "expired" && summary?.preparation?.kind === "oa_pending_prepare" && !summary?.batch) {
    return "原卡片已过期。请查看任务详情并核对 OA 状态，避免重复提交。";
  }
  if (status === 'failed' && summary?.failure?.code === 'ACTION_SOURCE_EXPIRED' && summary?.preparation?.kind === 'oa_pending_query') {
    return '本次查询等待已超过10分钟，请重新发送“查询 OA 待办”获取最新结果。';
  }
  if (summary?.preparation?.state === "pending" && ["active", "running"].includes(status)) {
    if (summary.preparation.kind === "oa_pending_query") {
      return "正在查询最新 OA 待办，请稍候。";
    }
    return `正在为已选的 ${summary.preparation.selectedCount || 1} 项待办准备办理界面，请稍候。`;
  }
  const batch = summary?.batch;
  if (batch && Number.isInteger(batch.totalCount) && batch.totalCount > 0) {
    const done = Number(batch.succeededCount) || 0;
    // The durable counter includes a stopped card even after earlier
    // successes. The current item's recorded state explains that stop.
    const unsuccessful = Number(batch.failedCount) || 0;
    const current = batch.currentItem;
    const known = current && current.ordinal === batch.currentOrdinal;
    const unknown = batch.state === "outcome_unknown" ? 1 : 0;
    const reason = known && !unknown && unsuccessful > 0 &&
      ["expired", "canceled", "superseded"].includes(current.state) ? batchItemStatusLabel(current.state) : "";
    const failed = Math.max(0, unsuccessful - unknown - (reason ? 1 : 0));
    const skipped = Number(batch.skippedCount) || 0;
    const remaining = Math.max(0, batch.totalCount - done - Math.max(unsuccessful, unknown) - skipped);
    if (batch.state === "succeeded") return `批量事项全部完成，共 ${batch.totalCount} 条。`;
    if (["running", "waiting_user"].includes(batch.state)) {
      return `已确认成功 ${done}/${batch.totalCount} 条，待处理 ${remaining} 条。正在处理第 ${batch.currentOrdinal} 条。`;
    }
    const sameBatch = batch.batchId && detail?.batchId === batch.batchId && detail.state === batch.state &&
      detail.totalCount === batch.totalCount && detail.currentOrdinal === batch.currentOrdinal;
    const progress = sameBatch && detail.outcomeText
      ? `共 ${batch.totalCount} 项，${detail.outcomeText}。`
      : `共 ${batch.totalCount} 条，已确认成功 ${done} 条${reason ? "，" + reason + " 1 条" : ""}，失败 ${failed} 条，结果未知 ${unknown} 条，未处理 ${remaining} 条${skipped ? `，已跳过 ${skipped} 条` : ""}。`;
    const title = current?.display?.title;
    const ordinal = current?.ordinal || batch.currentOrdinal;
    const target = ordinal ? `第 ${ordinal} 条${title ? "「" + title + "」" : ""}` : "当前事项";
    if (reason) {
      return `${progress}${target}的卡片${reason}，批次已停止。请先核对原事项。${done ? "不要重复办理已成功项。" : ""}`;
    }
    if (unknown) {
      return `${progress}批次已停止，${target}结果待核对；请先到业务系统核对，核对前不要重复提交。`;
    }
    return `${progress}批次已停止，请查看${target}的处理记录。`;
  }
  const deliveryMessage = taskCardArtifactDeliveryMessage(summary);
  if (deliveryMessage) return deliveryMessage;
  return (
    {
      active: "任务已创建，等待智能体继续处理。",
      waiting_user: "等待填写并确认本次事项。",
      running: "智能体正在执行已确认的操作。",
      succeeded: "任务已经完成。",
      partially_succeeded: "部分事项已完成，批次已停止。请先核对各项进度，不要重复办理已成功项。",
      failed: "任务未能完成，请查看进度了解原因。",
      outcome_unknown: "最终结果未能确认，请先到业务系统核对。",
      canceled: "任务已取消。",
      expired: "原操作已过期，请先核对办理记录和业务系统状态，避免重复提交。",
      superseded: "任务已被更新的可信交互替换。",
    }[status] || "任务状态已更新。"
  );
}

export function taskCardArtifactDeliveryMessage(summary) {
  const aggregate = summary?.artifactDeliveryAggregate;
  if (
    aggregate?.completionMeaning === "cross_endpoint_delivery_reported" &&
    String(aggregate.userMessage || "").trim()
  ) {
    return String(aggregate.userMessage).trim();
  }
  const delivery = summary?.artifactDelivery;
  if (!delivery || typeof delivery !== "object") return null;
  if (
    delivery.completionMeaning !== "endpoint_delivery_reported" ||
    !Number.isInteger(delivery.preparedCount)
  ) {
    return null;
  }
  const message = String(delivery.userMessage || "").trim();
  if (message) return message;
  const prepared = Math.max(0, delivery.preparedCount || 0);
  const attached = Math.max(0, delivery.attachmentSentCount || 0);
  const fallback = Math.max(0, delivery.fallbackLinkSentCount || 0);
  const failed = Math.max(0, delivery.failedCount || 0);
  const parts = [
    `${prepared} 份文件已准备`,
    `${attached} 份已作为附件发送`,
  ];
  if (fallback) parts.push(`${fallback} 份已改发下载链接`);
  if (failed) parts.push(`${failed} 份未能送达`);
  if (delivery.unknownCount) parts.push(`${delivery.unknownCount} 份送达结果未确认，不会自动重发`);
  return `${parts.join("，")}。`;
}

export function displayTaskTitle(value) {
  const title = String(value || "").trim();
  return (
    {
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
      "Prepare OA Weekly-Report Acknowledgement": "OA 周报阅办",
      "Prepare OA Standard-Collaboration Approval": "OA 普通事项审批",
      "Prepare OA Workflow Revoke": "OA 流程撤销",
      "Prepare OA Business Trip Draft": "OA 出差申请草稿",
      "Prepare OA Business Trip Submission": "OA 出差申请提交",
      "Prepare OA Leave Draft": "OA 请假申请草稿",
      "Prepare OA Leave Submission": "OA 请假申请提交",
      "Prepare OA Missed-Punch Draft": "OA 补签申请草稿",
      "Prepare OA Missed-Punch Approval": "OA 补签申请审批",
      "Prepare OA Meeting Creation": "OA 会议创建",
      "Prepare and Deliver One OA Certificate Scan": "OA 证书文件交付",
      "Prepare and Deliver OA Certificate Scans": "OA 证书文件批量交付",
      "Search OA Certificate Scans": "OA 证书查询与下载",
      "导出照明系统 CSV 报告": "照明系统报告导出",
      "Prepare Taihua Work Log": "工作日志提交",
    }[title] ||
    title ||
    "AgentBridge 任务"
  );
}

export function skillProfileLabel(profile, mode) {
  if (mode === "text" && ["fill", "single", "batch"].includes(profile)) return "文字处理 · " + profile;
  return ({use: "使用", review: "总结与复核", track: "进展追踪", search: "相似案例检索",
    preview: "草稿预览", fill: "准备填写", single: "单项办理", batch: "批量办理"})[profile] || profile || "";
}

export function taskPlanProgress(plan) {
  const steps = Array.isArray(plan?.steps) ? plan.steps : [];
  const completed = steps.filter((step) =>
    ["succeeded", "skipped"].includes(step.state),
  ).length;
  const current = steps.find((step) => step.stepKey === plan.currentStepKey);
  const suffix = current ? ` · ${current.title || current.stepKey}` : "";
  return `${completed}/${steps.length} 步${suffix}`;
}

export function taskPlanFailurePresentation(plan) {
  if (plan?.terminalReason !== "PLAN_SOURCE_INCOMPLETE") return null;
  const sources = plan.resultProjection?.result?.source_summaries || [];
  const incomplete = sources.filter(source => source.status !== "complete");
  const names = { done: "OA 已办", sent: "OA 已发" };
  const detail = incomplete.map(source => {
    const coverage = source.coverage || {};
    const total = Number.isInteger(coverage.sourceQueryTotal)
      ? ` / 筛选命中 ${coverage.sourceQueryTotal} 条` : "";
    return `${names[source.collection] || source.collection}：已读 ${source.scanned_count ?? 0} 条${total}`;
  }).join("；");
  return {
    label: "已安全停止",
    message: `${detail ? `${detail}。` : ""}来源未完整覆盖请求范围，未进入业务写入。`,
  };
}

export function formatBytes(value) {
  const size = Number(value || 0);
  if (!Number.isFinite(size) || size <= 0) return "未知大小";
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

export function interactionLabel(type) {
  return (
    {
      credential: "需要完成安全登录",
      business_input: "需要补充业务信息",
      execution_authorization: "需要核对并确认",
    }[type] || "需要用户处理"
  );
}

export function interactionActionLabel(type, display) {
  if (type === "credential" && display?.systemId === "oa") return "打开 OA 登录页";
  if (type === "business_input") {
    const view = display?.businessView;
    const labels = {
      "taihua.work_log.create": ["work_log", "填写工作日志"],
      "oa.meeting_room.application.create": ["meeting_room", "选择会议室"],
      "oa.meeting.create": ["meeting_room", "安排会议"],
      "oa.meeting_room.application.cancel": ["form", "核对撤销申请"],
      "oa.workflow.revoke": ["form", "核对流程撤销"],
      "oa.business_trip.save_draft": ["form", "填写出差草稿"],
      "oa.business_trip.submit": ["form", "填写出差申请"],
      "oa.leave.save_draft": ["form", "填写请假草稿"],
      "oa.leave.submit": ["form", "填写请假申请"],
      "oa.missed_punch.save_draft": ["form", "填写补签草稿"],
      "smartlight.alarm.remark.update": ["form", "编辑告警备注"],
      "oa.missed_punch.approval": ["approval", "核对补签材料"],
      "oa.efficiency_data.approval": ["approval", "核对效能数据"],
      "oa.travel_expense.approval": ["approval", "核对差旅报销"],
      "oa.business_trip.approval": ["approval", "核对出差材料"],
      "oa.business_settlement.approval": ["approval", "核对业务结算单"],
      "oa.labor_contract_renewal.approval": ["approval", "核对合同续签"],
      "oa.intellectual_property_declaration.approval": ["approval", "核对知识产权材料"],
      "oa.meeting.reply": ["form", "核对会议邀请"],
      "oa.intellectual_property_reward.acknowledgement": ["approval", "核对知识产权奖励并阅办"],
      "oa.overtime.approval": ["approval", "核对加班材料"],
      "oa.leave.approval": ["approval", "核对请假材料"],
      "oa.annual_leave_quota.approval": ["approval", "核对年假剩余额度处理"],
      "oa.product_initiation.approval": ["approval", "核对产品立项"],
      "oa.research_project.approval": ["approval", "核对研发项目立项"],
      "oa.config_library.approval": ["approval", "核对配置库申请"],
      "oa.resignation.approval": ["approval", "核对离职材料"],
      "oa.work_handover.approval": ["approval", "核对交接材料"],
      "oa.flight_application.approval": ["approval", "核对乘机申请"],
      "oa.standard_collaboration.approval": ["approval", "核对协同事项"],
      "oa.attendance_confirmation": ["approval", "核对月度考勤"],
      "oa.quarterly_performance.acknowledgement": ["approval", "核对季度绩效"],
      "oa.weekly_report.acknowledgement": ["approval", "核对周报"],
    };
    const known = Object.hasOwn(labels, view?.profileId) ? labels[view.profileId] : null;
    if (view?.schemaVersion === "agentbridge.business-view.v1" && view.profileVersion === "1" &&
        known && view.viewKind === known[0]) return known[1];
  }
  return (
    {
      credential: "安全登录",
      business_input: "填写信息",
      execution_authorization: "核对并确认",
    }[type] || "继续处理"
  );
}

export function endpointType(type) {
  return (
    {
      telegram: "Telegram",
      "openclaw-weixin": "微信",
      web: "网页",
    }[type] || type
  );
}

export function escapeClass(value) {
  return String(value || "").replace(/[^a-z0-9_-]/gi, "");
}

export function formatTime(value) {
  if (!value) return "—";
  const parsed = parseTimestampMilliseconds(value);
  if (!Number.isFinite(parsed)) return String(value);
  const date = new Date(parsed);
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
}

export function parseTimestampMilliseconds(value) {
  const text = String(value ?? "").trim();
  if (!text) return Number.NaN;
  if (/^\d{10,13}$/.test(text)) {
    const numeric = Number(text);
    return numeric < 100_000_000_000 ? numeric * 1_000 : numeric;
  }
  const milliseconds = Date.parse(text);
  // Central timestamps retain microseconds. Dropping that precision can place
  // a task card before the user message created just before it after refresh.
  const fraction = text.match(/T\d{2}:\d{2}:\d{2}\.(\d{4,})(?:Z|[+-]\d{2}:?\d{2})$/);
  return milliseconds + (fraction ? Number(`0.${fraction[1].slice(3)}`) : 0);
}

export function statusLabel(status) {
  return (
    {
      active: "进行中",
      validated: "已校验",
      queued: "等待执行",
      pending: "待处理",
      waiting_user: "等待确认",
      running: "执行中",
      succeeded: "已完成",
      skipped: "已跳过",
      partially_succeeded: "部分成功",
      failed: "失败",
      outcome_unknown: "结果待核对",
      canceled: "已取消",
      expired: "已过期",
      superseded: "已被替换",
    }[status] || status
  );
}

export function eventLabel(type) {
  return (
    {
      "task.created": "任务已创建",
      "task.prepare.delivery": "智能体接续状态已更新",
      "task.operation.linked": "操作已关联",
      "task.operation.requires_user_action": "操作等待用户处理",
      "task.interaction.waiting": "等待用户处理",
      "task.interaction.completed": "可信交互已完成",
      "task.interaction.expired": "可信交互已过期",
      "task.interaction.failed": "可信交互失败",
      "task.interaction.superseded": "可信交互已更新",
      "task.operation.running": "操作执行中",
      "task.business.progress": "业务办理阶段已更新",
      "task.analysis.progress": "正在核验并分析本人日报",
      "task.operation.succeeded": "操作成功",
      "task.operation.failed": "操作失败",
      "task.failed": "任务失败",
      "task.operation.outcome_unknown": "操作结果待核对",
      "task.canceled": "任务已取消",
      "task.oa_recovery.assessed": "已只读核对原事项",
      "task.oa_recovery.verified_complete": "原事项办理完成已核实",
      "task.oa_recovery.child_created": "已创建新的办理任务",
      "task.oa_recovery.permit_issued": "新办理任务已关联原事项",
      "task.oa_recovery.prepare_requested": "已确认重新核对材料",
      "batch.created": "批量任务已创建",
      "batch.candidates.frozen": "候选事项已冻结",
      "batch.item.started": "开始处理当前事项",
      "batch.item.succeeded": "当前事项已完成",
      "batch.item.failed": "当前事项失败",
      "batch.item.outcome_unknown": "当前事项结果待核对",
      "batch.completed": "批量任务已结束",
      "plan.proposed": "跨系统计划已提出",
      "plan.validated": "跨系统计划已校验",
      "plan.started": "跨系统计划已启动",
      "plan.step.started": "计划步骤已开始",
      "plan.step.succeeded": "计划步骤已完成",
      "plan.result.ready": "组合任务结果已生成",
      "plan.step.resumed": "计划步骤已恢复",
      "plan.step.recovered": "重启后已恢复计划步骤",
      "plan.step.waiting": "计划正在等待用户",
      "plan.authorization.waiting": "计划正在等待执行授权",
      "plan.step.failed": "计划步骤失败",
      "plan.outcome_unknown": "计划结果待核对",
      "plan.completed": "跨系统计划已完成",
      "plan.canceled": "跨系统计划已取消",
      "task.artifact.ready": "任务文件已就绪",
      "task.artifact.delivery": "文件投递结果已回报",
      "task.artifact.refreshed": "文件下载已重新生成",
      "task.completed": "任务已完成",
    }[type] || type.replaceAll(".", " / ")
  );
}

export function textHash(value) {
  let hash = 2166136261;
  for (const character of String(value || "")) {
    hash ^= character.codePointAt(0);
    hash = Math.imul(hash, 16777619);
  }
  return (hash >>> 0).toString(16);
}

export function historyMessageKey(message, index) {
  if (message.id) return `history:${message.id}`;
  return [
    "history",
    message.role,
    message.timestamp || index,
    textHash(message.text),
  ].join(":");
}

export function createResultView({ document, state, reissueArtifact, openTask, now = () => Date.now(), timers = globalThis }) {
  const artifactTimers = new WeakMap();
  const archivedQueries = new WeakMap();
  const historyGroups = new Map();
  let historyTimelineKeys = new WeakMap();
  let historyRestores = [];
  const descendants = root => [root, ...[...(root?.children || [])].flatMap(descendants)];
  const hasClass = (node, name) => String(node?.className || "").split(" ").includes(name);
  const findClass = (root, name) => descendants(root).find(node => hasClass(node, name));
  const buttons = root => descendants(root).filter(node => String(node?.tagName || node?.tag).toLowerCase() === "button");

  function resetHistoryGroups() {
    historyRestores = [];
    for (const view of historyGroups.values()) {
      const original = historyTimelineKeys.get(view.anchor);
      if (original && view.anchor.dataset.timelineKey === original.groupKey) view.anchor.dataset.timelineKey = original.taskKey;
      delete view.anchor.dataset.timelineAliases; delete view.anchor.dataset.oaHistoryGroupCount;
      view.root.remove(); view.rows.clear();
    }
    historyGroups.clear(); historyTimelineKeys = new WeakMap();
  }

  // Runs synchronously after the timeline DOM is reconciled. Reparenting a
  // report can otherwise drop keyboard focus before its replacement is mounted.
  function restoreHistoryCardState(container) {
    const restores = historyRestores; historyRestores = [];
    for (const {anchor, scroll, focus, originalFocus} of restores) {
      if (!container.contains(anchor)) continue;
      const targetScroll = findClass(anchor, "oa-history-scroll");
      if (scroll && targetScroll) {
        targetScroll.scrollTop = scroll.top; targetScroll.scrollLeft = scroll.left;
      }
      if (!focus) continue;
      const active = document.activeElement;
      if (active && active !== document.body && active !== originalFocus && container.contains(active)) continue;
      const available = node => {
        if (!node || node.disabled || !container.contains(node)) return false;
        for (let parent = node; parent && parent !== container; parent = parent.parentNode) if (parent.hidden) return false;
        return true;
      };
      const target = [focus.node, focus.fallback, targetScroll, buttons(findClass(anchor, "application-card-actions"))[0]].find(available);
      target?.focus?.({preventScroll:true});
    }
  }

  function groupHistoryCards(nodes) {
    historyRestores = [];
    const groups = new Map(), output = [];
    for (const card of nodes) {
      const original = historyTimelineKeys.get(card);
      if (original && card.dataset.timelineKey === original.groupKey) card.dataset.timelineKey = original.taskKey;
      historyTimelineKeys.delete(card); delete card.dataset.timelineAliases;
      const query = card.dataset.oaHistoryQueryId, scope = card.dataset.oaHistoryScope;
      if (!query || !scope) {
        delete card.dataset.oaHistoryGroupCount;
        output.push(card); continue;
      }
      const key = JSON.stringify(["oa-history", scope, query]);
      const group = groups.get(key);
      if (group && card.dataset.oaHistoryFoldable === "true") {
        group.cards.push(card);
        delete card.dataset.oaHistoryGroupCount;
      } else {
        output.push(card);
        // Keep a mixed task, failed step, interaction or artifact fully visible.
        // Only the server's explicitly reviewed read-only continuations fold.
        if (!group) groups.set(key, {key, anchor:card, cards:[card]});
        else delete card.dataset.oaHistoryGroupCount;
      }
    }
    for (const {key, anchor, cards} of groups.values()) {
      let view = historyGroups.get(key);
      const originalFocus = document.activeElement;
      const focusedCard = cards.find(card => card !== anchor && !output.includes(card) && card.contains?.(originalFocus));
      const source = focusedCard || (view?.anchor !== anchor ? view?.anchor : null);
      const sourceScroll = source && findClass(source, "oa-history-scroll");
      const scroll = sourceScroll ? {top:Number(sourceScroll.scrollTop) || 0, left:Number(sourceScroll.scrollLeft) || 0} : null;
      const focusedStep = view?.root.contains(originalFocus) ? originalFocus : null;
      if (!view) {
        const root = document.createElement("details"), summary = document.createElement("summary");
        const list = document.createElement("ol");
        root.className = "oa-history-steps"; root.open = state.queryGroupOpen.get(key) === true;
        root.addEventListener("toggle", () => state.queryGroupOpen.set(key, root.open));
        root.append(summary, list);
        view = {key, root, summary, list, rows:new Map()}; historyGroups.set(key, view);
      }
      const groupKey = `oa-history:${encodeURIComponent(anchor.dataset.oaHistoryScope)}:${encodeURIComponent(anchor.dataset.oaHistoryQueryId)}`;
      const aliases = cards.map(card => card.dataset.timelineKey).filter(Boolean);
      historyTimelineKeys.set(anchor, {taskKey:anchor.dataset.timelineKey, groupKey});
      anchor.dataset.timelineKey = groupKey; anchor.dataset.timelineAliases = JSON.stringify(aliases);
      anchor.dataset.oaHistoryGroupCount = String(cards.length);
      view.root.hidden = cards.length < 2;
      view.summary.textContent = `查询过程（${cards.length} 步）`;
      const rows = cards.map((card, index) => {
        const id = card.dataset.taskId;
        let row = view.rows.get(id);
        if (!row) {
          const root = document.createElement("li"), button = document.createElement("button");
          button.type = "button"; button.className = "text-command";
          button.addEventListener("click", () => openTask?.(id));
          root.append(button); row = {root, button}; view.rows.set(id, row);
        }
        row.button.textContent = `步骤 ${index + 1} · ${statusLabel(card.dataset.queryStatus)} · 查看详情`;
        row.button.disabled = typeof openTask !== "function";
        return row.root;
      });
      const retained = new Set(cards.map(card => card.dataset.taskId));
      for (const id of view.rows.keys()) if (!retained.has(id)) view.rows.delete(id);
      reconcileChildren(view.list, rows);
      let focus = focusedStep ? {node:focusedStep, fallback:view.summary} : null;
      if (focusedCard && !focusedStep) {
        const navigation = findClass(focusedCard, "oa-history-navigation");
        const buttonIndex = navigation ? buttons(navigation).indexOf(originalFocus) : -1;
        const targetNavigation = findClass(anchor, "oa-history-navigation");
        const target = buttonIndex >= 0 && targetNavigation ? buttons(targetNavigation)[buttonIndex]
          : sourceScroll?.contains(originalFocus) ? findClass(anchor, "oa-history-scroll") : null;
        const step = view.rows.get(focusedCard.dataset.taskId)?.button;
        if (!target) { view.root.open = true; state.queryGroupOpen.set(key, true); }
        focus = {node:target || step, fallback:view.summary};
      }
      if (view.root.parentNode !== anchor) anchor.append(view.root);
      view.anchor = anchor;
      if (scroll || focus) historyRestores.push({anchor, scroll, focus, originalFocus});
    }
    for (const [key, view] of historyGroups) if (!groups.has(key)) { view.root.remove(); historyGroups.delete(key); }
    return output;
  }
  function renderMarkdown(element, value) {
    const source = String(value ?? "");
    // Keep content readable if a static dependency failed to load.
    element.textContent = source;
    element.classList.remove("markdown-body");
    if (!globalThis.marked?.parse || !globalThis.DOMPurify?.sanitize) return;
    try {
      const html = globalThis.marked.parse(source, { gfm: true, breaks: true, async: false });
      element.innerHTML = globalThis.DOMPurify.sanitize(html, {
        ALLOWED_TAGS: ["p", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6",
          "strong", "em", "del", "blockquote", "ul", "ol", "li", "pre", "code",
          "a", "table", "thead", "tbody", "tr", "th", "td", "input"],
        ALLOWED_ATTR: ["href", "title", "start", "align", "type", "checked", "disabled"],
        ALLOW_DATA_ATTR: false,
        ALLOW_ARIA_ATTR: false,
      });
      element.classList.add("markdown-body");
      element.querySelectorAll("a").forEach((link) => {
        const href = link.getAttribute("href");
        // Do not turn generated links into local API actions or custom protocols.
        if (!href || !/^(https?:\/\/|mailto:)/i.test(href)) {
          link.removeAttribute("href");
        } else {
          link.target = "_blank";
          link.rel = "noopener noreferrer";
        }
      });
      element.querySelectorAll("input").forEach((input) => {
        if (input.type !== "checkbox") input.remove();
        else input.disabled = true;
      });
      element.querySelectorAll("table").forEach((table) => {
        const wrapper = document.createElement("div");
        wrapper.className = "markdown-table-scroll";
        wrapper.tabIndex = 0;
        wrapper.setAttribute("role", "region");
        wrapper.setAttribute("aria-label", "结果表格，可横向滚动");
        table.replaceWith(wrapper);
        wrapper.append(table);
      });
    } catch {
      element.classList.remove("markdown-body");
      element.textContent = source;
    }
  }

  function groupQueryCards(nodes) {
    nodes = groupHistoryCards(nodes);
    const output = [];
    const groups = new Map();
    const newest = new Map();
    for (const node of nodes) if (node.dataset.oaQueryScope) newest.set(node.dataset.oaQueryScope, node);
    let userBoundary = "";
    for (const node of nodes) {
      if (node.dataset.messageRole === "user") {
        userBoundary = node.dataset.timelineKey;
      }
      const scope = node.dataset.queryScope;
      const turn = node.dataset.queryTurn || (userBoundary && `legacy:${userBoundary}`);
      if (!scope || !turn) {
        if (node.dataset.oaArchiveable === "true" && newest.get(node.dataset.oaQueryScope) !== node) {
          let details = archivedQueries.get(node);
          if (!details) {
            details = document.createElement("details"); details.className = "oa-query-history";
            const summary = document.createElement("summary"); summary.textContent = "历史待办查询 · 选择窗口已到期（展开查看结果）";
            details.append(summary, node); archivedQueries.set(node, details);
          }
          details.dataset.timelineKey = node.dataset.timelineKey;
          if (node.parentNode && node.parentNode !== details) details.append(node);
          output.push(details);
        } else output.push(node);
        continue;
      }
      const key = JSON.stringify([scope, turn]);
      let group = groups.get(key);
      if (!group) {
        group = { key, cards: [], element: document.createElement("article") };
        groups.set(key, group);
        output.push(group.element);
      }
      group.cards.push(node);
    }
    for (const { key, cards, element } of groups.values()) {
      element.className = "message assistant application-card query-group";
      element.dataset.timelineKey = cards[0].dataset.timelineKey;
      const header = document.createElement("div");
      header.className = "application-card-header";
      const title = document.createElement("strong");
      title.className = "application-card-title";
      title.textContent = "数据库查询过程";
      const status = document.createElement("span");
      status.className = "application-card-status";
      const states = cards.map(card => card.dataset.queryStatus);
      const pending = states.filter(value => ["active", "running", "waiting_user"].includes(value)).length;
      const failed = states.filter(value => !["succeeded", "active", "running", "waiting_user"].includes(value)).length;
      status.textContent = failed ? `${failed} 个步骤需关注` : pending ? "查询中" : "查询步骤已结束";
      if (failed) status.classList.add("failed");
      header.append(title, status);
      const details = document.createElement("details");
      details.className = "query-group-details";
      details.open = state.queryGroupOpen.get(key) === true;
      details.addEventListener("toggle", () => state.queryGroupOpen.set(key, details.open));
      const summary = document.createElement("summary");
      summary.textContent = `查看查询步骤（${cards.length}）`;
      details.append(summary, ...cards);
      element.append(header);
      if (failed) {
        const warning = document.createElement("p");
        warning.className = "application-card-copy";
        warning.textContent = "部分步骤失败、取消或结果待核对，请展开查看具体状态。";
        element.append(warning);
      }
      element.append(details);
    }
    return output;
  }

  function renderTaskPlan(plan) {
    const section = document.createElement("section");
    section.className = "task-plan";
    const header = document.createElement("div");
    header.className = "task-plan-header";
    const title = document.createElement("strong");
    title.textContent = "跨系统任务计划";
    const progress = document.createElement("span");
    progress.textContent = taskPlanProgress(plan);
    header.append(title, progress);
    section.append(header);
    const failure = taskPlanFailurePresentation(plan);
    if (failure) {
      const notice = document.createElement("p");
      notice.className = "task-plan-result";
      notice.textContent = `${failure.label}：${failure.message}`;
      section.append(notice);
    }

    const steps = document.createElement("ol");
    steps.className = "task-plan-steps";
    (plan.steps || []).forEach((step) => {
      const item = document.createElement("li");
      item.className = `task-plan-step ${escapeClass(step.state)}`;
      const marker = document.createElement("span");
      marker.className = "task-plan-marker";
      marker.textContent = String(Number(step.ordinal || 0));
      const copy = document.createElement("span");
      const name = document.createElement("strong");
      name.textContent = step.title || step.capabilityName || step.transformName;
      const meta = document.createElement("small");
      meta.textContent = `${step.systemId} · ${statusLabel(step.state)}`;
      copy.append(name, meta);
      item.append(marker, copy);
      steps.append(item);
    });
    section.append(steps);
    if (plan.resultProjection) {
      section.append(renderTaskPlanResult(plan.resultProjection));
    }
    return section;
  }

  function renderTaskPlanResult(projection) {
    const result = projection?.result || {};
    const panel = document.createElement("div");
    panel.className = "task-plan-result";
    const heading = document.createElement("strong");
    heading.textContent = projection?.kind === "private_draft"
      ? "可核对草稿"
      : "来源核对结果";
    panel.append(heading);
    if (typeof result.draft === "string" && result.draft.trim()) {
      const draft = document.createElement("div");
      renderMarkdown(draft, result.draft.trim());
      panel.append(draft);
    }
    const summary = document.createElement("p");
    const included = Number(result.included_count ?? result.item_count ?? 0);
    const excluded = Number(result.excluded_count ?? result.duplicate_count ?? 0);
    const coverage = result.coverage?.status || "unknown";
    summary.textContent = `采用 ${included} 项 · 排除 ${excluded} 项 · 来源${coverage === "complete" ? "完整" : "不完整"}`;
    panel.append(summary);
    return panel;
  }

  function appendArtifactList(
    container,
    artifacts,
    { compact = false, taskId = null } = {},
  ) {
    if (artifactTimers.has(container)) {
      timers.clearTimeout(artifactTimers.get(container));
      artifactTimers.delete(container);
    }
    const items = Array.isArray(artifacts) ? artifacts : [];
    if (!items.length) return;
    const section = document.createElement("section");
    section.className = `task-artifacts${compact ? " compact" : ""}`;
    const heading = document.createElement("strong");
    heading.className = "task-artifacts-heading";
    heading.textContent = "任务文件";
    section.append(heading);
    const updates = [];
    const deadlines = [];
    items.forEach((artifact) => {
      const row = document.createElement("div");
      row.className = "task-artifact";
      const copy = document.createElement("div");
      copy.className = "task-artifact-copy";
      const name = document.createElement("span");
      name.className = "task-artifact-name";
      name.textContent = artifact.filename || "未命名文件";
      const meta = document.createElement("span");
      meta.className = "task-artifact-meta";
      copy.append(name, meta);
      row.append(copy);
      const csv = artifact.artifact_type === "database_csv";
      const entryExpiry = Date.parse(artifact.expires_at || "");
      const reportExpiry = Date.parse(artifact.report_expires_at || "");
      if (Number.isFinite(entryExpiry)) deadlines.push(entryExpiry);
      if (csv && Number.isFinite(reportExpiry)) deadlines.push(reportExpiry);
      let control = null;
      let lastPresentation = null;
      const update = () => {
        const reportExpired = csv && Number.isFinite(reportExpiry) && reportExpiry <= now();
        const reportUnavailable = csv && artifact.report_state === "unavailable";
        const entryExpired = artifact.state === "expired" ||
          (Number.isFinite(entryExpiry) && entryExpiry <= now());
        const ready = artifact.state === "ready" && !entryExpired && !reportExpired && !reportUnavailable;
        const presentation = `${ready}:${entryExpired}:${reportExpired}:${reportUnavailable}`;
        if (presentation === lastPresentation) return;
        lastPresentation = presentation;
        control?.remove();
        if (reportExpired) meta.textContent = "原报告保留期已结束，请重新查询导出。";
        else if (reportUnavailable) meta.textContent = "原报告当前不可用，请检查权限或重新查询导出。";
        else if (csv && Number.isFinite(reportExpiry)) meta.textContent = ready
          ? `${formatBytes(artifact.byte_size)} · 原报告保留至 ${formatTime(artifact.report_expires_at)} · 下载入口有效至 ${formatTime(artifact.expires_at)}`
          : `下载入口${entryExpired ? "已过期" : "暂不可用"} · 原报告保留至 ${formatTime(artifact.report_expires_at)}`;
        else meta.textContent = ready
          ? `${formatBytes(artifact.byte_size)} · 下载入口有效至 ${formatTime(artifact.expires_at)}`
          : entryExpired ? "下载入口已过期，文件记录仍保留。" : "下载入口暂不可用。";
        const validUrl = typeof artifact.download_url === "string" &&
          (csv
            ? /^\/api\/database\/reports\/[a-z][a-z0-9_-]{0,63}\/[0-9a-f]{32}\/download(?:\?artifact_id=[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})?$/.test(artifact.download_url)
            : /^https:\/\//.test(artifact.download_url));
        if (ready && validUrl) {
          const download = document.createElement("a");
          download.className = "secondary task-artifact-download";
          download.href = artifact.download_url;
          download.target = "_blank";
          download.rel = "noopener";
          download.textContent = "下载";
          control = download;
          row.append(control);
          return;
        }
        const actions = document.createElement("div");
        actions.className = "task-artifact-actions";
        const state = document.createElement("span");
        state.className = "task-artifact-expired";
        state.textContent = reportExpired ? "报告已过期" : reportUnavailable ? "原报告不可用"
          : entryExpired ? "入口已过期" : "暂不可用";
        actions.append(state);
        const renewableCsv = csv && artifact.can_reissue === true && !reportExpired && !reportUnavailable &&
          Number.isFinite(reportExpiry) && reportExpiry > now();
        if ((renewableCsv || ["certificate_scan", "smartlight_report"].includes(artifact.artifact_type)) &&
            taskId && artifact.artifact_id) {
          const reissue = document.createElement("button");
          reissue.type = "button";
          reissue.className = "secondary task-artifact-reissue";
          reissue.textContent = csv ? "续取原报告下载" : "重新生成下载";
          reissue.addEventListener("click", () =>
            reissueArtifact(taskId, artifact.artifact_id, reissue),
          );
          actions.append(reissue);
        }
        control = actions;
        row.append(control);
      };
      update();
      updates.push(update);
      section.append(row);
    });
    container.append(section);
    const schedule = () => {
      const future = deadlines.filter(deadline => deadline > now());
      if (!future.length) { artifactTimers.delete(container); return; }
      const timer = timers.setTimeout(() => {
        artifactTimers.delete(container);
        if (container.isConnected === false) return;
        updates.forEach(update => update());
        schedule();
      }, Math.min(2147483647, Math.max(1, Math.min(...future) - now() + 1)));
      timer?.unref?.();
      artifactTimers.set(container, timer);
    };
    schedule();
  }

  return { renderMarkdown, groupQueryCards, restoreHistoryCardState, resetHistoryGroups, renderTaskPlan, renderTaskPlanResult, appendArtifactList };
}
