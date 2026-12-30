// Stateless Chat Completions and Responses projections. No SDK messages, sessions, credentials or
// Central control fields are carried across model requests.
import { setTimeout as sleep } from 'node:timers/promises';
import { createHash, randomUUID } from 'node:crypto';

export class StopReasonError extends Error {
  constructor(reason) {
    super(reason);
    this.name = 'StopReasonError';
  }
}

function requireValid(ok) {
  if (!ok) throw new Error('Invalid shared native conversation');
}
const record = value => value && typeof value === 'object' && !Array.isArray(value);
function shape(value, keys) {
  const expected = keys.split(',');
  return record(value) && Object.keys(value).length === expected.length
    && expected.every(key => Object.hasOwn(value, key));
}
const text = value => typeof value === 'string' && value.trim() && value.isWellFormed() && !value.includes('\0');
const name = value => typeof value === 'string' && /^[A-Za-z0-9_-]{1,64}$/u.test(value);
const identifier = value => text(value) && value.length <= 256 && !/[\s\p{Cc}]/u.test(value);

// Match the Central canonical, recursively key-sorted UTF-8 encoding. Write
// pairs directly so numeric property names don't get reordered by stringify.
function canonical(value, depth = 0) {
  requireValid(depth < 48);
  if (Array.isArray(value)) return '[' + value.map(x => canonical(x, depth + 1)).join(',') + ']';
  if (record(value)) {
    return '{' + Object.keys(value).sort().map(key =>
      JSON.stringify(key) + ':' + canonical(value[key], depth + 1)).join(',') + '}';
  }
  // Central also uses half-hour units. Integers and exact halves in this
  // range have identical decimal encodings in Python and JavaScript.
  const exactHalf = typeof value === 'number' && Number.isSafeInteger(value * 2);
  requireValid(value === null || typeof value === 'boolean' || Number.isSafeInteger(value) || exactHalf
    || (typeof value === 'string' && value.isWellFormed()));
  return JSON.stringify(value);
}

export function nativeRequest(session, prompt, model, protocol = 'chat') {
  const mixed = record(session) && Object.hasOwn(session, "materials");
  requireValid(shape(session, mixed ? 'catalogRevision,groups,history,materials,prompt,step,system,tools,version'
                                    : 'catalogRevision,groups,history,prompt,step,system,tools,version')
    && session.version === 1 && Number.isSafeInteger(session.step) && session.step >= 1
    && text(session.catalogRevision) && text(session.system) && text(prompt) && prompt === session.prompt
    && Array.isArray(session.history) && session.history.length <= 20
    && Array.isArray(session.groups) && Array.isArray(session.tools));
  const encoded = canonical(session);
  const messages = [{ role: 'system', content: session.system }];
  for (const pair of session.history) {
    requireValid(shape(pair, 'answer,prompt') && text(pair.prompt) && text(pair.answer));
    messages.push({ role: 'user', content: pair.prompt }, { role: 'assistant', content: pair.answer });
  }
  messages.push({ role: 'user', content: prompt });
  let images = 0;
  if (mixed) {
    requireValid(Array.isArray(session.materials) && session.materials.length > 0 && session.materials.length <= 8);
    const kind = protocol === 'responses' ? 'input_text' : 'text';
    const parts = [{type:kind, text:prompt}];
    for (const page of session.materials) {
      requireValid(shape(page, 'image,text') && text(page.text) && typeof page.image === 'string');
      parts.push({type:kind, text:page.text});
      if (!page.image) continue;
      images += page.image.length;
      requireValid(images <= 1400000 && page.image.startsWith('/9j/') && Buffer.from(page.image, 'base64').toString('base64') === page.image);
      const url = 'data:image/jpeg;base64,' + page.image;
      parts.push(protocol === 'responses' ? {type:'input_image', image_url:url} : {type:'image_url', image_url:{url}});
    }
    messages.at(-1).content = parts;
  }
  requireValid(Buffer.byteLength(encoded) - images <= 240000);
  const seen = new Set();
  for (const group of session.groups) {
    requireValid(shape(group, 'calls,results') && Array.isArray(group.calls) && group.calls.length
      && Array.isArray(group.results) && group.calls.length === group.results.length);
    const calls = group.calls.map(call => {
      requireValid(shape(call, 'args,key,nativeId') && identifier(call.nativeId) && !seen.has(call.nativeId)
        && name(call.key) && record(call.args));
      seen.add(call.nativeId);
      return { id: call.nativeId, type: 'function', function: { name: call.key, arguments: JSON.stringify(call.args) } };
    });
    messages.push({ role: 'assistant', content: null, tool_calls: calls });
    group.results.forEach((result, index) => {
      requireValid(shape(result, 'content,nativeId') && result.nativeId === calls[index].id && text(result.content));
      messages.push({ role: 'tool', tool_call_id: result.nativeId, content: result.content });
    });
  }
  const allowed = new Set();
  const tools = session.tools.map(tool => {
    requireValid(shape(tool, 'description,name,parameters') && name(tool.name) && !allowed.has(tool.name)
      && text(tool.description) && record(tool.parameters) && tool.parameters.type === 'object');
    allowed.add(tool.name);
    return { type: 'function', function: tool };
  });
  requireValid(protocol === 'chat' || protocol === 'responses');
  const body = protocol === 'responses' ? JSON.stringify({
    model, stream: true, store: false, instructions: session.system,
    input: messages.slice(1).flatMap(message => {
      if (message.role === 'tool') return [{ type: 'function_call_output',
        call_id: message.tool_call_id, output: message.content }];
      if (!message.tool_calls) return [message];
      return message.tool_calls.map(call => ({ type: 'function_call', call_id: call.id,
        name: call.function.name, arguments: call.function.arguments }));
    }),
    ...(tools.length ? { tools: tools.map(tool => ({ type: 'function', ...tool.function, strict: false })),
      tool_choice: 'auto', parallel_tool_calls: true } : {}),
  }) : JSON.stringify({ model, stream: true, messages,
    ...(tools.length ? { tools, tool_choice: 'auto' } : {}) });
  const hash = value => createHash('sha256').update(value).digest('hex');
  const proof = { step: session.step, catalogRevision: session.catalogRevision,
    loadedHash: hash(session.system), payloadDigest: hash(encoded) };
  return { body, proof, allowed };
}

