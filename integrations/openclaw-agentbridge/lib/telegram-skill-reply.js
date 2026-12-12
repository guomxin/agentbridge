import {publicTimelineText} from './timeline-projection.js';

export const readDeliveryInstruction = '当前只读问题由宿主核对原私聊并投递。宿主会将本轮最终正文回复给本人。Delivery 提示中的 message 工具在本轮不可用。完成查询后必须输出普通最终正文，不调用 message，不返回 NO_REPLY。不得更换收件人或发送附件。';
export const unavailableRead = '本次未能确认完整的只读答复，请在原会话核对任务状态。未自动重试。';

// Only the last completed assistant text is a reply. Tool inputs, tool
// results, history and partial/reasoning deltas never become a send.
export function finalReadText(event) {
  const last = event.messages?.at(-1);
  if (event.success !== true || event.error || last?.role !== 'assistant' ||
      last.stopReason !== 'stop' || last.isError || !Array.isArray(last.content)) return null;
  const parts = last.content.filter(x=>x?.type !== 'thinking' && x?.type !== 'reasoning');
  if (!parts.length || parts.some(p=>p.type !== 'text' || typeof p.text !== 'string')) return null;
  const text = publicTimelineText(parts.map(x=>x.text).join('\n'));
  return text && !/^(?:NO_REPLY|HEARTBEAT_OK)$/iu.test(text) &&
    !/\[\[\s*(?:reply_to|audio_as_voice)|(?:^|\s)MEDIA:/iu.test(text) &&
    text.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').length <= 3500
    ? text : null;
}
