import test from "node:test";
import assert from "node:assert/strict";
import {createDocument, descendants} from "./workspace_dom_fixture.mjs";
import {loadTelegramLinks} from "../agentbridge/workspace/static/workspace_telegram.mjs";

async function setup(items) {
  const document=createDocument(), container=document.createElement("div"), calls=[];
  const scope={current:()=>true,assertCurrent(){}};
  await loadTelegramLinks({document,container,scope,onError:assert.fail,api:async path=>{
    calls.push(path);
    return {items};
  }});
  return {container,calls,scope,toggle:()=>descendants(container).find(e=>e.attributes["aria-expanded"])};
}

const unlinked={display_name:"NanoBot",username:"test_bot",state:"unlinked"};

test("optional enrollment stays out of a web-only account until explicitly opened",async()=>{
  const {container,calls,scope,toggle}=await setup([unlinked]);
  assert.equal(container.textContent,"添加端点");
  toggle().events.click();
  assert.match(container.textContent,/关联我的 Telegram/);
  assert.equal(toggle().attributes["aria-expanded"],"true");
  toggle().events.click();
  assert.equal(container.textContent,"添加端点");
  scope.current=()=>false;
  toggle().events.click();
  assert.equal(container.textContent,"添加端点");
  assert.deepEqual(calls,["/api/hosts/telegram"]);
  assert.equal((await setup([])).container.textContent,"");
});

test("linked destinations and in-progress pairings retain their controls",async()=>{
  const {container}=await setup([{...unlinked,state:"linked"}]);
  assert.match(container.textContent,/解除关联/);
  assert.doesNotMatch(container.textContent,/添加端点/);
  const pending=await setup([{...unlinked,challenge_id:"pending",sender_hint:"test"}]);
  assert.match(pending.container.textContent,/确认本人私聊/);
});
