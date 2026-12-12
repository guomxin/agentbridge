// Driven by tests/test_openclaw_pending_mcp.py. Only the channel and the
// request transport are doubles. All JSON-RPC replies come from the MCP app.
import { createInterface } from 'node:readline';
import { createAgentBridgeMcpClient } from '../../lib/mcp-client.js';
import { hostRegistrationMeta, assertAcceptedHostNegotiation } from '../../lib/host-contract.js';
import { referenceFixture } from './reference-reply-fixture.mjs';

const lines = createInterface({ input: process.stdin });
const replies = lines[Symbol.asyncIterator]();
const bridge = referenceFixture(process.argv[2]);
const client = createAgentBridgeMcpClient({
  endpoint: { url: 'https://synthetic.invalid/mcp', timeoutSeconds: 10 },
  tokenEnv: 'LOCAL_ONLY', env: { LOCAL_ONLY: 'synthetic' },
  async fetchImpl(_url, { body }) {
    process.stdout.write(body + '\n');
    const response = await replies.next();
    if (response.done) throw Error('MCP test pipe closed');
    return new Response(response.value);
  },
});
Object.assign(bridge.client, client);
bridge.router.clientForBinding = () => bridge.client;
try {
  assertAcceptedHostNegotiation(await client.callTool('agentbridge_host_register', {}, { meta: hostRegistrationMeta() }));
  const text = '帮我查一下我的 OA 待办';
  bridge.receive('17', text);
  const response = await bridge.ask(text);
  const sent = bridge.sends[0];
  const buttons = sent?.payload.channelData?.telegram?.buttons;
  const card = buttons?.[0]?.webApp?.url;
  // No bearer, card URL or business fields go into the report.
  console.log(JSON.stringify({ report: {
    sent: response?.queuedFinal, messages: bridge.sends.length,
    original: sent?.replyToId === '17' && bridge.projections[0]?.originalMessageId === 17,
    count: sent?.text === '本次查到 7 项 OA 待办。',
    card: Boolean(card && buttons?.[1]?.url === card && card.startsWith('https://cards.example.test/results/')),
    clean: !/private-|\/results\//.test(JSON.stringify([bridge.projections, bridge.referenceStore.entries()])),
  } }));
} finally {
  bridge.close();
  lines.close();
}
