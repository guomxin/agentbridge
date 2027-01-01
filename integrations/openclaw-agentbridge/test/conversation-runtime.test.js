import assert from 'node:assert/strict';
import test from 'node:test';
import { nativeRequest } from '../lib/conversation-native.js';
import { readResponses } from '../lib/conversation-responses.js';
const RUNTIME_MODEL = 'openai/gpt-5.6-luna';
import { loadRuntimeSdk, runtimeNativeReply } from '../lib/conversation-runtime.js';
import { capability } from '../lib/conversation-page.js';

const model = RUNTIME_MODEL.split('/')[1];
const tool = { name: 'search', description: '查询', parameters: { type: 'object' } };
const view = { version: 1, step: 1, catalogRevision: 'rev', history: [{ prompt: 'prior', answer: 'response' }],
  system: 'central', prompt: 'question', tools: [tool], groups: [] };
const request = options => nativeRequest({ ...view, ...options }, view.prompt, model, 'responses');
const items = [1, 2].map(n => ({ type: 'function_call', name: 'search', id: 'fc_' + n, call_id: 'call_' + n,
  arguments: JSON.stringify({ n }), status: 'completed' }));
const message = { type: 'message', role: 'assistant', status: 'completed', id: 'msg_a',
  content: [{ type: 'output_text', text: 'answer' }] };

function events(output = items) {
  const frames = [];
  for (const [index, item] of output.entries()) {
    const push = (name, data) => frames.push({ type: 'response.' + name, output_index: index, ...data });
    const call = item.type === 'function_call';
    push('output_item.added', { item: { ...item, ...(call ? { arguments: '' } : {}), status: 'in_progress' } });
    if (call) {
      push('function_call_arguments.delta', { item_id: item.id, delta: item.arguments });
      push('function_call_arguments.done', { item_id: item.id, arguments: item.arguments });
    }
    push('output_item.done', { item });
  }
  frames.push({ type: 'response.metadata' }, {
    type: 'response.completed', response: { model, id: 'resp', status: 'completed', output },
  });
  return frames;
}

const response = frames => new Response(Buffer.from(frames.map(f =>
  'event: ' + f.type + '\r\ndata: ' + JSON.stringify(f) + '\r\n\r\n').join('')));
const parse = (frames, tools = [tool.name]) => readResponses(response(frames), model, new Set(tools), {});

test('N01/N04: Responses preserves two same-name call ids, ordered results and central-only context', async () => {
  const { calls } = await parse(events([message, ...items]));
  assert.deepEqual(calls, [1, 2].map(n => ({ nativeId: 'call_' + n, key: 'search', args: { n } })));
  const results = calls.map(({ nativeId }) => ({ nativeId, content: 'for ' + nativeId }));
  const { body } = request({ groups: [{ calls, results }] });
  assert.deepEqual(JSON.parse(body), {
    model, stream: true, store: false, instructions: 'central', tools: [{ type: 'function', ...tool, strict: false }],
    tool_choice: 'auto', parallel_tool_calls: true,
    input: [{ role: 'user', content: 'prior' }, { role: 'assistant', content: 'response' },
      { role: 'user', content: 'question' },
      ...items.map(({ name, arguments: args, call_id }) => ({ type: 'function_call', name, arguments: args, call_id })),
      ...results.map(r => ({ type: 'function_call_output', call_id: r.nativeId, output: r.content }))],
  });
  const final = JSON.parse(request({ tools: [] }).body);
  assert.ok(!('tools' in final || 'tool_choice' in final || 'parallel_tool_calls' in final));
  await assert.rejects(parse(events(), []));
  assert.deepEqual(await parse(events([message]), []), { answer: 'answer' });
});

test('N08/H04: discard incomplete, ambiguous, repaired, mismatched or off-catalog provider output', async () => {
  const frames = events();
  const altered = [
    frames.slice(0, -1), [...frames, frames[0]],
    frames.filter(f => !f.type.endsWith('arguments.done')),
    frames.with(1, { ...frames[1], item_id: items[1].id }),
    frames.with(1, { ...frames[1], delta: '{}' }),
    frames.with(-1, { ...frames.at(-1), response: { ...frames.at(-1).response, output: items.toReversed() } }),
    frames.with(-1, { ...frames.at(-1), response: { ...frames.at(-1).response, model: 'other' } }),
    frames.with(-1, { ...frames.at(-1), response: { ...frames.at(-1).response, status: 'incomplete' } }),
    events([{ ...message, content: [{ type: 'refusal', text: 'no' }] }]),
  ];
  for (const change of [{ arguments: '{"n":1' }, { arguments: '{"n":1,"\\u006e":2}' }, { arguments: '[]' },
    { id: 'fc_2' }, { call_id: 'call_2' }, { namespace: 'private' }, { name: 'other' }, { type: 'web_search_call' }]) {
    altered.push(events([{ ...items[0], ...change }, items[1]]));
  }
  for (const bad of altered) await assert.rejects(parse(bad));
});

