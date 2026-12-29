// tests/test_native_openclaw_yuque.py drives the local MCP app and model transport.
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { createInterface } from 'node:readline';
import { createAgentBridgeMcpClient } from '../../integrations/openclaw-agentbridge/lib/mcp-client.js';
import { assertAcceptedHostNegotiation, hostRegistrationMeta } from '../../integrations/openclaw-agentbridge/lib/host-contract.js';
import { registerConversations } from '../../integrations/openclaw-agentbridge/lib/conversation.js';
import { registerConversationProvider } from '../../integrations/openclaw-agentbridge/lib/conversation-provider.js';
import { conversationCall, digest, UNAVAILABLE } from '../../integrations/openclaw-agentbridge/lib/conversation-turn.js';
import { TelegramReferenceReply } from '../../integrations/openclaw-agentbridge/lib/telegram-reference-reply.js';

const lines = createInterface({ input: process.stdin });
const replies = lines[Symbol.asyncIterator]();
async function exchange(payload) {
  process.stdout.write(JSON.stringify(payload) + '\n');
  const line = await replies.next();
  assert.equal(line.done, false);
  return JSON.parse(line.value);
}

const client = createAgentBridgeMcpClient({
  endpoint: { url: 'https://synthetic.invalid/mcp', timeoutSeconds: 10 },
  tokenEnv: 'LOCAL_ONLY', env: { LOCAL_ONLY: 'synthetic' },
  async fetchImpl(_url, { body }) {
    return Response.json(await exchange({ rpc: JSON.parse(body) }));
  },
});

const runtimeBase = 'https://chatgpt.com/backend-api/codex';

async function fakeFetch(expected, { init, url, maxRedirects, capture }) {
  assert.equal(url, expected);
  assert.equal(init.method, 'POST');
  assert.equal(maxRedirects, 0);
  assert.equal(capture, false);
  const data = await exchange({ model: JSON.parse(init.body) });
  const response = data.status === 429
    ? Response.json({ error: { message: 'fixture throttled' } }, { status: 429, headers: { 'retry-after-ms': '1' } })
    : new Response(data, { headers: { 'Content-Type': 'text/event-stream' } });
  return { response, release: async () => {} };
}

async function loadRuntimeSdk() {
  const { OpenAI } = createRequire(process.env.AGENTBRIDGE_TEST_OPENCLAW_SSRF_MODULE)('openai');
  return {
    OpenAI,
    fetchWithSsrFGuard: options => fakeFetch(runtimeBase + '/responses', options),
    resolveDefaultAgentId: () => 'main',
    getModelProviderRequestTransport: () => undefined,
    resolveProviderRequestHeaders: () => ({}),
    shouldUseEnvHttpProxyForUrl: () => false,
    prepareSimpleCompletionModelForAgent: async () => ({
      selection: { provider: 'openai', modelId: 'gpt-5.6-luna', agentDir: '/synthetic' },
      model: { provider: 'openai', id: 'gpt-5.6-luna', api: 'openai-chatgpt-responses', baseUrl: runtimeBase },
      auth: { mode: 'oauth', apiKey: 'fixture', profileId: 'openai:fixture', source: 'profile:openai:fixture' },
    }),
  };
}

function telegramReply(api, router, sharedState, sessionKey, sent) {
  api.runtime.channel = { outbound: { loadAdapter: async () => ({
    async sendPayload({ text, to, replyToId }) {
      assert.equal(to, '7');
      assert.equal(replyToId, '42');
      sent.push(text);
      return { messageId: '43', chatId: '7' };
    },
  }) } };
  return new TelegramReferenceReply({
    api, router, sharedState, store: null,
    reference: { identity: router.resolvePinnedSession, fingerprint: () => 'isolated' },
    coordinator: {
      sessionRoutes: new Map([[sessionKey, { channel: 'telegram', to: '7', accountId: 'default' }]]),
      withNativeDirectDelivery: async (_, send) => send(),
    },
    loadSessionSdk: async () => ({
      resolveStorePath: () => '/synthetic', getSessionEntry: () => ({ sessionId: 'isolated' }),
      resolveSendPolicy: () => 'allow',
    }),
  });
}

