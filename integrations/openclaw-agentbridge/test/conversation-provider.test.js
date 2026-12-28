import assert from 'node:assert/strict';
import test from 'node:test';
import { StopReasonError } from '../lib/conversation-native.js';
import { registerConversationProvider } from '../lib/conversation-provider.js';

const ID = 'agentbridge-shared';
const MODEL = { id: 'model', provider: ID, api: 'openai-completions', baseUrl: 'http://127.0.0.1:5555/v1' };
const SECRET = 'PRIVATE_HOST_STATE';
const STOPPED = '共享会话暂时无法核验，已停止本次回复。请检查会话状态。';
const RUNTIME = 'OpenClaw runtime context for the immediately preceding user message.\n' + SECRET;

function chunk(delta, reason = null) {
  return 'data: ' + JSON.stringify({ choices: [{ index: 0, delta, finish_reason: reason }] }) + '\r\n\r\n';
}
const DONE = 'data: [DONE]\r\n\r\n';
const STOP = chunk({}, 'stop') + DONE;
const ANSWER = '共享模型回复。';
const STREAM = chunk({ role: 'assistant', content: ANSWER }) + STOP;

function sse(body = STREAM) {
  const bytes = Buffer.from(body, 'utf8');
  return new Response(new ReadableStream({
    start(controller) {
      // Split a UTF-8 character across chunks.
      const i = Math.max(5, bytes.indexOf('共') + 1);
      controller.enqueue(bytes.subarray(0, i));
      controller.enqueue(bytes.subarray(i));
      controller.close();
    },
  }), { headers: { 'content-type': 'text/event-stream; charset=utf-8' } });
}

function setup() {
  const calls = [];
  const tickets = new Map();
  const active = {
    mode: 'shared', history: [{ prompt: '共享问题', answer: '共享答复' }], message: '当前输入',
    check: async n => { calls.push(['check', n]); return true; },
    finish: async text => { calls.push(['finish', text]); return true; },
    stop: async () => { calls.push(['stop']); },
  };
  tickets.set('s', active);
  const config = { models: { providers: { [ID]: {
    baseUrl: MODEL.baseUrl, api: MODEL.api, models: [{ id: MODEL.id }], apiKey: 'unit-test',
  } } } };
  let provider;
  const api = { registerProvider(p) { provider = p; }, config };
  const replies = [];
  const sdk = {
    async fetchWithSsrFGuard(request) {
      calls.push(['model', request]);
      const response = replies.length ? await replies.shift()() : sse();
      return { response, release: async () => { calls.push(['release']); } };
    },
  };
  registerConversationProvider(api, { providerId: ID, modelId: MODEL.id, tickets, loadSdk: async () => sdk });
  assert.equal(provider.id, ID);
  const native = provider.wrapStreamFn({
    streamFn(model, context, opts) {
      calls.push(['legacy']);
      return opts.onPayload(context, model);
    },
  });
  const send = (opts, model = MODEL, context = { systemPrompt: SECRET, messages: [{ role: 'user', content: SECRET }] }) =>
    native(model, context, { sessionId: 's', ...opts });
  return { calls, tickets, active, config: config.models.providers[ID], replies, send };
}

async function collect(stream, expected = STOPPED) {
  const events = await Array.fromAsync(stream);
  const result = await stream.result();
  assert.equal(result.stopReason, 'stop');
  assert.deepEqual(result.content, [{ type: 'text', text: expected }]);
  assert.deepEqual(events.map(e => e.type), ['start', 'text_start', 'text_delta', 'text_end', 'done']);
  assert.equal(events[2].delta, expected);
  assert.equal(events[4].message, result);
  assert.equal(JSON.stringify(events).includes(SECRET), false);
}