test('Responses stream accepts omitted added arguments with direct output_item.done and still rejects prefilled added args', async () => {
  const directFrames = [
    { type: 'response.output_item.added', output_index: 0,
      item: { type: 'function_call', name: 'search', id: 'fc_1', call_id: 'call_1', status: 'in_progress' } },
    { type: 'response.output_item.done', output_index: 0, item: items[0] },
    { type: 'response.completed', response: { model, id: 'resp', status: 'completed', output: [items[0]] } },
  ];
  const { calls } = await parse(directFrames);
  assert.deepEqual(calls, [{ nativeId: 'call_1', key: 'search', args: { n: 1 } }]);
  const prefilled = [
    { ...directFrames[0], item: { ...directFrames[0].item, arguments: '{"n":1}' } },
    ...directFrames.slice(1),
  ];
  await assert.rejects(parse(prefilled));
});

const baseUrl = 'https://chatgpt.com/backend-api/codex';
const sdkFile = process.env.AGENTBRIDGE_TEST_OPENCLAW_SSRF_MODULE;
const endpoint = baseUrl + '/responses';
async function exercise({ change, fail, deny, useSdk, twice, firstResponse, active = () => true, control,
  materials, config = {}, onCheck }) {
  const actions = [], logs = [], requests = [];
  const api = { runtime: { version: '2026.7.1', config: { current: () => config }, llm: { complete: assert.fail } },
    logger: { info: line => logs.push(line) } };
  const { body, allowed } = request(materials ? { materials } : {});
  let count = 0;
  class Stub {
    constructor(opts) {
      this.responses = { create: (data, { signal }) => ({ asResponse: () => {
        const out = { url: endpoint, method: 'POST', body: JSON.stringify(data), signal,
          headers: { authorization: 'Bearer ' + opts.apiKey, accept: 'text/event-stream', 'content-type': 'application/json' } };
        change?.(out);
        return opts.fetch(out.url, out);
      } }) };
    }
  }
  const sdk = {
    OpenAI: Stub, resolveDefaultAgentId: () => 'main', resolveProviderRequestHeaders: () => ({}),
    getModelProviderRequestTransport: () => undefined, shouldUseEnvHttpProxyForUrl: () => false,
    async prepareSimpleCompletionModelForAgent(options) {
      assert.equal(options.agentId, 'main');
      assert.equal(options.modelRef, undefined);
      const result = { model: { id: model, provider: 'openai', api: 'openai-chatgpt-responses', baseUrl },
        selection: { agentDir: 'dir', provider: 'openai', modelId: model },
        auth: { apiKey: 'unit-secret', mode: 'oauth', profileId: 'profile', source: 'profile:profile' } };
      fail?.(result, ++count);
      return result;
    },
    async fetchWithSsrFGuard(opts) {
      actions.push('send');
      requests.push(opts);
      const res = firstResponse && requests.length === 1 ? firstResponse(opts.signal) : response(events([message]));
      return { response: res, release: async () => actions.push('release') };
    },
  };
  if (useSdk) sdk.OpenAI = (await loadRuntimeSdk(sdkFile)).OpenAI;
  const ticket = { ...control, async nativeReply(pinned, send) {
    assert.equal(pinned, RUNTIME_MODEL);
    const run = () => send(body, allowed, async () => {
      actions.push('check');
      onCheck?.();
      if (deny && requests.length) throw Object.assign(new Error('denied'), { code: 'ECONNRESET' });
    });
    const value = await run();
    return twice ? run() : value;
  } };
  let result;
  try { result = await runtimeNativeReply(api, RUNTIME_MODEL, ticket, active, async () => sdk); }
  catch { result = 'stopped'; }
  assert.doesNotMatch(JSON.stringify(logs), /unit-secret|profile|central|question|response"|answer/);
  for (const opts of requests) {
    assert.equal(opts.url, endpoint);
    assert.equal(opts.maxRedirects, 0);
    assert.equal(opts.capture, false);
    assert.equal(opts.init.body, body);
    assert.equal(opts.init.redirect, 'error');
    assert.deepEqual(opts.policy.hostnameAllowlist, ['chatgpt.com']);
    assert.equal(opts.policy.allowPrivateNetwork, undefined);
  }
  return { result, actions };
}

test('shared image pages follow the pinned model on every attempt, including after authorization', async () => {
  const selected = { id: model, input: ['text', 'image'] };
  const config = { models: { providers: { openai: { models: [selected] } } } };
  const image = Buffer.from([255,216,255,10,12]).toString('base64');
  const materials = [{ text: '正文', image }];
  const sent = ['check', 'send', 'release'];
  const vision = r => { r.model.input = ['text', 'image']; };
  assert.equal(capability({ config }, RUNTIME_MODEL).images, true);
  assert.deepEqual(await exercise({ config, materials, fail: vision }), { result: { answer: 'answer' }, actions: sent });
  for (const input of [undefined, ['text'], 'no-image']) {
    assert.deepEqual(await exercise({ config, materials, fail: r => { r.model.input = input; } }),
      { result: 'stopped', actions: [] });
  }
  assert.deepEqual(await exercise({ config, materials, twice: true, fail: (r,n) => { if (n === 1) vision(r); } }),
    { result: 'stopped', actions: sent });
  assert.deepEqual(await exercise({ config, materials, fail: vision, onCheck: () => { selected.input = ['text']; } }),
    { result: 'stopped', actions: ['check'] });
  for (const input of [undefined, ['text'], 'no-image']) {
    selected.input = input;
    assert.equal(capability({ config }, RUNTIME_MODEL).images, false);
    assert.deepEqual(await exercise({ config, materials, fail: vision }), { result: 'stopped', actions: [] });
    assert.deepEqual(await exercise({ config, materials: [{ text: '正文', image: '' }] }),
      { result: { answer: 'answer' }, actions: sent });
  }
});

test('H01: foreign routes, injected continuation or credentials stop before check or egress', async () => {
  for (const change of [r => r.url += '?other', r => r.method = 'GET', r => r.headers.authorization = 'Bearer other',
    r => r.body = JSON.stringify({ ...JSON.parse(r.body), previous_response_id: 'private' })]) {
    assert.deepEqual(await exercise({ change }), { result: 'stopped', actions: [] });
  }
  for (const fail of [r => r.model.baseUrl += '/', r => r.selection.modelId = 'different', r => r.auth.mode = 'api-key',
    r => r.auth.source = 'other', r => r.model.headers = { Cookie: 'private' }, r => r.model.api = 'openai-responses']) {
    assert.deepEqual(await exercise({ fail }), { result: 'stopped', actions: [] });
  }
  assert.deepEqual(await exercise({ twice: true, fail: (r, n) => { if (n === 2) r.auth.apiKey = 'changed'; } }),
    { result: 'stopped', actions: ['check', 'send', 'release'] });
});

test('N07: installed SDK retries a transient error, stops on changed identity, denial or unbounded wait',
  { skip: !sdkFile }, async () => {
    const sent = ['check', 'send', 'release'];
    const firstResponse = () => new Response(null, { status: 429, headers: { 'retry-after-ms': '1' } });
    const options = { firstResponse, useSdk: true };
    assert.deepEqual(await exercise(options), { result: { answer: 'answer' }, actions: [...sent, ...sent] });
    assert.deepEqual(await exercise({ ...options, firstResponse: () => {
      throw new TypeError('connection closed', { cause: { code: 'ECONNRESET' } });
    } }), { result: { answer: 'answer' }, actions: ['check', 'send', ...sent] });
    assert.deepEqual(await exercise({ ...options, firstResponse: () => new Response(null,
      { status: 503, headers: { 'retry-after-ms': '0', 'retry-after': '86400' } }) }),
      { result: { answer: 'answer' }, actions: [...sent, ...sent] });
    assert.deepEqual(await exercise({ ...options, deny: true }), { result: 'stopped', actions: [...sent, 'check'] });
    assert.deepEqual(await exercise({ ...options, fail: (r, n) => { if (n === 2) r.auth.apiKey = 'changed'; } }),
      { result: 'stopped', actions: sent });
    assert.deepEqual(await exercise({ ...options, firstResponse: () => new Response(null,
      { status: 429, headers: { 'retry-after': '86400' } }) }), { result: 'stopped', actions: sent });
    assert.deepEqual(await exercise({ ...options, firstResponse: () => new Response(null, { status: 307 }) }),
      { result: 'stopped', actions: sent });
  });


test('only an explicitly tool-free response may preview output text', async () => {
  const frames = events([message]);
  frames.splice(1, 0, {type:'response.output_text.delta', output_index:0, item_id:message.id, delta:'answer'});
  for (const tools of [[], [tool.name]]) {
    const seen = [];
    const result = await readResponses(response(frames), model, new Set(tools), {}, value => seen.push(value));
    assert.equal(result.answer, 'answer');
    assert.deepEqual(seen, tools.length ? [] : ['answer']);
  }
});


for (const trigger of ['route', 'stop', 'central']) {
  test('stopping an in-flight native response aborts transport and releases once: ' + trigger, async () => {
    const stop = new AbortController();
    let current = true, probes = 0, aborted = false, fallback;
    const control = { generationSignal: stop.signal, async generationStatus() { probes++; return false; } };
    const firstResponse = signal => new Response(new ReadableStream({
      start(stream) {
        const end = () => stream.error(new Error('transport ended'));
        fallback = setTimeout(end, 4500);
        signal.addEventListener('abort', () => {
          aborted = true;
          clearTimeout(fallback);
          end();
        }, { once: true });
        setImmediate(() => {
          if (trigger === 'route') current = false;
          if (trigger === 'stop') stop.abort();
        });
      },
    }));
    const { result, actions } = await exercise({ firstResponse, active: () => current, control });
    assert.equal(result, 'stopped');
    assert.equal(aborted, true);
    assert.deepEqual(actions, ['check', 'send', 'release']);
    assert.equal(probes, trigger === 'central' ? 1 : 0);
  });
}
