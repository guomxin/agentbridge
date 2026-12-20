// Keep a real composer open against signed Workspace responses during the offline matrix.
import assert from "node:assert/strict";
import {createInterface} from "node:readline";
import {createTurnContext} from "../../agentbridge/workspace/static/workspace_turn_context.mjs";
import {createLifecycle} from "../../agentbridge/workspace/static/workspace_lifecycle.mjs";
import {createDocument, descendants} from "../workspace_dom_fixture.mjs";

const document = createDocument(), elements = new Map(), scope = createLifecycle().scope();
function $(name) {
  if (!elements.has(name)) elements.set(name,document.createElement("div"));
  return elements.get(name);
}
const input = $("#chat-form textarea[name='message']");
input.value = "";
const state = {account:{}, activeStreams:new Map(), composerAttachments:[]};
const intents = [];
const inputLines = createInterface({input:process.stdin})[Symbol.asyncIterator]();
const turn = createTurnContext({state, document, $, getScope:()=>scope, toast(){},
  executeChatMessage:assert.fail, api:async (_, {body}) => {
    process.stdout.write(JSON.stringify({request:body})+"\n");
    const result = JSON.parse((await inputLines.next()).value);
    if (body.action === "taskFocus") intents.push(body);
    return result;
  }});
turn.bind();
let reference;
for await (const line of inputLines) {
  const {view, step, a, b} = JSON.parse(line);
  state.conversation = view;
  turn.adopt(view);
  turn.render();
  function button(code, action) {
    const message = view.messages.findLast(m => m.role === "assistant" && m.task?.code === code);
    const article = document.createElement("article");
    turn.actions(article, message);
    descendants(article).find(n=>n.textContent===action && n.tag==="button").events.click();
    return message.seq/2;
  }
  if (step === "begin") {
    button(b,"切回此事项");
    reference = button(b,"引用这条");
    input.value = "B 的未发草稿";
    input.events.input();
    $("#skip-memory").checked = true;
  } else if (step === "switch") {
    assert.equal(turn.selection().reply,reference);
    assert.equal(turn.selection().skipMemory,true);
    assert.equal(input.value,"B 的未发草稿");
    button(a,"切回此事项");
    assert.equal(input.value,"");
    assert.equal($("#skip-memory").checked,false);
    button(b,"切回此事项");
    assert.equal(turn.selection().reply,reference);
    assert.equal(turn.selection().skipMemory,true);
    assert.equal(input.value,"B 的未发草稿");
  } else {
    assert.equal(step,"clear");
    assert.equal(turn.hasDraft(),false);
    assert.equal(input.value,"");
  }
  if (step !== "clear") {
    const context = await turn.prepare();
    assert.ok(context.page && context.sequence && context.reply === reference);
  }
  process.stdout.write(JSON.stringify(intents.splice(0))+"\n");
}
