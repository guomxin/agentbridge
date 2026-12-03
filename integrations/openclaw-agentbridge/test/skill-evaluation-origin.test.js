import test from 'node:test';
import assert from 'node:assert/strict';
import {skillEvaluationOriginMeta} from '../lib/skill-evaluation-origin.js';
import {createAgentBridgeProxyTools} from '../lib/proxy-tools.js';

test('evaluation metadata pins the authenticated Telegram or Workspace source', () => {
  for (const [channel, sessionKey] of [['telegram','agent:main:telegram:direct:501'],
    ['workspace','agent:main:agentbridge-workspace:direct:account-a']]) {
    const meta=skillEvaluationOriginMeta({endpointKeyForSession:s=>{assert.equal(s,sessionKey);return 'verified-endpoint';}},
      {sessionKey},{binding:{channel:'telegram'}},'agentbridge_skill_authoring',
      {action:'evaluate',data:{origin:{endpointKey:'model-forged'}}});
    assert.deepEqual(meta,{'io.agentbridge/skill-evaluation-origin':{channel,endpointKey:'verified-endpoint',conversationRef:sessionKey}});
  }
});
test('missing or non-private sources cannot become a default-host evaluation', () => {
  for(const sessionKey of ['agent:main:telegram:group:-100','agent:main:telegram:direct:501',undefined])
    assert.throws(()=>skillEvaluationOriginMeta({}, {sessionKey},{binding:{channel:'telegram'}},
      'agentbridge_skill_authoring',{action:'evaluate'}), /SKILL_EVALUATION_ORIGIN_REQUIRED/);
  assert.deepEqual(skillEvaluationOriginMeta({}, {},{},'agentbridge_skill_authoring',{action:'test'}),{});
});

test('the real OpenClaw proxy carries source metadata without exposing it as model arguments', async () => {
  const sessionKey='agent:main:telegram:direct:501', calls=[];
  const client={async callToolResult(name,params,options){calls.push({name,params,options});
    return {structuredContent:{job_id:'queued-job',state:'queued'}};}};
  const router={config:{toolScope:'all'},endpointKeyForSession:()=> 'telegram:default:501',
    resolveToolContext:()=>({bound:true,binding:{key:'alice',channel:'telegram'},client})};
  const tool=createAgentBridgeProxyTools({context:{sessionKey,runId:'source-turn'},identityRouter:router,serverName:'agentbridge'})
    .find(t=>t.name==='agentbridge_skill_authoring');
  await tool.execute('evaluation',{action:'evaluate',data:{draft_id:'draft',expected_revision:1,cases:[],request_key:'eval'}});
  assert.equal(calls.length,1);
  assert.equal(calls[0].options.meta['io.agentbridge/skill-evaluation-origin'].conversationRef,sessionKey);
  assert.equal(calls[0].options.meta['io.agentbridge/skill-evaluation-origin'].channel,'telegram');
  assert.equal(calls[0].params.data.endpointKey,undefined);
});
