import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {referenceFixture} from './support/reference-reply-fixture.mjs';
import {businessSkillContext, boundSkillToolGuard, rememberSkillBinding, captureWorkLogDraft} from '../lib/business-skills.js';
import {unavailableRead} from '../lib/telegram-skill-reply.js';

function fixture(t) {
  const home = mkdtempSync(join(tmpdir(), 'private-skill-'));
  const h = referenceFixture(home);
  t.after(() => { h.close(); rmSync(home, {recursive:true, force:true}); });
  const prompt = '请查询本人的合成日志。';
  const ctx = { SessionKey:h.sessionKey, MessageSid:'17', BodyForCommands:prompt, RawBody:prompt,
    From:'telegram:1001', AccountId:'default', ChatType:'direct', OriginatingChannel:'telegram',
    Provider:'telegram', ChatId:'1001', To:'telegram:1001', OriginatingTo:'1001', SenderId:'1001' };
  h.event = { ctx, sessionKey:h.sessionKey, sendPolicy:'allow', sourceReplyDeliveryMode:'message_tool_only',
    suppressUserDelivery:true, runId:'synthetic-run' };
  h.catalog = {items:[], routing:{schema:'agentbridge.skill-routing.v1',kind:'direct',
    log_request:{source_id:'sample',start_date:'2026-10-01',end_date_exclusive:'2026-10-02',owner_id:'7'}}};
  h.extraTool = async (name,args) => name==='agentbridge_skill_catalog' && args.selection_request===prompt ? h.catalog : undefined;
  h.runs=[];
  h.contextRead = {...h.context(),runId:'model-run'};
  h.resolveReply = () => [{role:'assistant',stopReason:'stop',content:[{type:'text',text:'查询摘要 <合成> & 核实'}]}];
  h.start=async()=>{
    const already=await h.hooks.reply_dispatch(h.event,{abortSignal:h.signal});
    if(already?.handled)return already;
    await businessSkillContext(h.router.resolveToolContext(),prompt,{router:h.router,context:h.contextRead});
    if(!h.reference.bindRead(h.contextRead,prompt))return;
    h.runs.push(h.contextRead.runId);
    return true;
  };
  h.end = () => h.reference.finishRead({success:true,messages:h.resolveReply()},h.contextRead);
  h.receive('17',prompt);
  h.fire = async () => (await h.start())===true ? h.end() : undefined;
  return h;
}
test('message-only DM: original scoped runtime, no message tool, one bound receipt, once only', async t=>{
  const h=fixture(t);
  assert.equal(await h.start(),true);
  assert.ok(boundSkillToolGuard(h.router,h.contextRead,h.router.resolveToolContext(),'message',{}));
  await Promise.all([h.end(),h.end()]);
  await h.fire();
  assert.equal(h.runs.length,1);
  assert.equal(h.sends.length,1);
  assert.equal(h.sends[0].to,'1001');
  assert.equal(h.sends[0].replyToId,'17');
  assert.equal(h.sends[0].text,'查询摘要 &lt;合成&gt; &amp; 核实');
  assert.equal(h.projections.length,1);
  assert.equal(h.referenceStore.entries()[0].value.state,'sent');
  assert.equal(h.referenceStore.entries()[0].value.text,undefined);
});
test('finalization cannot consume the wrong turn or a prior model answer',async t=>{
  const h=fixture(t);
  assert.equal(await h.start(),true);
  await h.reference.finishRead({success:true,messages:h.resolveReply()},{...h.contextRead,runId:'other'});
  assert.equal(h.sends.length,0);
  h.resolveReply=()=>[{role:'assistant',stopReason:'stop',content:[{type:'text',text:'old'}]},{role:'toolResult'}];
  await h.end();
  assert.equal(h.sends[0].text,unavailableRead);
});
test('automatic and ordinary requests stay in the original dispatcher',async t=>{
  const h=fixture(t);
  h.event.sourceReplyDeliveryMode='automatic';
  assert.equal(await h.fire(),undefined);
  assert.equal(h.sends.length,0);
  h.contextRead.runId='fresh';
  h.event.sourceReplyDeliveryMode='message_tool_only';
  h.catalog.routing={schema:'agentbridge.skill-routing.v1',kind:'ordinary'};
  assert.equal(await h.fire(),undefined);
  assert.equal(h.runs.length,0); assert.equal(h.sends.length,0);
});
for (const [reason,patch] of Object.entries({
  denied:{sendPolicy:'deny'}, room:{ctx:{InboundEventKind:'room_event'}}, child:{ctx:{ParentSessionKey:'other'}},
  quoted:{ctx:{ReplyToBody:'quoted'}}, different:{ctx:{OriginatingTo:'2002'}}, stale:{ctx:{RawBody:'unrelated'}},
  command:{ctx:{CommandSource:'native'}}, audio:{inboundAudio:true}, tail:{isTailDispatch:true},
  cross:{shouldRouteToOriginating:true, originatingTo:'2002', originatingChannel:'telegram'},
})) test('no private read for '+reason,async t=>{
  const h=fixture(t);h.event={...h.event,...patch,ctx:{...h.event.ctx,...patch.ctx}};
  await h.fire();assert.equal(h.runs.length,0);assert.equal(h.sends.length,0);
});
for(const kind of ['reset','denial','change','abort','superseded']) test('recheck original owner after model '+kind,async t=>{
  const h=fixture(t); const ctrl=new AbortController(); h.signal=ctrl.signal;
  assert.equal(await h.start(),true); { if(kind==='reset')h.sessionId='new';
    if(kind==='change')h.token='changed';
    if(kind==='denial')h.policy='deny';
    if(kind==='abort')ctrl.abort();
    if(kind==='superseded')h.receive('18','下一条');
  }
  await h.end();assert.equal(h.runs.length,1);assert.equal(h.sends.length,0);
});
test('empty or unsafe model finals never become raw messages or invented successes',async t=>{
  for(const invalid of [[],[{role:'toolResult'}],...[{type:'text',text:'NO_REPLY'},
      {type:'toolCall',name:'message'},{type:'thinking',text:'hidden'},{type:'text',text:'MEDIA: secret'}]
      .map(v=>[{role:'assistant',content:[v],stopReason:'stop'}])]){
    const h=fixture(t);h.resolveReply=()=>invalid;
    await h.fire(); assert.equal(h.sends[0].text,unavailableRead);assert.equal(h.runs.length,1);
  }
});
test('lost receipt cannot be reported as delivered or resent',async t=>{
  const h=fixture(t);h.sendBehavior=()=>{throw Error('uncertain');};
  assert.equal(await h.fire(),false);await h.fire();
  assert.equal(h.sends.length,1);assert.equal(h.runs.length,1);assert.equal(h.projections.length,0);
});