test('shared stream rebuilds a bounded text-only payload, then waits for central finish before any Gateway event', async () => {
  const { active, send, calls } = setup();
  const ready = Promise.withResolvers();
  const permit = Promise.withResolvers();
  active.finish = async text => { ready.resolve(text); return permit.promise; };
  let emitted = false;
  const stream = send({ headers: { 'x-private': SECRET }, apiKey: SECRET,
    onPayload: () => { throw new Error('host transforms must not run'); } }, MODEL,
  { messages: [{ role: 'user', content: SECRET }], tools: [{ name: SECRET }], previous_response_id: SECRET });
  const collecting = collect(stream, ANSWER);
  stream.result().then(() => { emitted = true; });
  const first = stream[Symbol.asyncIterator]().next().then(() => { emitted = true; });
  assert.equal(await ready.promise, ANSWER);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(emitted, false);
  assert.deepEqual(calls.map(([name]) => name), ['check', 'model', 'release']);
  const request = calls[1][1];
  assert.equal(request.url, MODEL.baseUrl + '/chat/completions');
  assert.equal(request.maxRedirects, 0);
  assert.equal(request.capture, false);
  assert.equal(request.init.method, 'POST');
  assert.equal(JSON.stringify(request).includes(SECRET), false);
  const body = JSON.parse(request.init.body);
  assert.deepEqual(Object.keys(body), ['model', 'stream', 'messages']);
  assert.equal(body.model, MODEL.id);
  assert.equal(body.stream, true);
  assert.equal(body.messages[0].role, 'system');
  assert.match(body.messages[0].content, /没有可调用的工具/);
  assert.deepEqual(body.messages.slice(1), [
    { role: 'user', content: '共享问题' }, { role: 'assistant', content: '共享答复' },
    { role: 'user', content: '当前输入' },
  ]);
  permit.resolve(true);
  await Promise.all([first, collecting]);
  await collect(send()); // a second call cannot replay the same ticket
  assert.equal(calls.filter(([name]) => name === 'model').length, 1);
});

test('only an explicit rate limit permits one retry and each attempt requires a new check', async () => {
  for (const allowed of [true, false]) {
    const { active, send, calls, replies } = setup();
    active.check = async attempt => { calls.push(['check', attempt]); return attempt === 1 || allowed; };
    replies.push(() => new Response('', { status: 429 }));
    await collect(send(), allowed ? ANSWER : STOPPED);
    assert.deepEqual(calls.map(([op, arg]) => op === 'check' ? op + arg : op), [
      'check1', 'model', 'release', 'check2', ...(allowed ? ['model', 'release', 'finish'] : ['stop']),
    ]);
  }
});

test('unknown outcome, incomplete streams, tool calls and oversize output fail closed with no finish or retry', async () => {
  const responses = [
    () => { throw new Error(SECRET); },
    () => new Response(SECRET, { status: 500 }),
    () => sse(chunk({ content: SECRET }) + DONE),
    () => sse(chunk({ content: SECRET }, 'stop')),
    () => sse(chunk({ content: SECRET }, 'length') + DONE),
    () => sse(chunk({ content: SECRET, tool_calls: [{ id: 'x' }] }) + STOP),
    () => sse(chunk({ content: SECRET, function_call: { name: 'x' } }) + STOP),
    () => sse(chunk({ content: SECRET }) + 'data: {"error":"x"}\n\n' + STOP),
    () => sse(chunk({ content: SECRET }) + STOP + chunk({ content: 'trailing' })),
    () => sse(chunk({ content: SECRET + 'x'.repeat(40000) }) + STOP),
    () => sse(chunk({ content: SECRET + 'x'.repeat(2 * 1024 * 1024) }) + STOP),
  ];
  for (const response of responses) {
    const { send, calls, replies } = setup();
    replies.push(response);
    await collect(send());
    assert.deepEqual(calls.filter(([name]) => name !== 'release').map(([name]) => name), ['check', 'model', 'stop']);
  }
});

test('absent, superseded, aborted or denied tickets never expose model output', async () => {
  for (const stage of ['absent', 'expired', 'check', 'replaced', 'aborted', 'finish', 'finishError', 'finishedLate']) {
    const { send, calls, active, tickets } = setup();
    const controller = new AbortController();
    if (stage === 'absent') tickets.clear();
    if (stage === 'expired') active.expires = Date.now() - 1000;
    if (stage === 'check') active.check = async () => 'true';
    if (stage === 'replaced') active.check = async () => { tickets.set('s', { ...active }); return true; };
    if (stage === 'aborted') active.check = async () => { controller.abort(); return true; };
    if (stage === 'finish') active.finish = async () => false;
    if (stage === 'finishError') active.finish = async () => { throw new Error(SECRET); };
    if (stage === 'finishedLate') active.finish = async () => { tickets.clear(); return true; };
    await collect(send({ signal: controller.signal }));
    assert.equal(calls.some(([name]) => name === 'model'), stage.startsWith('finish'));
    if (!['absent', 'finishedLate'].includes(stage)) assert.equal(calls.at(-1)[0], 'stop');
  }
});

