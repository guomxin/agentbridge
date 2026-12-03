/** Formal OpenClaw identity router and proxy entry, connected only to fixture MCP. */
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {resolvePluginConfig} from '../../integrations/openclaw-agentbridge/lib/config.js';
import {AgentBridgeIdentityRouter} from '../../integrations/openclaw-agentbridge/lib/identity-router.js';
import {createAgentBridgeProxyTools} from '../../integrations/openclaw-agentbridge/lib/proxy-tools.js';
import {extractToolPayload} from '../../integrations/openclaw-agentbridge/lib/mcp-client.js';

const spec = JSON.parse(await readFile(process.argv[2], 'utf8'));
assert.equal(new URL(spec.endpoint).hostname, '127.0.0.1');
const config = resolvePluginConfig({mcpUrl: spec.endpoint,
  identityBindings: [{channel: 'telegram', senderId: '501', tokenEnv: 'FIXTURE_TOKEN'}]});
const router = new AgentBridgeIdentityRouter({config, hostConfig: {},
  env: {FIXTURE_TOKEN: (await readFile(spec.tokenFile, 'utf8')).trim()}});
assert.equal((await router.refreshIdentityProfiles()).length, 1);
const context = {sessionKey: 'agent:main:telegram:direct:501', runId: 'same-source-' + spec.mode};
const tools = new Map(createAgentBridgeProxyTools({context, identityRouter: router, serverName: 'fixture'}).map(t => [t.name, t]));
const calls = [];
let answer = '', card = false, rejections = 0;
for (const [name, params] of spec.actions) {
  assert(tools.has(name), name);
  const result = await tools.get(name).execute('fixture-' + calls.length, params);
  calls.push(name);
  const payload = extractToolPayload(result);
  if (name === 'agentbridge_task_plan_prepare' && payload.status === 'rejected') {
    assert(spec.rejectFirst && !rejections && !result.isError && payload.admission?.status === 'not_accepted');
    rejections += 1;
    continue;
  }
  assert(!result.isError && !payload.error, JSON.stringify({name,status:payload.status,error:payload.error}));
  if (name === 'agentbridge_skill_get') {
    assert.equal(payload.profile, spec.mode);
    assert(payload.binding_id && payload.loaded_resources.includes('SKILL.md'));
  }
  if (name === 'agentbridge_task_plan_prepare') {
    if (spec.mode === 'preview') {
      assert.equal(payload.plan.state, 'succeeded');
      assert.equal(payload.plan.resultProjection.kind, 'private_draft');
      answer = payload.plan.resultProjection.result.draft;
    } else {
      assert.equal(payload.plan.state, 'waiting_user');
      assert.equal(payload.status, 'requires_user_action');
      // The official proxy returns the private MCP result to its host middleware.
      // Observe only the presence/type; never emit card metadata or its URL.
      const privateText = JSON.stringify(result._meta || {});
      assert(privateText.includes(spec.trustedOrigin), 'missing private input delivery envelope');
      card = true;
    }
  }
}
assert.equal(rejections, Number(spec.rejectFirst));
process.stdout.write(JSON.stringify({answer, card, calls, rejections}) + '\n');
