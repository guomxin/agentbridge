import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import test from "node:test";
import {sharedPayload} from "../integrations/pi-agentbridge/pi_agentbridge/worker.mjs";
import {capability,describePage,validatePage} from "../integrations/openclaw-agentbridge/lib/conversation-page.js";

const hash = data => createHash("sha256").update(data).digest("hex");
const system="已核准的前导说明", prompt="概括指定页。";
const data=Buffer.from([255,216,255,224,1,255,217]);
const url="data:image/jpeg;base64,"+data.toString("base64");
const make = (model,protocol) => ({
  prompt,content:data.toString("base64"),mime:"image/jpeg",width:2,height:3,
  proof:{model,protocol,format:"image",version:1,page:3,number:2,attempts:1,order:"text,image",
    bytes:data.length,sha256:hash(data),promptHash:hash(prompt)},
});
const expected = [{type:"input_text",text:prompt},{type:"input_image",image_url:url,detail:"auto"}];

test("Pi Responses sends just the selected page and rejects substituted transport, history and content",()=>{
  const model={api:"openai-codex-responses",provider:"openai-codex",id:"gpt-6.2-sol",input:["text","image"]};
  const request={history:[],message:"DO NOT SEND",system,page:make(model.provider+"/"+model.id,"responses")};
  const candidate={model:model.id,stream:true,store:false,input:[{role:"user",content:"previous prompt"}]};
  const projected=sharedPayload(request,model,candidate);
  assert.deepEqual(projected,{model:model.id,stream:true,store:false,input:[
    {role:"developer",content:system},{role:"user",content:expected},
  ]});
  for(const change of [{previous_response_id:"a"},{conversation:"thread"},{tools:[{}]},{store:true},{model:"other"}]){
    assert.throws(()=>sharedPayload(request,model,{...candidate,...change}));
  }
  assert.throws(()=>sharedPayload({...request,history:[{prompt:"A",answer:"B"}]},model,candidate));
  for(const change of [{prompt:"other"},{content:"ZA=="},{mime:"image/png"},
    {proof:{...request.page.proof,order:"image,text"}},{proof:{...request.page.proof,attempts:2}}]){
    assert.throws(()=>sharedPayload({...request,page:{...request.page,...change}},model,candidate));
  }
});

test("Pi sharedPayload allows only the single virtual proposal tool and rejects tampering",()=>{
  const proposalTool={
    name:"agentbridge_propose_action",
    description:"受控单步提案",
    parameters:{type:"object",required:["action","arguments"],properties:{action:{type:"string"},arguments:{type:"object"}}},
  };
  const codex={api:"openai-codex-responses",provider:"openai-codex",id:"gpt-6.2-sol"};
  const reqCodex={history:[],message:"查一下验收样本甲",system,proposalTool};
  const candCodex={
    model:codex.id,stream:true,store:false,input:[{role:"user",content:"x"}],
    tools:[{type:"function",name:"agentbridge_propose_action",description:"ignored",parameters:{}}],
  };
  assert.deepEqual(sharedPayload(reqCodex,codex,candCodex),{
    model:codex.id,stream:true,store:false,
    input:[{role:"developer",content:system},{role:"user",content:"查一下验收样本甲"}],
    tools:[{type:"function",name:proposalTool.name,description:proposalTool.description,parameters:proposalTool.parameters}],
    tool_choice:"auto",
    parallel_tool_calls:false,
  });

  const compat={api:"openai-completions",provider:"custom",id:"test-model"};
  const candCompat={
    model:compat.id,stream:true,messages:[{role:"user",content:"x"}],
    tools:[{type:"function",function:{name:"agentbridge_propose_action"}}],
  };
  assert.deepEqual(sharedPayload(reqCodex,compat,candCompat),{
    model:compat.id,stream:true,
    messages:[{role:"system",content:system},{role:"user",content:"查一下验收样本甲"}],
    tools:[{type:"function",function:{name:proposalTool.name,description:proposalTool.description,parameters:proposalTool.parameters}}],
    tool_choice:"auto",
  });

  // Pi SDK 1.6.0 openai-codex/gpt-6.2-sol declares tools in a leading additional_tools input item.
  const candAdditional={
    model:codex.id,stream:true,store:false,
    input:[
      {type:"additional_tools",role:"developer",tools:[{type:"function",name:"agentbridge_propose_action",parameters:{},strict:null}]},
      {role:"user",content:"ignored"},
    ],
  };
  assert.deepEqual(sharedPayload(reqCodex,codex,candAdditional),{
    model:codex.id,stream:true,store:false,
    input:[
      {
        type:"additional_tools",
        role:"developer",
        tools:[{type:"function",name:proposalTool.name,description:proposalTool.description,parameters:proposalTool.parameters,strict:null}],
      },
      {role:"developer",content:system},
      {role:"user",content:"查一下验收样本甲"},
    ],
    tool_choice:"auto",
    parallel_tool_calls:false,
  });

  // Tampered tool name, extra tool, missing tool, mixed top+additional tools, tool-free additional_tools, or media page + proposalTool MUST throw.
  assert.throws(()=>sharedPayload(reqCodex,codex,{...candCodex,tools:[]}));
  assert.throws(()=>sharedPayload(reqCodex,codex,{...candCodex,tools:[{type:"function",name:"other"}]}));
  assert.throws(()=>sharedPayload(reqCodex,codex,{...candCodex,tools:[candCodex.tools[0],candCodex.tools[0]]}));
  assert.throws(()=>sharedPayload(reqCodex,codex,{...candAdditional,tools:[{type:"function",name:"agentbridge_propose_action"}]}));
  assert.throws(()=>sharedPayload(reqCodex,codex,{...candAdditional,input:[candAdditional.input[0],candAdditional.input[0]]}));
  assert.throws(()=>sharedPayload(reqCodex,codex,{...candAdditional,input:[{type:"additional_tools",role:"developer",tools:[{type:"function",name:"other"}]}]}));
  assert.throws(()=>sharedPayload({system,history:[],message:"普通聊天"},codex,candAdditional));
  assert.throws(()=>sharedPayload({...reqCodex,proposalTool:{...proposalTool,name:"other"}},codex,candCodex));
  assert.throws(()=>sharedPayload({...reqCodex,page:make("openai-codex/gpt-6.2-sol","responses")},codex,candCodex));
});