test('a stop ticket is a local terminal reply without a completion call', async () => {
  const { tickets, calls, send } = setup();
  tickets.set('s', { mode: 'stop', reason: '请重新选择共享会话。' });
  await collect(send(), '请重新选择共享会话。');
  assert.deepEqual(calls, []);
});

test('model mismatches, unsupported credentials and invalid history never reach transport', async () => {
  for (const change of [
    ({ model }) => { model.id = 'other'; },
    ({ model }) => { model.provider = 'other'; },
    ({ model }) => { model.baseUrl = 'https://unexpected.invalid/v1'; },
    ({ model, config }) => { model.baseUrl = config.baseUrl = 'http://outside.invalid/'; },
    ({ model, config }) => { model.baseUrl = config.baseUrl = 'https://test.invalid/?debug=1'; },
    ({ config }) => { config.headers = { 'x-session': SECRET }; },
    ({ config }) => { config.apiKey = ''; },
    ({ active }) => { active.history = Array(21).fill({ prompt: 'x', answer: 'y' }); },
    ({ active }) => { active.history = [{ prompt: 'x', answer: 'y', extra: 'z' }]; },
    ({ active }) => { active.message = 'x'.repeat(20001); },
    ({ active }) => { active.message = 'bad\0'; },
    ({ active }) => { active.message = '\ud800'; },
  ]) {
    const { send, calls, active, config } = setup();
    const model = { ...MODEL };
    change({ model, active, config });
    await collect(send({}, model));
    assert.deepEqual(calls, [['stop']]);
  }
});

test('private turns retain normal tools and private history but remove late Telegram runtime replay', async () => {
  const { send, tickets, calls } = setup();
  const system = { role: 'system', content: 'system' };
  const history = [{ role: 'user', content: 'private' }, { role: 'assistant', content: 'answer' }];
  const current = { role: 'user', content: [{ type: 'text', text: 'question' }] };
  const tail = [{ role: 'assistant', tool_calls: [{ id: 'a' }] }, { role: 'tool', tool_call_id: 'a', content: 'ok' }];
  const context = { messages: [system, ...history, current, ...tail], tools: ['read'] };
  for (const resetHistory of [true, false]) {
    tickets.set('s', { mode: 'legacy', resetHistory });
    const payload = await send({ onPayload(p) {
      return { ...p, messages: [...p.messages,
        { role: 'user', content: RUNTIME },
        { role: 'user', content: [{ type: 'text', text: '<<<BEGIN_OPENCLAW_INTERNAL_CONTEXT>>>\n' + RUNTIME },
          { type: 'text', text: SECRET }] }] };
    } }, MODEL, context);
    assert.deepEqual(payload, { messages: [system, ...(resetHistory ? [] : history), current, ...tail], tools: ['read'] });
    assert.equal(calls.at(-1)[0], 'legacy');
  }
});

test('skill material is sent once and its digest checked before the guarded request', async () => {
  const { createHash } = await import('node:crypto');
  const { active, send, calls } = setup();
  active.skillSystem = '中央已核准的技能资料。';
  active.check = async (n, hash) => {
    assert.equal(n, 1);
    assert.equal(calls.length, 0);
    assert.equal(hash, createHash('sha256').update(active.skillSystem).digest('hex'));
    return true;
  };
  await collect(send(), ANSWER);
  const request = JSON.parse(calls[0][1].init.body);
  assert.deepEqual(request.messages[0], { role: 'system', content: active.skillSystem });
  assert.equal(request.messages.filter(m => m.role === 'system').length, 1);
  assert.equal(request.tools, undefined);
});

test('directory and clarification turns return only a centrally committed reply without HTTP', async () => {
  for (const allowed of [true, false]) {
    const { active, send, calls } = setup();
    active.directReply = '请明确日期和人员。';
    active.history = [];
    active.finish = async value => allowed && value === active.directReply;
    await collect(send(), allowed ? active.directReply : STOPPED);
    assert.deepEqual(calls.map(([name]) => name), allowed ? [] : ['stop']);
  }
});

test('native StopReasonError preserves central public stop reason instead of generic STOPPED', async () => {
  const { active, send, calls } = setup();
  active.nativeReply = async () => { throw new StopReasonError('会话已切换，请重新提问。'); };
  await collect(send(), '会话已切换，请重新提问。');
  assert.deepEqual(calls, [['stop']]);
});