// JSON.parse alone silently accepts duplicate keys. Check every object, even
// when the second spelling uses a Unicode escape. JSON.parse handles syntax.
export function parseUnique(input) {
  const result = JSON.parse(input);
  const stack = [];
  let previous;
  for (const [token] of input.matchAll(/"(?:\\.|[^"\\])*"|[{}:]/gu)) {
    if (token === '{') stack.push(new Set());
    if (token === '}') stack.pop();
    if (token === ':') {
      const key = JSON.parse(previous);
      const keys = stack.at(-1);
      requireValid(keys && !keys.has(key));
      keys.add(key);
    }
    previous = token;
  }
  return result;
}

function fragments(value, parts) {
  requireValid(Array.isArray(value) && value.length);
  for (const part of value) {
    requireValid(record(part) && Number.isSafeInteger(part.index) && part.index >= 0
      && (part.type == null || part.type === 'function') && record(part.function));
    const f = part.function;
    let call = parts.get(part.index);
    if (!call) {
      requireValid(identifier(part.id) && part.type === 'function');
      call = { nativeId: part.id, key: '', raw: '' };
      parts.set(part.index, call);
    } else requireValid(part.id == null || part.id === call.nativeId);
    requireValid((f.name == null || typeof f.name === 'string')
      && (f.arguments == null || typeof f.arguments === 'string'));
    call.key += f.name ?? '';
    call.raw += f.arguments ?? '';
    requireValid(call.key.length <= 64 && call.raw.length <= 88000);
  }
}

export async function readNativeCompletion(response, allowed, preview) {
  requireValid(response.status === 200 && /^text\/event-stream\b/i.test(response.headers.get('content-type') || ''));
  const decoder = new TextDecoder('utf-8', { fatal: true });
  let size = 0, buffer = '';
  for await (const chunk of response.body) {
    size += chunk.byteLength;
    requireValid(size <= 2 * 1024 * 1024);
    buffer += decoder.decode(chunk, { stream: true });
  }
  buffer += decoder.decode();
  const parts = new Map();
  let answer = '', reason = null, done = false;
  for (const line of buffer.split(/\r?\n/u)) {
    if (!line.trim() || line.startsWith(':')) continue;
    requireValid(!done && line.startsWith('data:'));
    const data = line.slice(5).trim();
    if (data === '[DONE]') {
      requireValid(reason);
      done = true;
      continue;
    }
    const frame = parseUnique(data);
    requireValid(record(frame) && !frame.error && Array.isArray(frame.choices));
    if (!frame.choices.length && frame.usage) continue;
    requireValid(!reason && frame.choices.length === 1);
    const choice = frame.choices[0];
    const delta = choice.delta;
    requireValid((choice.index == null || choice.index === 0) && record(delta)
      && (delta.role == null || delta.role === 'assistant')
      && !delta.function_call && !delta.refusal && !delta.audio
      && (delta.content == null || typeof delta.content === 'string'));
    if (delta.tool_calls != null) fragments(delta.tool_calls, parts);
    answer += delta.content ?? '';
    requireValid(answer.length <= 80000);
    if (preview && !allowed.size && delta.content && !parts.size) await preview(delta.content);
    reason = choice.finish_reason ?? null;
    requireValid(reason === null || reason === 'stop' || reason === 'tool_calls');
  }
  requireValid(done);
  if (reason === 'stop') {
    requireValid(!parts.size && text(answer) && [...answer].length <= 40000
      && !answer.trim().startsWith('[[AGENTBRIDGE_PROPOSE:'));
    return { answer };
  }
  requireValid(reason === 'tool_calls' && parts.size > 0);
  const calls = [], seen = new Set();
  for (let index = 0; index < parts.size; index++) {
    const part = parts.get(index);
    requireValid(part && !seen.has(part.nativeId) && allowed.has(part.key));
    const args = parseUnique(part.raw);
    requireValid(record(args));
    canonical(args);
    calls.push({ nativeId: part.nativeId, key: part.key, args });
    seen.add(part.nativeId);
  }
  return { calls };
}

