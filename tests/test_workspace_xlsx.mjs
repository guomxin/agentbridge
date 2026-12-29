import test from "node:test";
import assert from "node:assert/strict";
import { createComposer } from "../agentbridge/workspace/static/workspace_forms.mjs";
import { createWorkspaceRequests } from "../agentbridge/workspace/static/workspace_request.mjs";
import { createLifecycle } from "../agentbridge/workspace/static/workspace_lifecycle.mjs";
import { sharedFiles, XLSX } from "../agentbridge/workspace/static/workspace_shared_files.mjs";
import { createDocument, descendants } from "./workspace_dom_fixture.mjs";

const upload = {name:"设备.xlsx", type:XLSX, size:56, content:btoa("PK\x03\x04sample-zip")};
const entry = {id:"p", instanceId:"pi1", channel:"web", activeId:"a", xlsxLookup:true};
function fixture() {
  const document = createDocument(), names = new Map(), scope = createLifecycle().scope();
  const $ = key => {
    if (!names.has(key)) names.set(key, document.createElement("div"));
    return names.get(key);
  };
  $("#chat-form").elements = {message:$("#chat-form textarea[name='message']")};
  $("#chat-form").elements.message.value = "";
  const state = {conversation:{activeId:"a", revision:3, endpoints:[{...entry}], context:{window:"signed"}, messages:[]},
    hostChoices:{default_instance_id:"pi1"}, composerAttachments:[], activeStreams:new Map()};
  const sends = [], errors = [], posts = [];
  class Reader {
    events = {};
    addEventListener(name, handler) { this.events[name] = handler; }
    readAsDataURL(file) { this.result = "data:" + file.type + ";base64," + file.content; this.events.load(); }
  }
  const args = {document, $, state, getScope:()=>scope, FileReader:Reader, crypto:{randomUUID:()=>"abc"},
    executeChatMessage:(...items)=>sends.push(items), toast:message=>errors.push(message),
    api:async (path,{body})=>posts.push(body), refresh:()=>{}, confirm:()=>true};
  return {...args, sends, errors, posts, composer:createComposer(args)};
}

test("only the current approved Web member sees and can pick a workbook", async () => {
  for (const change of [{xlsxLookup:false}, {instanceId:"other"}, {channel:"telegram"}, {activeId:"b"}]) {
    const {composer, state, $} = fixture();
    Object.assign(state.conversation.endpoints[0], change);
    composer.renderComposerTrial();
    assert.equal($("#image-input").accept, "image/jpeg,image/png,application/pdf");
    await composer.addComposerFiles([upload]);
    assert.equal(state.composerAttachments.length, 0);
  }
  const {composer, state, $} = fixture();
  composer.renderComposerTrial();
  assert.ok($("#image-input").accept.includes(".xlsx"));
  await composer.addComposerFiles([{...upload,type:""}]);
  const [item] = state.composerAttachments;
  assert.equal(item.mimeType, XLSX);
  assert.equal(item.dataUrl, undefined);
  const chip = $("#composer-attachments");
  assert.match(chip.textContent, /设备\.xlsx.*A1.*A2/);
  assert.ok(!descendants(chip).some(node => node.tag === "img"));
});

test("rejects bad signatures, mixed files, oversized sheets and host switches", async () => {
  const {composer, state, $, sends, errors} = fixture();
  for (const files of [[upload,upload], [{...upload,name:"file.xlsm"}], [{...upload,size:262145}],
                       [{...upload,content:btoa("%PDF-invalid")}]] ) {
    await composer.addComposerFiles(files);
    assert.equal(state.composerAttachments.length, 0);
  }
  await composer.addComposerFiles([upload]);
  state.hostChoices.default_instance_id = "other";
  await composer.sendChat({currentTarget:$("#chat-form"), preventDefault(){}});
  assert.equal(sends.length, 0);
  assert.match(errors.at(-1), /入口/);
});

test("one workbook is posted only as the shared document payload", async () => {
  const {composer, state, $, sends, document} = fixture();
  await composer.addComposerFiles([upload]);
  await composer.sendChat({currentTarget:$("#chat-form"), preventDefault(){}});
  assert.equal(sends[0][0], "上传共享附件");
  const requests = createWorkspaceRequests({document,fetch:async (path, options) => {
    assert.equal(path, "/api/chat/send-stream");
    return JSON.parse(options.body);
  }});
  const result = await requests.fetchChatStreamResponse({message:sends[0][0], attachments:sends[0][2],
    hostSelection:{conversation:{id:state.conversation.activeId}}, activeStream:{controller:new AbortController()}});
  assert.deepEqual(result.attachments, [{type:"document",fileName:upload.name,content:upload.content,mimeType:XLSX}]);
});

