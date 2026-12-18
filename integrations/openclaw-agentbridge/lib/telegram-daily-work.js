import { hostContextMeta } from './host-contract.js';
import { publicTimelineText } from './timeline-projection.js';
import { verifiedWorkLogCard } from './telegram-work-log.js';

// Mirror workspace/daily_work_intent.py. The central resolver alone computes the
// Beijing date, verifies the snapshot against this endpoint and selects records.
const day = '(今天|今日|昨天|昨日|[0-9]{4}-[0-9]{2}-[0-9]{2})';
const summary = new RegExp('^(?:请)?(?:帮我)?(?:查看|生成|打开)?(?:我的)?' + day + '的?(?:工作汇总|工作总结|工作日志草稿)$', 'u');
const ask = new RegExp('^(?:请)?(?:帮我)?(?:总结|汇总)(?:我)?' + day + '的?工作(?:,看看还有哪些没写进(?:工作)?日志)?$', 'u');
const page = /^工作汇总[ \t]+[a-f0-9]{12}[ \t]+第[1-9][0-9]{0,3}页$/u;
const draft = /^(日志草稿|核对填写卡)[ \t]+[a-f0-9]{12}[ \t]+A[1-9][0-9]{0,3}(?:[ \t,、]+A[1-9][0-9]{0,3}){0,19}$/u;

const normalize = text => text.normalize('NFKC').replace(/^[ \t]+|[ \t]+$/gu, '').replace(/[。.!?]$/u, '');

export function dailyWorkMessage(text) {
  if (typeof text !== 'string' || text.length > 160) return false;
  const value = normalize(text);
  if (page.test(value) || draft.test(value)) return true;
  const query = value.replace(/[ \t]/gu, '');
  const match = summary.exec(query) || ask.exec(query);
  if (!match) return false;
  if (!match[1].includes('-')) return true;
  const date = new Date(match[1] + 'T00:00:00Z');
  return !match[1].startsWith('0000') && Number.isFinite(date.getTime()) && date.toISOString().startsWith(match[1]);
}

export const dailyUnavailable = '本次结果暂时无法核实，请先在本人工作台核对原任务。尚未提交工作日志。';

export async function dailyWorkReply({ client, source, text, coordinator, current, signal }) {
  const scope = { agent_host: 'openclaw', endpoint_key: source.endpointKey };
  const options = { signal, meta: hostContextMeta() };
  const result = await client.callTool('agentbridge_host_daily_work', { ...scope, daily_work_request: text }, options);
  if (!current() || result?.error) return { text: dailyUnavailable };
  if (draft.exec(normalize(text))?.[1] === '核对填写卡' && result?.state === 'waiting' &&
      result.status === 'waiting' && result.lookupOnly === false) {
    const card = await verifiedWorkLogCard({ source, decision: result, client, coordinator, current, scope, options });
    return card.presentation ? { ...card, text: '请核对工作日志填写卡，尚未提交。' } : { text: dailyUnavailable };
  }
  const answer = result?.state === 'daily_work' && !result.error && publicTimelineText(result.text);
  if (!answer || [...answer].length > 3000 || answer.replaceAll('&', '&amp;').replace(/[<>]/gu, '&lt;').length > 3500) {
    return { text: dailyUnavailable };
  }
  return { text: answer };
}
