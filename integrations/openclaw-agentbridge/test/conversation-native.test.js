import assert from 'node:assert/strict';
import test from 'node:test';
import { createHash } from 'node:crypto';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { nativeRequest, readNativeCompletion } from '../lib/conversation-native.js';
import { openConversation, UNAVAILABLE } from '../lib/conversation-turn.js';
import { registerConversationProvider } from '../lib/conversation-provider.js';

const model = 'test-mode';
const prompt = '在语雀查控制器手册';
const fn = { name: 'yuque_document_search', description: '搜索语雀', parameters: {
  type: 'object', properties: { query: { type: 'string' } }, required: ['query'], additionalProperties: false,
} };
const system = '仅按用户要求查阅授权资料';
const first = { version: 1, system, step: 1, catalogRevision: 'catalog', history: [], prompt, groups: [], tools: [fn] };
const calls = ['A', 'B'].map(x => ({ nativeId: 'call-' + x, key: fn.name, args: { query: x + '型' } }));
const results = calls.map(c => ({ nativeId: c.nativeId, content: '说明书 ' + c.args.query }));
const next = { ...first, step: 2, groups: [{ calls, results }] };
const done = 'data: [DONE]\n\n';
const event = (delta = {}, finish_reason = null) => 'data: ' + JSON.stringify({
  choices: [{ index: 0, delta, finish_reason }],
}) + '\n\n';
const begin = (index, args) => ({ index, id: calls[index].nativeId, type: 'function',
  function: { name: fn.name, arguments: args } });
const fragment = (index, args) => ({ index, function: { arguments: args } });
const grouped = event({ role: 'assistant', content: 'private-stream', tool_calls: [begin(0, '{"query":"A'), begin(1, '{')] })
  + event({ tool_calls: [fragment(1, '"query":"B型"}'), fragment(0, '型"}')] }, 'tool_calls') + done;
const stream = data => new Response(data, { headers: { 'content-type': 'text/event-stream' } });
const complete = data => readNativeCompletion(stream(data), new Set([fn.name]));

test('N01/N04: only the approved view produces messages and correctly ordered same-name native results', async () => {
  assert.deepEqual(await complete(grouped), { calls });
  const { body, proof } = nativeRequest(next, prompt, model);
  const payload = JSON.parse(body);
  assert.deepEqual(payload.messages, [
    { role: 'system', content: system }, { role: 'user', content: prompt },
    { role: 'assistant', content: null, tool_calls: calls.map(c => ({
      id: c.nativeId, type: 'function', function: { name: fn.name, arguments: JSON.stringify(c.args) },
    })) },
    ...results.map(r => ({ role: 'tool', tool_call_id: r.nativeId, content: r.content })),
  ]);
  assert.deepEqual(payload.tools, [{ type: 'function', function: fn }]);
  assert.equal(proof.loadedHash, createHash('sha256').update(system).digest('hex'));
  assert.equal(proof.payloadDigest, nativeRequest(Object.fromEntries(Object.entries(next).reverse()), prompt, model).proof.payloadDigest);
  assert.deepEqual(await complete(event({ content: '分析结果' }, 'stop') + done), { answer: '分析结果' });
  for (const invalid of [
    { ...next, groups: [{ calls, results: results.toReversed() }] },
    { ...next, groups: [{ calls, results: results.slice(1) }] },
    { ...next, prompt: 'different' }, { ...next, previous_response_id: 'private' },
    { ...next, tools: [fn, fn] }, { ...next, history: [{ prompt, answer: 'ok', tools: ['local'] }] },
  ]) assert.throws(() => nativeRequest(invalid, prompt, model));
});

test('N04/H04: incomplete groups, conflicting native ids and invalid arguments fail closed', async () => {
  const group = (...parts) => event({ tool_calls: parts }, 'tool_calls') + done;
  for (const invalid of [
    grouped.replace(done, ''), grouped.replace('"finish_reason":"tool_calls"', '"finish_reason":"stop"'),
    grouped.replace('call-B', 'call-A'), grouped.replace(fn.name, 'private'), grouped + done,
    group(begin(1, '{}')), group(begin(0, '{"query":1,"\\u0071uery":2}')),
    group(begin(0, '{"x":{"x":1,"x":2}}')), group(begin(0, '[')), group(begin(0, '[]')),
    event({ content: 'partial' }, 'length') + done, event({ content: '[[AGENTBRIDGE_PROPOSE:{}]]' }, 'stop') + done,
  ]) await assert.rejects(complete(invalid));
});

