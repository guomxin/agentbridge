import test from "node:test";
import assert from "node:assert/strict";
import {blankView,draftKey} from "../agentbridge/workspace/static/workspace_directory.mjs";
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
