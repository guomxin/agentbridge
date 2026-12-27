// Run the checked-out plugin's actual native conversation loop with a local provider double.
import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';
import { resolve } from 'node:path';
import assert from 'node:assert/strict';

globalThis.fetch = assert.fail;
const plugin = pathToFileURL(resolve('integrations/openclaw-agentbridge/lib/conversation-native.js'));
const { nativeRequest, runNativeSession } = await import(plugin);
const lines = createInterface({ input: process.stdin });
const reader = lines[Symbol.asyncIterator]();
const read = async () => JSON.parse((await reader.next()).value);
const exchange = async (msg) => {
  process.stdout.write(JSON.stringify(msg) + '\n');
  return read();
};
const { view, scope } = await read();
const model = 'test-model';
const answer = await runNativeSession({
  request: nativeRequest(view, view.prompt, model, 'chat'),
  prompt: view.prompt, model, protocol: 'chat', scope, active: () => true,
  async send(body, allowed, check) {
    await check();
    const output = await exchange({ model: JSON.parse(body) });
    if (output.calls) assert(output.calls.every(({ key }) => allowed.has(key)));
    return output;
  },
  call: (action, data) => exchange({ action, data: { ...scope, ...data } }),
});
process.stdout.write(JSON.stringify({ ...answer, scope }) + '\n');
lines.close();