test("OpenClaw standard media SDK verifies the selected model and transforms exactly once", async ()=>{
  const model="gpt-5.6-luna", pinned="openai/"+model, api={config:{}};
  const selected={provider:"openai",id:model,input:["text","image"],api:"openai-responses"};
  const media=make(pinned,"gateway"), checks=[];
  const ticket={media,history:[],skillSystem:system,check:async(...args)=>{checks.push(args);return true;}};
  const candidate={model,stream:true,store:false,input:[{role:"user",content:[{type:"input_image",image_url:url}]}]};
  let sent;
  const sdk={async describeImageWithModelPayloadTransform(options,transform){
    assert.equal(options.buffer.equals(data),true);
    for(const override of [{provider:"fallback"},{id:"other"},{input:["text"]},{api:"other"}]){
      await assert.rejects(transform(candidate,{...selected,...override}));
    }
    for(const override of [{model:"fallback"},{tools:[{}]},{previous_response_id:"old"},{store:true},
                           {input:[{role:"user",content:"changed"}]}]){
      await assert.rejects(transform({...candidate,...override},selected));
    }
    sent=await transform(candidate,selected);
    await assert.rejects(transform(candidate,selected));
    return {model,text:"合成回复"};
  }};
  assert.equal(await describePage(api,pinned,ticket,()=>true,()=>sdk),"合成回复");
  assert.deepEqual(checks,[[1,hash(system)]]);
  assert.deepEqual(sent,{model,stream:true,store:false,instructions:system,input:[{role:"user",content:expected}]});
  assert.equal(capability(api,"unapproved/variant"),null);
  for(const change of [{prompt:"changed"},{content:"ZA=="},{url:"local:///file"},
                       {proof:{...media.proof,protocol:"chat"}}]){
    assert.throws(()=>validatePage({...media,...change},capability(api,pinned)));
  }
  await assert.rejects(describePage(api,pinned,ticket,()=>false,()=>sdk));
  await assert.rejects(describePage(api,pinned,{...ticket,history:[{}]},()=>true,()=>sdk));
});


test("OpenClaw OAuth media uses the pinned ChatGPT Responses route with exactly the approved image", async () => {
  const model = "gpt-5.6-luna";
  const pinned = "openai/" + model;
  const selection = {
    provider: "openai", id: model, input: ["text", "image"],
    api: "openai-chatgpt-responses", baseUrl: "https://chatgpt.com/backend-api/codex",
  };
  const source = {type: "input_image", image_url: url, detail: "auto"};
  const incoming = {
    model, store: false, stream: true, instructions: "do not reuse",
    input: [{role: "user", content: [source]}], metadata: {previous: "unrelated"},
  };
  let checked = 0;
  const ticket = {
    history: [], media: make(pinned, "gateway"), skillSystem: system,
    check: async (attempt, digest) => {
      assert.equal(attempt, 1);
      assert.equal(digest, hash(system));
      checked++;
      return true;
    },
  };
  const sdk = {
    async describeImageWithModelPayloadTransform(options, transform) {
      assert.equal(options.model, model);
      assert.equal(options.provider, "openai");
      for (const baseUrl of [undefined, "https://example.invalid", selection.baseUrl + "/other"]) {
        await assert.rejects(transform(incoming, {...selection, baseUrl}));
      }
      for (const content of [
        [{...source, image_url: url + "x"}], [source, source], [{type: "input_text", text: url}],
      ]) {
        await assert.rejects(transform({...incoming, input: [{role: "user", content}]}, selection));
      }
      assert.equal(checked, 0);
      const request = await transform(incoming, selection);
      assert.deepEqual(request, {
        model, stream: true, store: false, instructions: system, input: [{role: "user", content: expected}],
      });
      await assert.rejects(transform(incoming, selection));
      return {model, text: "指定单页"};
    },
  };
  assert.equal(await describePage({config: {}}, pinned, ticket, () => true, () => sdk), "指定单页");
  assert.equal(checked, 1);
});