for (const mode of ['preview','empty','waiting','unrelated']) {
  test('private work-log delivery requires this run’s authoritative result: '+mode, async t => {
    const h=fixture(t);
    h.catalog.routing={schema:'agentbridge.skill-routing.v1',kind:'ordinary'};
    assert.equal(await h.start(),undefined);
    const identity=h.router.resolveToolContext();
    const profile=mode==='preview'?'preview':'fill';
    rememberSkillBinding(h.router,h.contextRead,identity,{status:'succeeded',binding_id:'original',skill_id:'oa-work-log',profile});
    const plan={taskId:'t',planId:'p',state:mode==='waiting'?'waiting_user':'succeeded',
      ...(mode==='empty'?{effectOutcome:'no_effect',terminalReason:'no_eligible_source_items',
        emptyWorkLog:{profile,message:'没有可填报事项'}}:{resultProjection:{schemaVersion:'agentbridge.plan-result-projection.v1',
        visibility:'user_private',kind:'private_draft',result:{draft:'核实过的草稿'}}})};
    captureWorkLogDraft(h.router,h.contextRead,identity,mode==='unrelated'?'wrong':'t',{structuredContent:{plan}});
    await h.end(); await h.end();
    assert.equal(h.sends.length, ['preview','empty'].includes(mode)?1:0);
    if(h.sends.length) {
      assert.equal(h.sends[0].replyToId,'17');
      assert.equal(h.sends[0].payload.text,mode==='preview'?'核实过的草稿':'没有可填报事项');
    }
  });
}

test('a new fill receives only the original empty projection, never a model response or a second card', async t=>{
  const h=fixture(t);
  const text='把我在 2026 年 8 月 29 日的 OA 已办和已发填成 1 小时工作日志，先给我填写卡核对，不提交。';
  h.event.ctx.RawBody=h.event.ctx.BodyForCommands=text;
  h.extraTool=async name=>name==='agentbridge_host_task_continuation_resolve'?{status:'new'}:undefined;
  h.receive('17',text);
  assert.equal(await h.hooks.reply_dispatch(h.event,{}),undefined);
  assert.equal(h.reference.bindRead(h.contextRead,text),undefined);
  const identity=h.router.resolveToolContext();
  rememberSkillBinding(h.router,h.contextRead,identity,{status:'succeeded',binding_id:'new',skill_id:'oa-work-log',profile:'fill'});
  const plan={taskId:'t',planId:'p',state:'succeeded',effectOutcome:'no_effect',terminalReason:'no_eligible_source_items',
    emptyWorkLog:{profile:'fill',message:'0 条，未生成填写卡'}};
  captureWorkLogDraft(h.router,h.contextRead,identity,'t',{structuredContent:{plan}});
  await h.end();await h.end();
  assert.equal(h.sends.length,1);assert.equal(h.sends[0].payload.text,'0 条，未生成填写卡');
  assert.equal(h.sends[0].replyToId,'17');
});

for (const effect of ['read','write']) test('text composition delivery requires a verified read preload: '+effect, async t=>{
  const h=fixture(t), args={skill_id:'synthetic-weekly',expected_version:'1.0.0',profile:'use'};
  h.catalog={items:[{id:args.skill_id,assigned:true,version:'1.0.0',profiles:{use:{available:true}}}],
    routing:{schema:'agentbridge.skill-routing.v1',kind:'ordinary',preload:args}};
  const catalog=h.extraTool;
  h.extraTool=async(name,input)=>name==='agentbridge_skill_get'?{status:'succeeded',binding_id:'current',version:'1.0.0',
    skill_id:args.skill_id,profile:'use',loaded_resources:['SKILL.md'],optional_resources:[],content:'本轮周报',
    execution:{effects:[effect],capabilities:[]}}:catalog(name,input);
  await h.fire();
  assert.equal(h.sends.length, effect==='read'?1:0);
  for(const name of ['message','openclawmessage'])
    assert.ok(boundSkillToolGuard(h.router,h.contextRead,h.router.resolveToolContext(),name,{}));
});
