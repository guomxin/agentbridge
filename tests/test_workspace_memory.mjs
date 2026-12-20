import assert from "node:assert/strict";
import test from "node:test";
import {createMemory} from "../agentbridge/workspace/static/workspace_memory.mjs";
import {createDocument, descendants} from "./workspace_dom_fixture.mjs";

test("expired suggestions offer a fresh proposal or deletion and cannot be edited", async () => {
  const document = createDocument(), elements = new Map();
  const $ = key => {
    if (!elements.has(key)) elements.set(key,document.createElement("div"));
    return elements.get(key);
  };
  const calls = [];
  $("#memory-panel").showModal = () => { $("#memory-panel").open = true; };
  const state = {conversation:{revision:1, activeId:"chat"}};
  const settings = {revision:1,conversationId:"chat",reading:true,writing:true,days:[7,30],
    fields:{length:{label:"对话详略",project:false,choices:{short:"简短"}}},
    items:[{id:"old",field:"length",value:"short",state:"expiredProposal",scope:"account",
      target:"",audience:"web",expires:0,origin:{type:"proposal",title:"示例",seq:1,excerpt:"回复简短"}}]};
  const memory = createMemory({$, document, state, getScope:()=>({assertCurrent(){}}),refresh:async()=>{},
    api:async (path, {body})=>{ calls.push(body); return settings; }});
  memory.bind();
  await $("#memory-open").events.click();
  const find = (label,area="#memory-content") =>
    descendants($(area)).find(node=>node.tag==="button" && node.textContent===label);
  find("待确认").events.click();
  assert.match($("#memory-content").textContent,/建议已过期/);
  assert.doesNotMatch($("#memory-content").textContent,/编辑|恢复|续期|核对建议/);
  assert.ok(find("删除"));
  find("重新提出").events.click();
  await find("确认重新提出","#memory-confirm").events.click();
  assert.deepEqual(calls.map(entry=>entry.operation),["list","repropose"]);
  assert.deepEqual(calls.at(-1).data,{id:"old"});
});