// Watch only the current provider call. A status read cannot advance the
// attempt counter, extend the lease, issue tools, or retry the model request.
export async function watchGeneration(ticket, active, generate) {
  const controller = new AbortController();
  const signal = ticket.generationSignal
    ? AbortSignal.any([ticket.generationSignal, controller.signal]) : controller.signal;
  let checking = false, missed = false, nextCheck = Date.now() + 1500;
  const poll = async () => {
    if (signal.aborted) return;
    try {
      if (!active()) { controller.abort(); return; }
      if (!ticket.generationStatus || checking || Date.now() < nextCheck) return;
      checking = true;
      try {
        if (!await ticket.generationStatus(signal)) controller.abort();
        missed = false;
      } catch {
        // One status transport timeout is inconclusive. The next poll only
        // reads liveness and final settlement still requires Central's check.
        if (missed) controller.abort();
        missed = true;
      } finally {
        checking = false;
        nextCheck = Date.now() + 1500;
      }
    } catch {
      controller.abort();
    }
  };
  const timer = setInterval(poll, 100);
  timer.unref();
  try {
    requireValid(active() && !signal.aborted);
    const value = await generate(signal);
    requireValid(active() && !signal.aborted);
    return value;
  } finally {
    clearInterval(timer);
    controller.abort();
  }
}

// This loop runs inside one approved provider call. It never hands a model
// toolCall back to OpenClaw's general-purpose tool executor.
export async function runNativeSession({ request, prompt, model, protocol, send, active, call, scope, touch, signal }) {
  let attempt = 0;
  const live = () => requireValid(active());
  for (;;) {
    live();
    touch?.();
    const { proof, allowed, body } = request;
    let sent = false, pending = false;
    const authorized = async () => {
      live();
      requireValid(!pending);
      pending = true;
      const check = await call('check', { ...proof, attempt: ++attempt });
      requireValid(check?.allowed === true);
      live();
      touch?.();
      pending = false;
      sent = true;
    };
    // Previews carry the cumulative prefix, so a busy transport can skip
    // intermediate frames. Drain the one bounded request before settlement.
    let prefix = "", last = 0, muted = false, inFlight;
    const previews = new AbortController();
    const previewSignal = signal ? AbortSignal.any([signal, previews.signal]) : previews.signal;
    const publish = async data => {
      try {
        const ack = await call("provisional", data, 2000, previewSignal);
        if (ack?.allowed !== true) muted = true;
      } catch { muted = true; }
    };
    const preview = chunk => {
      if (!sent || pending || muted || previewSignal.aborted || !active()) return;
      prefix += chunk;
      if (prefix.length > 80000) { muted = true; return; }
      if (inFlight || !prefix.trim() || Date.now() - last < 200) return;
      last = Date.now();
      inFlight = publish({ ...proof, attempt, text: prefix }).finally(() => { inFlight = undefined; });
    };
    let output;
    try {
      output = await send(body, allowed, authorized,
        !allowed.size && scope.endpointKey?.startsWith("workspace:") ? preview : undefined);
    } catch (error) {
      previews.abort();
      throw error;
    } finally {
      if (inFlight) await inFlight;
      previews.abort();
    }
    live();
    requireValid(sent && !pending);
    const receipt = { ...proof, attempt };
    if (output.answer !== undefined) return { answer: output.answer, receipt };
    const batch = { ...receipt, batchId: randomUUID(),
      calls: output.calls.map(item => ({ ...item, callId: randomUUID() })) };
    requireValid(Buffer.byteLength(canonical(output.calls)) <= 88000);
    let reply;
    try {
      reply = await call('toolStep', batch, 60000);
    } catch {
      // Transport loss never justifies another execution, only a status read.
      live();
      reply = await call('toolStatus', batch);
    }
    while (reply?.mode === 'waiting') {
      await sleep(250);
      live();
      touch?.();
      reply = await call('toolStatus', batch);
    }
    live();
    touch?.();
    if (reply?.mode === 'stop') {
      if (text(reply.reason) && reply.reason.length <= 512) throw new StopReasonError(reply.reason);
      requireValid(false);
    }
    requireValid(reply?.turnId === scope.turnId && text(reply.snapshotId) && reply.snapshotId.length <= 256
      && reply.snapshotId !== scope.snapshotId && !('proposals' in reply || 'media' in reply || 'skillSystem' in reply));
    scope.snapshotId = reply.snapshotId;
    if (reply.mode === 'direct') {
      requireValid(!('toolSession' in reply) && text(reply.directReply) && [...reply.directReply].length <= 12000);
      return { answer: reply.directReply, receipt };
    }
    requireValid((reply.mode === 'continue' || reply.mode === 'final_only') && !('directReply' in reply));
    request = nativeRequest(reply.toolSession, prompt, model, protocol);
    requireValid(request.proof.step === proof.step + 1 && (request.allowed.size === 0) === (reply.mode === 'final_only')
      && canonical(reply.toolSession.groups.at(-1)?.calls) === canonical(output.calls));
  }
}
