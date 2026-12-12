import { createAgentBridgeProxyTools } from './proxy-tools.js';
import { extractToolPayload } from './mcp-client.js';
import { isCurrentOwnOaPendingQuery } from './pending-intent.js';
import { isLoginRequiredPayload } from './read-continuation.js';
import { normalizeTrustedResultView, resultViewPresentation } from './result-view.js';

const toolName = 'oa_workflow_pending_list';
const unconfirmed = { text: '本次未能确认 OA 待办结果，请在原任务查看登录或查询状态。' };
const populated = value => Array.isArray(value) ? value.length > 0 : Boolean(value);

function matchesOrigin(data, evidence) {
  // The operation envelope omits identity and capability. The authenticated
  // host task and the fixed tool provide them; echoed claims must still match.
  const expected = { taskId: evidence.taskId, userSubject: evidence.endpoint.userSubject,
    capability: 'oa.workflow.pending.list', capabilityEffect: 'read' };
  return data && typeof data === 'object' && !Array.isArray(data) &&
    Object.entries(expected).every(([key, value]) => !Object.hasOwn(data, key) || data[key] === value);
}

function confirmedList(data, evidence) {
  if (!matchesOrigin(data, evidence) || data.status !== 'succeeded' || data.error || data.interaction ||
      data.nextAction || typeof data.operationId !== 'string' || !data.operationId.trim()) return null;
  const receipt = data.taskObservation, list = data.result;
  if (receipt?.schemaVersion !== 'agentbridge.task-observation.v1' || receipt.taskId !== evidence.taskId ||
      receipt.taskStatus !== 'succeeded' || !Number.isSafeInteger(receipt.taskVersion) || receipt.taskVersion < 1 ||
      !Array.isArray(receipt.operationIds) || receipt.operationIds.length !== 1 ||
      receipt.operationIds[0] !== data.operationId ||
      !Array.isArray(receipt.interactionIds) || receipt.interactionIds.length !== 0 ||
      list?.collection !== 'pending' || !Array.isArray(list.items) || list.count !== list.items.length) return null;
  return list;
}

// Only a new, plain user message. A quote, forwarded message, attachment or
// combined dispatch can change the intent even when its caption matches.
export function pendingMessage(text, event, context) {
  return isCurrentOwnOaPendingQuery(text) && plainMessage(event, context);
}

export function plainMessage(event, context) {
  return ![event, event.metadata, context].some(value =>
    [value?.replyToId, value?.replyToIdFull, value?.replyToBody, value?.forwardFrom,
      value?.forwardOrigin, value?.isForwarded, value?.mediaPath, value?.mediaPaths,
      value?.mediaUrl, value?.mediaUrls, value?.attachments, value?.mediaType].some(populated));
}

export function pendingDispatch(input, sourceId, text) {
  return isCurrentOwnOaPendingQuery(text) && plainDispatch(input, sourceId, text);
}

export function plainDispatch(input, sourceId, text) {
  return [input.MessageSid, input.MessageSidFull, input.MessageSidFirst, input.MessageSidLast]
      .every(id => id == null || String(id) === String(sourceId)) &&
    [input.RawBody, input.BodyForCommands].every(body => body == null || body === text) &&
    ![input.ReplyToId, input.ReplyToIdFull, input.ReplyToBody, input.ForwardedFrom,
      input.MediaPath, input.MediaPaths, input.MediaUrl, input.MediaUrls, input.MediaType,
      input.MediaTypes, input.Attachments, input.IsForwarded, input.ForwardedFromId].some(populated);
}

// No caller-supplied tool/args. Use the same routed catalog, current grants,
// host task, coordinator lease and result issuer as an ordinary pending read.
export async function pendingReply({ router, coordinator, source, callId, signal, current }) {
  const { sessionKey, route } = source;
  const context = { sessionKey, runId: callId, messageChannel: 'telegram',
    agentAccountId: route.accountId, requesterSenderId: route.to,
    deliveryContext: { ...route, channel: 'telegram' } };
  let evidence, issuance, trusted;
  const tools = createAgentBridgeProxyTools({
    context, identityRouter: router, serverName: coordinator.config.mcpServerName,
    privatePendingGuard: (original, result) => {
      if (!current()) return false;
      if (result) return evidence === original && Boolean(confirmedList(extractToolPayload(result), original));
      evidence = original;
      return true;
    },
    skillTrialResolver: key => coordinator.skillTrialForSession(key),
    trustedResultContextFactory: request => (issuance = coordinator.createTrustedResultContext(request)),
    trustedResultHandler: async event => {
      // Keep the signed view in memory for a single checked native send. It
      // must not enter model output, the local journal or a second send path.
      if (!current() || !evidence || !issuance?.isCurrent()) return null;
      if (event.trustedResultView?.issuance === issuance) trusted = event.trustedResultView;
      return event.result;
    },
  });
  const tool = tools.find(t => t.name === toolName);
  if (!tool || !current()) return unconfirmed;
  const result = await tool.execute(callId, { idempotency_key: callId }, signal);
  if (result === null || !current() || !issuance?.isCurrent()) return null;
  if (!evidence || result?.isError ||
      result?.details?.agentbridgeTaskId !== evidence.taskId) return unconfirmed;
  const data = extractToolPayload(result);
  if (!matchesOrigin(data, evidence)) return unconfirmed;
  if (isLoginRequiredPayload(data) || data.status === 'requires_user_action') {
    // The usual login continuation owns its credential card. Do not synthesize
    // a link or deliver an unrelated interaction from the same session.
    await coordinator.captureNativeToolResult({ toolCallId: callId, toolName, params: {}, result }, context);
    const credentials = [...coordinator.records.values()].filter(record =>
      record.sessionKey === sessionKey && record.taskId === evidence.taskId &&
      !record.delivered && record.interaction.type === 'credential').map(record => record.interaction);
    if (credentials.length === 1 && current() && issuance.isCurrent()) {
      await coordinator.deliverNativeInteractionCards(sessionKey, credentials);
    }
    return unconfirmed;
  }
  const list = confirmedList(data, evidence);
  if (!list) return unconfirmed;
  const count = list.items.length;
  const complete = list.coverage?.status === 'complete' && (list.coverage.hasMore ?? false) === false &&
    [list.matched_count, list.coverage.matchedCount].every(value => value == null || value === count);
  const text = !complete ? `本次读到 ${count} 项 OA 待办，结果尚不完整。`
    : count ? `本次查到 ${count} 项 OA 待办。` : '当前没有 OA 待办。';
  const view = count && trusted && normalizeTrustedResultView(trusted.view, {
    sourceTaskId: evidence.taskId, endpointId: evidence.originEndpointId,
    allowedOrigins: coordinator.config.allowedCardOrigins, now: coordinator.now(),
  });
  return { text, taskId: evidence.taskId, current: issuance.isCurrent,
    presentation: view ? resultViewPresentation([view], 'telegram', coordinator.now()) : null };
}
