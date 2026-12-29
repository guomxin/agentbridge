// Keep the provider's original argument strings. A permissive stream parser
// can repair truncated JSON, silently changing what the model requested.
import { isDeepStrictEqual } from 'node:util';
import { parseUnique } from './conversation-native.js';

function check(ok) {
  if (!ok) throw new Error('Invalid shared Responses stream');
}
const id = value => typeof value === 'string' && /^[\w-]{1,256}$/u.test(value);
const text = value => typeof value === 'string' && value.isWellFormed() && !value.includes('\0');

async function* frames(response) {
  // Codex can label the SSE body as JSON. Like Gateway, recognize the
  // stream by framing in that case. A JSON object alone is never a stream.
  const mime = response.headers.get('content-type')?.split(';')[0].trim().toLowerCase();
  check(response.status === 200 && (!mime || mime === 'text/event-stream' || mime === 'application/json'));
  const decoder = new TextDecoder('utf-8', { fatal: true });
  let bytes = 0, buffer = '', ended = false;
  for await (const chunk of response.body) {
    bytes += chunk.byteLength;
    check(bytes <= 2 * 1024 * 1024);
    buffer += decoder.decode(chunk, { stream: true });
    const events = buffer.split(/\r?\n\r?\n/u);
    buffer = events.pop();
    for (const raw of events) {
      const lines = raw.split(/\r?\n/u).filter(line => line && !line.startsWith(':'));
      if (!lines.length) continue;
      check(!ended);
      const kind = lines[0].startsWith('event:') ? lines.shift().slice(6).trim() : null;
      check(lines.length > 0 && lines.every(line => line.startsWith('data:')));
      const data = lines.map(line => line.slice(5)).join('\n').trim();
      if (data === '[DONE]') { ended = true; continue; }
      const frame = parseUnique(data);
      check(frame && !frame.error && (!kind || frame.type === kind));
      yield frame;
    }
  }
  check(!(buffer + decoder.decode()).trim());
}

export async function readResponses(response, model, allowed, usage, preview) {
  const rows = new Map(), ids = new Set(), calls = [], seen = new Set();
  let complete, responseId, answer = '';
  for await (const event of frames(response)) {
    const { type, output_index: index, item } = event;
    check(!complete);
    if (type === 'response.metadata') continue;
    if (['response.created', 'response.in_progress', 'response.completed'].includes(type)) {
      const result = event.response;
      check(result && !result.error && result.model === model && id(result.id)
        && (!responseId || responseId === result.id));
      responseId = result.id;
      if (type === 'response.completed') {
        check(result.status === 'completed' && !result.incomplete_details && Array.isArray(result.output));
        complete = result;
      }
      continue;
    }
    const row = rows.get(index);
    if (type === 'response.output_item.added') {
      check(Number.isSafeInteger(index) && index >= 0 && !row && id(item.id) && !ids.has(item.id)
        && ['message', 'reasoning', 'function_call'].includes(item.type));
      if (item.type === 'function_call') {
        check(id(item.call_id) && !item.namespace && allowed.has(item.name)
          && (item.arguments === undefined || item.arguments === ''));
      }
      ids.add(item.id);
      rows.set(index, { item, raw: '' });
    } else if (type === 'response.output_item.done') {
      check(row && !row.done && item.id === row.item.id && item.type === row.item.type
        && (!item.status || item.status === 'completed'));
      if (item.type === 'function_call') {
        check(!item.namespace && row.item.call_id === item.call_id && row.item.name === item.name
          && text(item.arguments) && (row.argumentsDone ? row.raw === item.arguments : !row.raw));
      }
      row.done = item;
    } else if (type === 'response.function_call_arguments.delta' || type === 'response.function_call_arguments.done') {
      check(row && !row.done && !row.argumentsDone && row.item.type === 'function_call'
        && event.item_id === row.item.id && (event.name == null || event.name === row.item.name));
      if (type.endsWith('.delta')) {
        check(text(event.delta));
        row.raw += event.delta;
      } else {
        check(text(event.arguments) && (!row.raw || row.raw === event.arguments));
        row.raw = event.arguments;
        row.argumentsDone = true;
      }
      check(row.raw.length <= 88000);
    } else {
      // Only matched answer text on a tool-free step may be previewed.
      // The completed message remains the sole source for finish().
      check(row && !row.done && event.item_id === row.item.id && (
        (row.item.type === 'message' && /^response\.(content_part|output_text)\.(added|delta|done)$/u.test(type))
        || (row.item.type === 'reasoning' && type.startsWith('response.reasoning'))));
      if (preview && !allowed.size && type === 'response.output_text.delta' && typeof event.delta === 'string')
        await preview(event.delta);
    }
  }
  check(complete && complete.output.length === rows.size);
  for (const [index, item] of complete.output.entries()) {
    check(isDeepStrictEqual(rows.get(index)?.done, item));
    if (item.type === 'function_call') {
      check(!seen.has(item.call_id));
      seen.add(item.call_id);
      const args = parseUnique(item.arguments);
      check(args && typeof args === 'object' && !Array.isArray(args));
      calls.push({ nativeId: item.call_id, key: item.name, args });
    } else if (item.type === 'message') {
      check(item.role === 'assistant' && Array.isArray(item.content));
      for (const part of item.content) {
        check(part.type === 'output_text' && text(part.text));
        if (item.phase !== 'commentary') answer += part.text;
      }
    }
  }
  for (const key of ['input_tokens', 'output_tokens', 'total_tokens']) {
    const count = complete.usage?.[key];
    if (Number.isSafeInteger(count) && count >= 0) usage[key] = count;
  }
  if (calls.length) return { calls };
  check(answer.trim() && [...answer].length <= 40000 && !answer.trim().startsWith('[[AGENTBRIDGE_PROPOSE:'));
  return { answer };
}