// Optional compatibility probe: use an installed SDK and an isolated, local fake model.
const sdkModule = process.env.AGENTBRIDGE_TEST_OPENCLAW_SSRF_MODULE;
test('N01: pinned OpenClaw guarded fetch transports native SSE without an implicit HTTP retry', {
  skip: !sdkModule && 'Provide the installed ssrf-runtime module path for the SDK probe',
}, async t => {
  const sdk = await import(sdkModule);
  const received = [];
  const server = createServer(async (req, res) => {
    let body = '';
    for await (const chunk of req) body += chunk;
    received.push(JSON.parse(body));
    if (received.length === 1) return res.writeHead(429).end();
    res.writeHead(200, { 'Content-Type': 'text/event-stream' });
    res.end(received.length === 2 ? grouped : event({ content: '分析结果' }, 'stop') + done);
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => { server.closeAllConnections(); server.close(); });
  const origin = 'http://127.0.0.1:' + server.address().port;
  const send = async view => {
    const { body, allowed } = nativeRequest(view, prompt, model);
    const { response, release } = await sdk.fetchWithSsrFGuard({
      url: origin + '/v1/chat/completions', policy: { allowedOrigins: [origin] },
      maxRedirects: 0, capture: false, signal: AbortSignal.timeout(5000),
      init: { method: 'POST', body, redirect: 'error', headers: { 'Content-Type': 'application/json' } },
    });
    try {
      if (response.status === 429) return 429;
      return await readNativeCompletion(response, allowed);
    } finally {
      await release();
    }
  };
  assert.equal(await send(first), 429);
  assert.equal(received.length, 1);
  assert.deepEqual(await send(first), { calls });
  assert.deepEqual(await send(next), { answer: '分析结果' });
  assert.deepEqual(received.map(r => r.messages.map(m => m.role)), [
    ['system', 'user'], ['system', 'user'], ['system', 'user', 'assistant', 'tool', 'tool'],
  ]);
});

const provider = 'agentbridge-shared';
const toolRoute = { model: provider + '/' + model, mode: 'nativeStep', protocol: 'chat' };
const initial = { mode: 'shared', history: [], turnId: 'turn', snapshotId: 's1', streamable: false, toolSession: first };
const continuation = { mode: 'continue', turnId: 'turn', snapshotId: 's2', toolSession: next };
const terminal = event({ content: '分析结果' }, 'stop') + done;
const scope = { endpointKey: 'workspace:user', runId: 'shared:1', requestKey: 'shared:1' };

async function pilot(options = {}) {
  const seen = [], bodies = [], requests = [];
  const frames = options.frames ?? [stream(grouped), stream(terminal)];
  const selected = { id: model, provider, api: 'openai-completions', baseUrl: 'http://127.0.0.1:5555/v1' };
  const target = { ...selected, models: [{ id: model }], apiKey: 'unit-test' };
  const client = { async callTool(tool, { action, data }, { retry }) {
    seen.push({ action, data });
    assert.equal(tool, 'agentbridge_host_conversation');
    assert.deepEqual(retry, { delaysMs: [] });
    if (action === 'open') return options.open ?? initial;
    if (action === 'check' && options.check) return options.check(data, target);
    if (action === 'toolStep') return options.step ? options.step(data) : continuation;
    if (action === 'toolStatus') return options.status(data);
    return { allowed: action !== options.reject };
  } };
  const ticket = await openConversation({ scope: options.scope ?? scope, client, message: options.message ?? prompt,
    active: () => true, toolRoute: options.disable ? undefined : toolRoute });
  const actions = () => seen.map(item => item.action);
  if (ticket.mode === 'stop') return { answer: ticket.reason, actions: actions() };
  assert.equal(typeof ticket.nativeReply, 'function');
  assert.equal(await ticket.finish('unapproved'), false);
  assert.equal(await ticket.check(1), false);
  let adapter, releases = 0;
  registerConversationProvider({
    config: { models: { providers: { [provider]: target } } },
    registerProvider(p) { adapter = p; },
  }, {
    modelId: model, tickets: new Map([['sid', ticket]]),
    loadSdk: async () => ({ async fetchWithSsrFGuard(options) {
      requests.push(options);
      bodies.push(JSON.parse(options.init.body));
      return { response: frames.shift(), release: async () => { releases++; } };
    } }),
  });
  const run = adapter.wrapStreamFn({ streamFn: assert.fail });
  const result = run(selected, { messages: [{ role: 'user', content: 'private-history' }],
    tools: [{ name: 'private-tool' }] }, { sessionId: 'sid', onPayload: assert.fail });
  const answer = (await result.result()).content[0].text;
  const events = await Array.fromAsync(result);
  assert.deepEqual(events.filter(e => e.type === 'text_delta').map(e => e.delta), [answer]);
  assert.doesNotMatch(JSON.stringify([events, bodies]), /private-|shared:1|catalogRevision|toolStep|payloadDigest|unit-test/);
  assert.equal(requests.length, releases);
  assert.ok(requests.every(r => r.capture === false && r.maxRedirects === 0 && r.init.redirect === 'error'));
  assert.ok(bodies.every(b => b.model === model));
  return { answer, seen, actions: actions(), bodies };
}

test('/once keeps the raw intake outside model history and rejects a substituted native prompt', async () => {
  const message = '/once noFetch,noSend ' + prompt;
  const options = { message, scope: { ...scope, endpointKey: 'telegram:*:7', requestKey: 'tg:*:7:1' } };
  const result = await pilot(options);
  assert.equal(result.answer, '分析结果');
  assert.equal(result.seen[0].data.message, message);
  assert.equal(result.bodies.length, 2);
  for (const body of result.bodies) assert.equal(body.messages[1].content, prompt);
  assert.equal((await pilot({ ...options, message: message + 'X' })).answer, UNAVAILABLE);
  assert.equal((await pilot({ ...options, open: { ...initial, toolSession: undefined } })).answer, UNAVAILABLE);
});

test('native model loop checks each HTTP attempt and commits only the final answer', async () => {
  const { actions, answer, seen, bodies } = await pilot({
    frames: [new Response(null, { status: 429 }), stream(grouped), stream(terminal)],
  });
  assert.equal(answer, '分析结果');
  assert.deepEqual(actions, ['open', 'check', 'check', 'toolStep', 'check', 'finish']);
  const [open, one, two, step, three, finish] = seen.map(c => c.data);
  assert.deepEqual(open.toolRoute, toolRoute);
  assert.equal(open.toolProtocol, 1);
  assert.deepEqual(one, { ...scope, turnId: 'turn', snapshotId: 's1', attempt: 1, ...nativeRequest(first, prompt, model).proof });
  assert.deepEqual(two, { ...one, attempt: 2 });
  assert.deepEqual(step, { ...two, batchId: step.batchId, calls: step.calls });
  assert.ok(step.batchId && step.calls.every(c => c.callId));
  assert.equal(new Set(step.calls.map(c => c.callId)).size, 2);
  assert.deepEqual(step.calls.map(({ callId, ...rest }) => rest), calls);
  assert.deepEqual(three, { ...one, snapshotId: 's2', attempt: 3, ...nativeRequest(next, prompt, model).proof });
  assert.deepEqual(finish, { ...three, answer });
  assert.deepEqual(bodies, [first, first, next].map(s => JSON.parse(nativeRequest(s, prompt, model).body)));
});

test('waiting or lost reply polls the original ids and finishes direct with only the new snapshot', async () => {
  for (const step of [() => ({ mode: 'waiting' }), () => { throw new Error('disconnected'); }]) {
    const { actions, answer, seen, bodies } = await pilot({ step, status: () => ({
      mode: 'direct', turnId: 'turn', snapshotId: 's3', directReply: '请到可信卡确认',
    }) });
    assert.deepEqual(actions, ['open', 'check', 'toolStep', 'toolStatus', 'finish']);
    assert.equal(answer, '请到可信卡确认');
    assert.equal(bodies.length, 1);
    assert.deepEqual(seen[3].data, seen[2].data);
    assert.deepEqual(seen[4].data, { ...seen[1].data, snapshotId: 's3', answer });
  }
});

test('final_only sends no tools, never accepts a new call or releases uncommitted text', async () => {
  const step = () => ({ ...continuation, mode: 'final_only', toolSession: { ...next, tools: [] } });
  const result = await pilot({ step });
  assert.equal(result.answer, '分析结果');
  assert.ok(!('tools' in result.bodies[1]) && !('tool_choice' in result.bodies[1]));
  for (const options of [
    { step, frames: [stream(grouped), stream(grouped)] }, { reject: 'finish' },
    { step: () => ({ ...continuation, snapshotId: 's1' }) },
    { step: () => ({ ...continuation, turnId: 'other' }) },
    { step: () => ({ ...continuation, toolSession: { ...next, groups: [{ calls: calls.toReversed(), results: results.toReversed() }] } }) },
    { step: () => ({ mode: 'stop' }) }, { frames: [stream(grouped.replace(done, ''))] },
  ]) {
    const failed = await pilot(options);
    assert.equal(failed.answer, UNAVAILABLE);
    assert.equal(failed.actions.at(-1), 'stop');
    assert.ok(failed.actions.filter(a => a === 'toolStep').length <= 1);
  }
});

test('no physical request after any denial, target rotation or route downgrade', async () => {
  const check = ({ attempt }) => ({ allowed: attempt === 1 });
  for (const frames of [[new Response(null, { status: 429 })], [stream(grouped)]]) {
    const result = await pilot({ frames, check });
    assert.equal(result.answer, UNAVAILABLE);
    assert.equal(result.bodies.length, 1);
    assert.equal(result.actions.at(-1), 'stop');
  }
  const rotated = await pilot({ check: (_, target) => { target.apiKey = 'rotated'; return { allowed: true }; } });
  assert.equal(rotated.bodies.length, 0);
  for (const options of [
    { disable: true }, { open: { ...initial, streamable: true } }, { open: { ...initial, skillSystem: 'mixed' } },
    { open: { ...initial, toolSession: { ...first, prompt: 'changed' } } },
  ]) assert.deepEqual(await pilot(options), { answer: UNAVAILABLE, actions: ['open', 'stop'] });
});

test('native route follows newly disclosed documents beyond eight calls with compacted history', async () => {
  const read = { name: 'yuque_document_read', description: '读文档', parameters: {
    type: 'object', properties: { document: { type: 'string' } }, required: ['document'], additionalProperties: false,
  } };
  const expected = [fn, ...Array(10).fill(read)].map((tool, i) => ({
    nativeId: 'doc-' + i, key: tool.name, args: i ? { document: 'D' + i } : { query: '安装手册' },
  }));
  const frames = expected.map(c => stream(event({ tool_calls: [
    { index: 0, type: 'function', id: c.nativeId, function: { name: c.key, arguments: JSON.stringify(c.args) } },
  ] }, 'tool_calls') + done));
  frames.push(stream(terminal));
  const step = ({ calls, step }) => {
    const [{ callId, ...call }] = calls;
    assert.deepEqual(call, expected[step - 1]);
    const content = step === expected.length ? '第十篇证据' : 'D' + step;
    return { ...continuation, snapshotId: 's' + (step + 1), toolSession: { ...first,
      step: step + 1, tools: [read], groups: [{ calls: [call], results: [{ nativeId: call.nativeId, content }] }],
    } };
  };
  const result = await pilot({ frames, step });
  assert.equal(result.answer, '分析结果');
  assert.equal(result.bodies.length, 12);
  assert.equal(result.bodies.at(-1).messages.at(-1).content, '第十篇证据');
  assert.ok(result.bodies.slice(1).every(b => b.tools[0].function.name === read.name));
});

test('native schema and arguments preserve exact half hours across request digests', async () => {
  const hours = { type: 'number', minimum: 0.5, maximum: 16 };
  const tool = { ...fn, parameters: { type: 'object', properties: { hours } } };
  const request = nativeRequest({ ...first, tools: [tool] }, prompt, model, 'responses');
  assert.deepEqual(JSON.parse(request.body).tools[0].parameters.properties.hours, hours);
  const response = await complete(event({ tool_calls: [begin(0, '{"hours":7.5}')] }, 'tool_calls') + done);
  assert.equal(response.calls[0].args.hours, 7.5);
  for (const value of [0.123, 1e-12, Number.MAX_SAFE_INTEGER + 1, Infinity]) {
    assert.throws(() => nativeRequest({ ...first, tools: [{ ...tool, parameters: {
      type: 'object', properties: { hours: { ...hours, maximum: value } },
    } }] }, prompt, model));
  }
});

test("approved native pages remain paired with the same question through a tool group", () => {
  const image = Buffer.from([255,216,255,10,12]).toString("base64");
  const materials = [{text:"PDF 第 2 页",image}, {text:"表 1",image:""}];
  for (const protocol of ["chat","responses"]) {
    const snapshot = {...next, materials};
    const {body,proof} = nativeRequest(snapshot, prompt, model, protocol);
    const {messages,input} = JSON.parse(body);
    const current = (messages || input).find(m => m.role === "user");
    const parts = current.content;
    assert.deepEqual(parts.map(p => p.text), [prompt, "PDF 第 2 页", undefined, "表 1"]);
    assert.equal(parts[2].image_url.url || parts[2].image_url, "data:image/jpeg;base64," + image);
    assert.notEqual(proof.payloadDigest, nativeRequest(next, prompt, model, protocol).proof.payloadDigest);
    for (const invalid of [[], [{text:"1",image:"https://test.invalid/"}], [{...materials[0],extra:1}]])
      assert.throws(()=>nativeRequest({...snapshot,materials:invalid},prompt,model,protocol));
  }
});