async function run({ message, endpoint, key, channel, runtime }) {
  globalThis.fetch = assert.fail;
  if (runtime) {
    try {
      createRequire(process.env.AGENTBRIDGE_TEST_OPENCLAW_SSRF_MODULE).resolve('openai');
    } catch (error) {
      if (error.code === 'MODULE_NOT_FOUND') return { missingOpenAI: true };
      throw error;
    }
  }
  const tg = channel === 'telegram';
  const sessionKey = tg ? 'agent:main:telegram:direct:7' : 'agent:main:agentbridge-workspace:direct:entry';
  const binding = { key: endpoint, channel, accountId: 'default', senderId: '7' };
  const router = { enabled: true, resolvePinnedSession: () => ({ bound: true, client, binding }),
    endpointKeyForSession: () => endpoint };
  const provider = runtime ? 'openai' : 'agentbridge-shared', modelId = runtime ? 'gpt-5.6-luna' : 'test-model';
  const model = { id: modelId, provider, api: 'openai-completions', baseUrl: 'https://synthetic.invalid/v1' };
  const hooks = {}, sharedState = {}, sent = [];
  let textCompletions = 0;
  const api = {
    config: {
      channels: { telegram: { botToken: '42:fixture' } },
      agents: { defaults: { model: provider + '/' + modelId } },
      ...(runtime ? {} : {
        plugins: { slots: { contextEngine: 'agentbridge-interactions' } },
        models: { providers: { [provider]: { ...model, apiKey: 'unit-test', models: [{ id: modelId }] } } },
      }),
    },
    runtime: {
      version: '2026.7.1',
      config: { current: () => api.config },
      llm: { complete() { textCompletions++; assert.fail('no text fallback'); } },
    },
    on(name, fn) { hooks[name] = fn; },
    registerContextEngine(name, factory) { hooks.engine = factory(); },
    registerProvider(adapter) { hooks.provider = adapter; },
    logger: { warn() {}, info() {} },
  };
  const plugin = registerConversations(api, { router, sharedState, ...(runtime ? {
    runtimeModel: provider + '/' + modelId, loadRuntimeSdk,
    telegramReferenceReply: tg ? telegramReply(api, router, sharedState, sessionKey, sent) : undefined,
  } : { modelId }) });
  const { tickets } = sharedState.conversations;
  if (!runtime) {
    // Instantiate the same provider with local model transport and the actual one-use tickets.
    const fetchWithSsrFGuard = options => fakeFetch('https://synthetic.invalid/v1/chat/completions', options);
    registerConversationProvider(api, { modelId, tickets, loadSdk: async () => ({ fetchWithSsrFGuard }) });
  }
  assertAcceptedHostNegotiation(await client.callTool('agentbridge_host_register', {}, { meta: hostRegistrationMeta() }));
  if (!tg) {
    assert.ok(await plugin.bind({ client, binding, sessionKey, endpointKey: endpoint, turnRef: key, message }));
  } else {
    const source = { sessionKey, senderId: '7', from: 'telegram:7', messageId: '42', content: message,
      timestamp: Math.floor(Date.now() / 1000) + 2 };
    const context = { channelId: 'telegram', sessionKey, conversationId: 'telegram:7', accountId: 'default' };
    assert.ok(plugin.capture(source, context, assert.fail));
    const inbound = { sessionKey, sendPolicy: 'allow', ctx: {
      MessageSid: '42', SessionKey: sessionKey, ChatType: 'direct', AccountId: 'default',
      From: 'telegram:7', RawBody: message,
    } };
    const dispatched = await plugin.telegram(inbound, { dispatcher: { sendFinalReply: assert.fail } }, assert.fail);
    if (runtime) {
      assert.deepEqual(dispatched, { handled: true, queuedFinal: true, counts: { tool: 0, block: 0, final: 1 } });
      assert.equal(sent.length, 1);
    } else assert.equal(dispatched, undefined);
  }
  const ctx = { sessionKey, sessionId: 'isolated', runId: key, modelId, modelProviderId: provider };
  const local = [{ role: 'user', content: 'private-history' }];
  const tools = [{ name: 'yuque_public_books_list', description: 'private-tool', execute: assert.fail }];
  let answer;
  if (runtime) {
    assert.equal(hooks.engine, undefined);
    assert.equal(hooks.provider, undefined);
    if (tg) answer = sent[0];
    else {
      const result = await plugin.beforeReply({ cleanedBody: message, messages: local, tools }, ctx, assert.fail);
      assert.equal(result.handled, true);
      answer = result.reply.text;
      if (answer !== UNAVAILABLE) {
        assert.equal(answer, '[AgentBridge 已隔离的共享文字]');
        const published = await exchange({ webPublication: true });
        assert.equal(published.state, 'final');
        answer = published.text;
      }
    }
    assert.equal(hooks.before_agent_run({ messages: local, tools }, ctx).outcome, 'block');
    assert.equal(textCompletions, 0);
  } else {
    assert.equal(await plugin.beforeReply({ cleanedBody: message }, ctx, assert.fail), undefined);
    answer = await controlledAnswer(hooks, ctx, message, tickets, model, local);
  }
  const record = hooks.before_message_write({ message: { role: 'assistant', content: answer } }, ctx);
  assert.ok(!JSON.stringify(record).includes(answer));
  plugin.end(ctx);
  assert.equal(tickets.size, 0);
  if (tg && !runtime) {
    const published = await plugin.delivery({ kind: 'final', payload: { text: answer } }, sessionKey, key);
    assert.deepEqual(published.payload, { text: answer, replyToId: '42' });
  } else if (!tg && answer !== UNAVAILABLE) {
    // Web publication uses the committed answer hash without Telegram presentation fields.
    const check = await conversationCall(client, 'deliver', {
      endpointKey: endpoint, requestKey: key, runId: key, answerHash: digest(answer.trim()),
    });
    assert.equal(check.allowed, true);
  }
  return { answer, stopped: answer === UNAVAILABLE };
}

async function controlledAnswer(hooks, ctx, message, tickets, model, local) {
  const { messages } = await hooks.engine.assemble({ ...ctx, messages: local });
  assert.deepEqual(messages, []);
  assert.equal(hooks.before_agent_run({ messages, prompt: message }, ctx).outcome, 'pass');
  const ticket = tickets.get(ctx.sessionId);
  assert.equal(typeof ticket.nativeReply, 'function');
  const stream = hooks.provider.wrapStreamFn({ streamFn: assert.fail });
  const reply = stream(model, { messages: local, tools: [{ name: 'private-tool' }] },
    { sessionId: ctx.sessionId, onPayload: assert.fail });
  const answer = (await reply.result()).content[0].text;
  const events = await Array.fromAsync(reply);
  assert.deepEqual(events.filter(e => e.type === 'text_delta').map(e => e.delta), [answer]);
  assert.doesNotMatch(JSON.stringify(events), /private-|tool_calls/);
  return answer;
}

try {
  const options = JSON.parse((await replies.next()).value);
  process.stdout.write(JSON.stringify({ report: await run(options) }) + '\n');
} finally {
  lines.close();
}
