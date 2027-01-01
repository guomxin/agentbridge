// Standard embedded Gateway only. Use the same default agent, provider auth
// and Responses client as OpenClaw's simple completion. Its outer onPayload
// runs once per generation, so gate the client's actual HTTP attempts here.
import { realpathSync } from 'node:fs';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';
import { readResponses } from './conversation-responses.js';
import { watchGeneration } from './conversation-native.js';

export const runtimeModelSupported = value => typeof value === 'string'
  && /^openai\/[A-Za-z0-9][A-Za-z0-9._-]{0,95}$/u.test(value);
export const acceptsImageInput = input => Array.isArray(input) && input.includes('image');

export function configuredImages(cfg, pinned) {
  const [provider, id] = pinned.split('/');
  const models = cfg?.models?.providers?.[provider]?.models;
  if (models != null && !Array.isArray(models)) return false;
  const selected = models?.filter(m => m?.id === id) ?? [];
  // Absent overrides use OpenClaw's built-in catalog. The actual resolved
  // model must still advertise image input before sending a single page.
  if (!selected.length) return runtimeModelSupported(pinned);
  return selected.length === 1 && acceptsImageInput(selected[0].input);
}
const BASE = 'https://chatgpt.com/backend-api/codex';
const URL = BASE + '/responses';

function check(ok) {
  if (!ok) throw new Error('Unverified OpenClaw model request');
}

// Resolve from the running Gateway, including when the plugin is loaded
// from a separate directory. Never pick an SDK from the user's workspace.
export async function loadRuntimeSdk(entry = process.argv[1]) {
  const gateway = createRequire(realpathSync(entry));
  const resolve = name => gateway.resolve('openclaw/plugin-sdk/' + name);
  const sdk = createRequire(resolve('simple-completion-runtime'));
  check(sdk('openai/version').VERSION === '6.45.0');
  const [config, simple, http, harness, proxy, guard] = await Promise.all([
    'config-runtime', 'simple-completion-runtime', 'provider-http',
    'agent-harness-runtime', 'fetch-runtime', 'ssrf-runtime',
  ].map(name => import(pathToFileURL(resolve(name)).href)));
  return {
    OpenAI: sdk('openai').OpenAI,
    resolveDefaultAgentId: config.resolveDefaultAgentId,
    prepareSimpleCompletionModelForAgent: simple.prepareSimpleCompletionModelForAgent,
    resolveProviderRequestHeaders: http.resolveProviderRequestHeaders,
    getModelProviderRequestTransport: harness.getModelProviderRequestTransport,
    shouldUseEnvHttpProxyForUrl: proxy.shouldUseEnvHttpProxyForUrl,
    withTrustedEnvProxyGuardedFetchMode: proxy.withTrustedEnvProxyGuardedFetchMode,
    fetchWithSsrFGuard: guard.fetchWithSsrFGuard,
  };
}

async function prepare(api, sdk, modelId, withImages) {
  check(api.runtime.version === '2026.7.1' && typeof api.runtime.llm?.complete === 'function');
  const cfg = api.runtime.config.current();
  const agentId = sdk.resolveDefaultAgentId(cfg);
  const { selection, model, auth } = await sdk.prepareSimpleCompletionModelForAgent({
    cfg, agentId, allowBundledStaticCatalogFallback: true, skipAgentDiscovery: true,
  });
  check(selection?.provider === 'openai' && selection.modelId === modelId && selection.agentDir
    && (!selection.runtimeProvider || selection.runtimeProvider === 'openai')
    && model?.provider === 'openai' && model.id === modelId
    && model.api === 'openai-chatgpt-responses' && model.baseUrl === BASE
    && (!withImages || acceptsImageInput(model.input))
    && !Object.keys(model.headers ?? {}).length && !sdk.getModelProviderRequestTransport(model)
    && ['oauth', 'token'].includes(auth?.mode) && auth.profileId && auth.source === 'profile:' + auth.profileId
    && (!selection.profileId || selection.profileId === auth.profileId)
    && typeof auth.apiKey === 'string' && auth.apiKey.trim() && !auth.apiKey.startsWith('oc-sent-v1-'));
  const headers = sdk.resolveProviderRequestHeaders({
    provider: model.provider, api: model.api, baseUrl: model.baseUrl, capability: 'llm',
    transport: 'stream', defaultHeaders: model.headers, precedence: 'caller-wins',
  }) ?? {};
  check(Object.keys(headers).every(name => ['originator', 'version', 'user-agent'].includes(name.toLowerCase())));
  return { agentId, agentDir: selection.agentDir, auth, headers, timeout: model.requestTimeoutMs };
}

// Do not expose provider error content to SDK diagnostics. Preserve retry
// headers and status. Bound long waits just as the Gateway transport does.
function retryResponse(response) {
  const headers = new Headers();
  const retry = response.headers.get('x-should-retry');
  if (retry === 'true' || retry === 'false') headers.set('x-should-retry', retry);
  const ms = response.headers.get('retry-after-ms'), seconds = response.headers.get('retry-after');
  const delay = ms ? Number(ms) : seconds && !Number.isFinite(Number(seconds))
    ? Math.max(0, Date.parse(seconds) - Date.now()) : Number(seconds) * 1000;
  const configured = process.env.OPENCLAW_SDK_RETRY_MAX_WAIT_SECONDS?.trim();
  const limit = Number(configured) > 0 ? Math.min(60, Number(configured)) * 1000 : 60000;
  if (!Number.isFinite(delay) || delay < 0 || delay > limit || (response.status === 429 && !ms && !seconds)) {
    headers.set('x-should-retry', 'false');
  } else if (ms || seconds) {
    // A second Retry-After would override a zero millisecond delay in the SDK.
    headers.set('retry-after-ms', String(Math.ceil(delay)));
  }
  return new Response(null, { status: response.status, headers });
}