test("sheet actions request one explicit lookup, never a preview, ordinary extraction or model upload", async () => {
  const f = fixture();
  const message = {role:"user", seq:3, instanceId:"pi1", sharedFiles:[{mime:XLSX,id:"doc1",number:2,
    name:"设备.xlsx",pages:1,bytes:121,expires:Date.now()/1000 + 600}]};
  f.state.conversation.messages = [message];
  const node = f.document.createElement("article");
  sharedFiles({...f, message, node});
  const buttons = descendants(node).filter(n => n.tag === "button");
  assert.deepEqual(buttons.map(button => button.textContent), ["核对编号查详情","核对编码查告警","移除"]);
  await buttons[0].events.click();
  await buttons[1].events.click();
  assert.deepEqual(f.sends.map(args => args[0]), ["按第 2 个文件第 1 页的设备编号查询智慧照明 RTU 详情",
    "按第 2 个文件第 1 页的设备编码查询智慧照明告警"]);
  assert.ok(f.sends.every(args => !args[2].length && args.at(-1).reply === 2 && args.at(-1).skipMemory));
  f.state.hostChoices.default_instance_id = "other";
  await buttons[0].events.click();
  assert.equal(f.sends.length, 2);
  await buttons[2].events.click();
  assert.deepEqual(f.posts,[{action:"mediaDelete",id:"doc1",conversationId:"a",expectedRevision:3,page:1}]);
});

test("WebP is restricted to the current approved Web route and cannot follow a host switch", async () => {
  const webp = {name:"样本.webp", type:"image/webp", size:36, content:btoa("RIFF\x18\x00\x00\x00WEBPVP8 ")};
  const {composer, state, $, sends, errors} = fixture();
  const route = state.conversation.endpoints[0];
  await composer.addComposerFiles([webp]);
  assert.equal(state.composerAttachments.length, 0);
  route.sharedWebp = true;
  composer.renderComposerTrial();
  assert.ok($("#image-input").accept.includes("image/webp"));
  await composer.addComposerFiles([webp]);
  assert.equal(state.composerAttachments[0].mimeType, "image/webp");
  state.hostChoices.default_instance_id = "other";
  await composer.sendChat({currentTarget:$("#chat-form"), preventDefault(){}});
  assert.equal(sends.length, 0);
  assert.match(errors.at(-1), /WebP/);
});

test("Telegram text files offer local extraction and explicit text consent only", async () => {
  const f = fixture();
  const message = {role:"user", seq:3, sharedFiles:[{mime:"text/html",id:"receipt",number:3,
    name:"样本.html",pages:2,bytes:321,expires:Date.now()/1000 + 600}]};
  f.state.conversation.messages = [message];
  const node = f.document.createElement("article");
  sharedFiles({...f, message, node});
  const buttons = descendants(node).filter(n => n.tag === "button");
  assert.deepEqual(buttons.map(button => button.textContent), ["提取文字","核对数字","概括文字","移除"]);
  await buttons[2].events.click();
  assert.equal(f.sends[0][0], "把第 3 个文件第 1 页的文字发给模型");
  assert.deepEqual(f.posts, []);
});

test("multi-sheet lookup uses the selected worksheet number", async () => {
  const f = fixture();
  const message = {role:"user", seq:3, instanceId:"pi1", sharedFiles:[{mime:XLSX,id:"doc1",number:2,
    name:"设备.xlsx",pages:2,bytes:121,expires:Date.now()/1000 + 600}]};
  f.state.conversation.messages = [message];
  const node = f.document.createElement("article");
  sharedFiles({...f, message, node});
  const select = descendants(node).find(n => n.tag === "select");
  select.value = "2";
  await descendants(node).find(n => n.textContent === "核对编码查告警").events.click();
  assert.equal(f.sends[0][0], "按第 2 个文件第 2 页的设备编码查询智慧照明告警");
});

test("approved workspace keeps mixed workbook and PDF order", async () => {
  const {composer,$,sends}=fixture();
  const doc = {name:"混合.pdf",type:"application/pdf",size:77,content:btoa("%PDF-1.7")};
  await composer.addComposerFiles([doc,upload]);
  await composer.sendChat({currentTarget:$("#chat-form"),preventDefault(){}});
  assert.deepEqual(sends[0][2].map(a=>a.fileName),[doc.name,upload.name]);
});

test("shared text upload normalizes OS MIME aliases and syncs accept once hostChoices settle", async () => {
  const {composer, state, $, sends} = fixture();
  state.conversation.endpoints[0].sharedWebp = true;
  state.hostChoices = null;
  composer.renderComposerTrial();
  assert.equal($("#image-input").accept, "image/jpeg,image/png,application/pdf");
  state.hostChoices = {default_instance_id:"pi1"};
  composer.renderComposerTrial();
  assert.ok($("#image-input").accept.includes(".csv"));
  assert.ok($("#image-input").accept.includes(".yaml"));
  assert.ok($("#image-input").accept.includes(".xlsx"));
  assert.ok($("#image-input").accept.includes("image/webp"));

  const files = [
    {name:"报表.csv", type:"application/vnd.ms-excel", size:20, content:btoa("a,b\n1,2\n")},
    {name:"配置.yaml", type:"application/x-yaml", size:18, content:btoa("env: prod\n")},
    {name:"说明.md", type:"text/x-markdown", size:16, content:btoa("# title\n")},
    {name:"运行.log", type:"application/octet-stream", size:14, content:btoa("ok 200\n")},
  ];
  await composer.addComposerFiles(files);
  assert.deepEqual(state.composerAttachments.map(a => a.mimeType), [
    "text/csv", "text/yaml", "text/markdown", "text/plain",
  ]);
  const chips = descendants($("#composer-attachments")).filter(n => n.tag === "span" && n.title);
  assert.ok(chips.every(c => c.title.includes("按完整行分页")));
  await composer.sendChat({currentTarget:$("#chat-form"), preventDefault(){}});
  assert.equal(sends[0][2].length, 4);
});
