import test from "node:test";
import assert from "node:assert/strict";
import {blankView,draftKey,syncTarget,syncUpdate,scopeSelection} from "../agentbridge/workspace/static/workspace_directory.mjs";
import {conversationSelection} from "../agentbridge/workspace/static/workspace_conversations.mjs";
import {createWorkspaceRequests} from "../agentbridge/workspace/static/workspace_request.mjs";
import {createLifecycle} from "../agentbridge/workspace/static/workspace_lifecycle.mjs";

test("blank drafts do not carry original messages or signed context into their first send",()=>{
  const view={activeId:"a",revision:8,conversations:[{id:"a",epoch:1}],endpoints:[{id:"web",channel:"web"}],
    messages:[{text:"old"}],context:{seen:[[1,"version"]]}};
  const draft=blankView(view,{title:"会议"});
  assert.equal(draft.messages.length,0);
  assert.deepEqual(conversationSelection(draft),{conversation:{create:{title:"会议"},revision:8}});
  assert.notEqual(draftKey(draft),draftKey(view));
  assert.notEqual(draftKey(view),draftKey({...view,conversations:[{id:"a",epoch:2}]}));
  assert.equal(view.messages[0].text,"old");
});
test("negotiated page selection is confined to the conversation endpoint and its own dispatch",async()=>{
  const scope=createLifecycle().scope();
  const calls=[];
  const requests=createWorkspaceRequests({document:{cookie:""},getScope:()=>scope,getPage:()=>"page",
    fetch:async(path,opts)=>{calls.push(opts.body?JSON.parse(opts.body):null);return {ok:true,json:async()=>({})};}});
  await requests.api("/api/conversations");
  await requests.api("/api/conversations",{method:"POST",body:{action:"history"}});
  await requests.api("/api/tasks");
  await requests.fetchChatStreamResponse({message:"x",idempotencyKey:"request",attachments:[],
    hostSelection:{conversation:{id:"a"}},activeStream:{controller:new AbortController()}});
  assert.deepEqual(calls.slice(0,3),[{action:"read",webPage:"page"},{action:"history",webPage:"page"},null]);
  assert.deepEqual(calls[3].conversation,{id:"a",webPage:"page"});
  scope.dispose();
});

test("the current host reports only its own paired destination, with pause taking precedence",()=>{
  const web={id:"w",channel:"web",instanceId:"pi"};
  const tg={channel:"telegram",id:"p",instanceId:"pi"};
  const conversation={id:"a",epoch:1,available:true,endpointIds:["w","p"]};
  const view={capabilities:{"shared-mirror":1},activeId:"a",endpoints:[web,tg],conversations:[conversation]};
  const item={id:"a",epoch:1,syncRevision:7,sync:"all",modes:{pi:"results",nano:"off"}};
  const target=syncTarget(view,item,"pi");
  assert.equal(target.mode,"results");
  const draft=blankView({...view,activeDirectory:item},{endpointIds:["w","p"],template:"saved",mode:"all"});
  assert.equal(syncTarget(draft,draft.conversations[0],"pi"),undefined);
  assert.equal(draft.activeDirectory,null);
  assert.equal(draft.create.mode,undefined);
  assert.equal(draft.create.template,"saved");
  assert.deepEqual(syncUpdate(item,target,"off"),{
    action:"sync",id:"a",epoch:1,syncRevision:7,mode:"all",modes:{pi:"off",nano:"off"}});
  assert.equal(item.modes.pi,"results");
  assert.equal(syncTarget(view,item,"nano"),undefined);
  tg.paused=true;
  assert.equal(syncTarget(view,item,"pi").paused,true);
  assert.equal(syncTarget({...view,activeId:"b"},item,"pi"),undefined);
  assert.equal(syncTarget({...view,endpoints:[web]},item,"pi"),undefined);
  assert.equal(syncTarget({...view,capabilities:{}},item,"pi"),undefined);
  assert.equal(syncTarget(view,{...item,epoch:2},"pi"),undefined);
  conversation.endpointIds=["w"];
  assert.equal(syncTarget(view,item,"pi"),undefined);
});

test("web-only scope never enables delivery, and the default follows the selected web host",()=>{
  const view={endpoints:[{id:"w",channel:"web"},{id:"x",channel:"web"}],capabilities:{"shared-mirror":1}};
  assert.deepEqual(scopeSelection(view,["w"],"all","w"),{action:"resetTemplate"});
  assert.equal(scopeSelection(view,["x"],"off","w"),undefined);
  assert.equal(scopeSelection(view,["w","p"],"all","w"),undefined);
  const ids=["w","x"];
  assert.deepEqual(scopeSelection(view,ids,"results","w"),{action:"template",endpointIds:ids,mode:"off"});
  view.endpoints.push({id:"p",channel:"telegram"});
  assert.equal(scopeSelection(view,["w","p"],"results","w").mode,"results");
  view.capabilities={};
  assert.equal(scopeSelection(view,["w","p"],"all","w").mode,"off");
});