export async function runtimeNativeReply(api, pinned, ticket, active, load = loadRuntimeSdk) {
  check(runtimeModelSupported(pinned) && active());
  const modelId = pinned.split('/')[1];
  const sdk = await load();
  let identity, attempt = 0;
  const send = (body, allowed, authorize, preview) => watchGeneration(ticket, active, async parent => {
    const abort = new AbortController();
    const signal = AbortSignal.any([parent, abort.signal, AbortSignal.timeout(90000)]);
    const payload = JSON.parse(body);
    const withImages = payload.input.some(item => Array.isArray(item.content) &&
      item.content.some(part => part.type === 'input_image'));
    const current = () => active() && !signal.aborted &&
      (!withImages || configuredImages(api.runtime.config.current(), pinned));
    check(current());
    const selected = await prepare(api, sdk, modelId, withImages);
    const { agentId, auth, headers } = selected;
    identity ??= { agentId, agentDir: selected.agentDir, mode: auth.mode, profile: auth.profileId, key: auth.apiKey };
    const sameAccount = value => value.agentId === identity.agentId && value.agentDir === identity.agentDir
      && value.auth.mode === identity.mode && value.auth.profileId === identity.profile && value.auth.apiKey === identity.key;
    check(current() && sameAccount(selected) && !process.env.OPENAI_CUSTOM_HEADERS);
    let started = false, lease;
    const audit = (event, fields) => api.logger.info('AgentBridge shared model ' + event + ' ' + JSON.stringify({
      caller: 'agentbridge-interactions', purpose: 'agentbridge-shared', agentId, provider: 'openai',
      model: modelId, attempt, ...fields,
    }));
    const client = new sdk.OpenAI({
      baseURL: BASE, apiKey: auth.apiKey, defaultHeaders: headers,
      organization: null, project: null, adminAPIKey: null, webhookSecret: null, logLevel: 'off',
      timeout: selected.timeout,
      async fetch(url, init) {
        let dispatching = false;
        try {
          const outgoing = new Headers(init.headers);
          check(current() && !lease && !init.signal.aborted && url === URL && init.method === 'POST'
            && init.body === body && outgoing.get('authorization') === 'Bearer ' + auth.apiKey
            && outgoing.get('accept') === 'text/event-stream' && outgoing.get('content-type') === 'application/json');
          if (started) {
            const fresh = await prepare(api, sdk, modelId, withImages);
            check(sameAccount(fresh) && current());
          }
          started = true;
          // Rebuild just the approved headers. No environment-provided user,
          // thread, session, prompt-cache, cookie or organization metadata.
          const request = {
            url: URL, maxRedirects: 0, capture: false,
            // Gateway's provider transport permits RFC 2544 fake-IP proxies
            // only on the pinned origin. Keep private networks blocked.
            policy: { hostnameAllowlist: ['chatgpt.com'], allowRfc2544BenchmarkRange: true },
            signal: AbortSignal.any([signal, init.signal]),
            init: { method: 'POST', body, redirect: 'error', headers: { ...headers,
              Accept: 'text/event-stream', 'Content-Type': 'application/json', Authorization: 'Bearer ' + auth.apiKey } },
          };
          const options = sdk.shouldUseEnvHttpProxyForUrl(URL)
            ? sdk.withTrustedEnvProxyGuardedFetchMode(request) : request;
          await authorize();
          check(current() && !init.signal.aborted);
          attempt++;
          audit('send');
          dispatching = true;
          lease = await sdk.fetchWithSsrFGuard(options);
          dispatching = false;
          const { response, release } = lease;
          check(current() && !response.redirected && (!response.url || response.url === URL));
          if (response.status === 200) return response;
          await response.body?.cancel();
          await release();
          lease = undefined;
          check(response.status >= 400);
          return retryResponse(response);
        } catch (error) {
          // Network faults retain the SDK's backoff. A policy rejection,
          // redirect, changed identity or invalid payload is terminal.
          if (!dispatching || !current() || !['ECONNRESET', 'ETIMEDOUT', 'EAI_AGAIN', 'UND_ERR_SOCKET',
            'UND_ERR_CONNECT_TIMEOUT'].includes(error?.cause?.code ?? error?.code)) abort.abort();
          throw new Error('OpenClaw shared transport unavailable');
        }
      },
    });
    try {
      const response = await client.responses.create(payload, {
        signal, headers: { Accept: 'text/event-stream' },
      }).asResponse();
      check(current() && lease?.response === response);
      const usage = {};
      const result = await readResponses(response, modelId, allowed, usage, preview);
      check(current());
      audit('completed', { usage });
      return result;
    } finally {
      abort.abort();
      await lease?.release();
    }
  });
  return ticket.nativeReply(pinned, send, active);
}
