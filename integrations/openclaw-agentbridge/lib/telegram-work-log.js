import { hostContextMeta } from './host-contract.js';
import { buildPresentation, normalizeInteraction } from './interaction.js';

// The host only prefilters short, dated plain-text form requests. Central owns
// grammar, date/hour validation, matching, grants and the no-replay decision.
export function workLogMessage(text) {
  if (typeof text !== 'string' || text.length > 160 || !text.includes('工作日志')) return false;
  const normalized = text.normalize('NFKC').replaceAll(' ', '');
  return /[0-9]{4}(?:年[0-9]{1,2}月[0-9]{1,2}日|-[0-9]{2}-[0-9]{2})/u.test(normalized) &&
    /填写卡|工作日志(?:原卡|填报|填写)/u.test(normalized);
}

export const unavailable = '暂时无法核实原工作日志填写卡，请回到原任务核对。本次没有新建或提交。';
const stopped = new Map([
  ['ambiguous', '找到多个匹配的工作日志任务，请在工作台选择原任务。'],
  ['unknown', '原工作日志任务的执行结果未知，请先核对原任务。'],
  ['changed', '原工作日志任务或填写卡已变化，请在工作台核对。'],
  ['expired', '原工作日志填写卡已过期，请回到原任务核对。'],
  ['not_found', '没有找到匹配的工作日志填写卡，请核对日期和原会话。'],
]);

export async function workLogReply({ source, text, client, coordinator, current, signal }) {
  const scope = { agent_host: 'openclaw', endpoint_key: source.endpointKey };
  const options = { signal, meta: hostContextMeta() };
  const decision = await client.callTool('agentbridge_host_task_continuation_resolve',
    { ...scope, work_log_request: text }, options);
  if (!current() || !decision || decision.error) return { text: unavailable };
  const { status, endpointId, taskId, interactionId, lookupOnly } = decision;
  if (status === 'ordinary' || status === 'new' && text.normalize('NFKC').replaceAll(' ', '').startsWith('把我在')) {
    return null;
  }
  if (stopped.has(status)) return { text: stopped.get(status) + '本次没有新建或提交。' };
  if (status !== 'waiting' || ![taskId, endpointId, interactionId].every(id =>
    typeof id === 'string' && /^[A-Za-z0-9_-]{16,128}$/.test(id))) return { text: unavailable };
  if (lookupOnly === true) return { taskId, text: '原工作日志填写卡仍在等待本人填写，本次没有新建或提交。' };
  if (lookupOnly !== false || /只查|状态|是否还在等我填写/u.test(text.normalize('NFKC').replaceAll(' ', ''))) {
    return { text: unavailable };
  }
  return verifiedWorkLogCard({ source, decision, client, coordinator, current, scope, options });
}

export async function verifiedWorkLogCard({ source, decision, client, coordinator, current, scope, options }) {
  const { taskId, endpointId, interactionId } = decision;
  if (![taskId, endpointId, interactionId].every(id =>
    typeof id === 'string' && /^[A-Za-z0-9_-]{16,128}$/.test(id))) return { text: unavailable };
  const snapshot = await client.callTool('agentbridge_host_task_snapshot',
    { ...scope, task_id: taskId, event_limit: 1, artifact_limit: 1 }, options);
  const task = snapshot?.task, raw = snapshot?.interaction;
  if (!current() || task?.taskId !== taskId || task.status !== 'waiting_user' ||
      task.currentInteractionId !== interactionId || task.originEndpointId !== endpointId ||
      raw?.interactionId !== interactionId || raw.type !== 'business_input' || raw.state !== 'pending' ||
      raw.presentation?.endpointId !== endpointId || raw.presentation.individualized !== true ||
      !await coordinator.nativeCards.presentationAllowed({ sessionKey: source.sessionKey,
        interaction: raw, taskId, taskSnapshot: snapshot })) return { text: unavailable };
  const interaction = normalizeInteraction(raw, new Set(coordinator.config.allowedCardOrigins));
  const fresh = () => Date.parse(interaction?.expiresAt) > coordinator.now();
  if (!interaction || !fresh()) return { text: unavailable };
  const url = new URL(interaction.presentation.url);
  const path = /^\/(?:flow\/)?input\/[A-Za-z0-9_-]+\/present\/([A-Za-z0-9_-]+)$/.exec(url.pathname);
  if (!path || path[1] !== raw.presentation.presentationId || url.search) return { text: unavailable };
  const presentation = buildPresentation([interaction], 'telegram');
  if (!presentation.blocks.some(block => block.type === 'buttons')) return { text: unavailable };
  const validButtons = rendered => {
    const rows = rendered?.channelData?.telegram?.buttons;
    const buttons = Array.isArray(rows) ? rows.flat() : [];
    return fresh() && buttons.length > 0 && buttons.every(button => {
      const targets = [button?.url, button?.webApp?.url, button?.web_app?.url].filter(Boolean);
      return targets.length === 1 && targets[0] === interaction.presentation.url && !button.callback_data;
    });
  };
  return { taskId, presentation, validButtons, text: '请打开原工作日志填写卡核对。本次没有新建或提交。' };
}
